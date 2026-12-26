"""Spend Guard: the only component that authorizes a submission.

No flag, manifest value or environment variable raises the limits below.
"""
from __future__ import annotations

from decimal import Decimal

from .ledger import Ledger
from .manifest import HARD_CAP_USD, SMOKE_CAP_USD, Manifest, load_frozen, load_manifest
from .models import (FAILED, KILLED, RESERVED, ApprovalRequired, Attempt, BrokerError, CapExceeded,
                     LiveLocked, ManifestError, PausedAt40, UnknownRemote, UsageError, EXIT_PROVIDER, EXIT_QA)

PAUSE_USD = Decimal("40.00")
MAX_ATTEMPTS = 3
LIVE_TOTAL_USD = Decimal("5.00")  # every live job in the ledger together
LIVE_SMOKE_ONLY = "live runs are only allowed for smoke jobs capped at $5"


def effective_cap(approved: Decimal, job_cap: Decimal, smoke: bool) -> Decimal:
    cap = min(approved, job_cap, HARD_CAP_USD)
    return min(cap, SMOKE_CAP_USD) if smoke else cap


class SpendGuard:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def current_manifest(self, job_id: str) -> Manifest:
        """The frozen manifest, provided neither it nor its source changed since planning."""
        job = self.ledger.job(job_id)
        for name, load, path in (
            ("manifest", load_manifest, job["source_path"]),
            ("frozen manifest", load_frozen, self.ledger.frozen_dir(job_id, job["manifest_hash"])),
        ):
            try:
                manifest = load(path)
            except ManifestError as exc:
                raise ApprovalRequired(f"{name} no longer loads, approval is void: {exc}",
                                       reason="manifest_changed") from exc
            if manifest.hash != job["manifest_hash"]:
                raise ApprovalRequired(
                    f"{name} changed since it was planned, approval is void; "
                    f"run `crb plan MANIFEST --job {job_id}` and approve again", reason="manifest_changed")
        return manifest

    def approved_manifest(self, job_id: str):
        manifest = self.current_manifest(job_id)
        approval = self.ledger.approval(job_id)
        state = self.ledger.job(job_id)["state"]
        # A re-planned job needs a fresh approval even if an older one covered the same manifest.
        if approval is None or approval["manifest_hash"] != manifest.hash or state == "planned":
            raise ApprovalRequired(f"job {job_id} has no approval for this manifest; run `crb approve {job_id} --cap N`")
        if state == KILLED:
            raise ApprovalRequired(f"job {job_id} was killed; approve it again to continue", reason="killed")
        return manifest, approval

    def check_mode(self, job_id: str, live: bool) -> None:
        """One job is either live or simulated. Mixing them could pass off a fake render as a real one,
        or look up a real remote job on the fake provider."""
        if any(a.live != live for a in self.ledger.attempts(job_id)):
            raise UsageError(f"job {job_id} already has simulated attempts; plan the manifest as a new job to run it live"
                             if live else f"job {job_id} has live attempts; use --live")

    def check_live(self, job_id: str) -> Manifest:
        """Everything a live run requires. Called before the API key is read."""
        manifest = self.current_manifest(job_id)
        if not manifest.smoke:
            raise LiveLocked(LIVE_SMOKE_ONLY)
        if manifest.provider != "comfy_cloud":
            raise ManifestError(f"a live run needs \"provider\": \"comfy_cloud\", not {manifest.provider}")
        self.check_mode(job_id, True)
        self.approved_manifest(job_id)
        return manifest

    def authorize(self, job_id: str, shot_id: str, provider_name: str, live: bool = False) -> Attempt:
        """Check every limit and write the reservation in one transaction, before anything is submitted."""
        ledger = self.ledger
        manifest, _ = self.approved_manifest(job_id)
        if live and not manifest.smoke:
            raise LiveLocked(LIVE_SMOKE_ONLY)
        shot = manifest.shot(shot_id)
        workflow = manifest.render_workflow(shot)
        with ledger.transaction():
            # Re-read what another process (kill, approve, plan) could have changed meanwhile.
            job, approval = ledger.job(job_id), ledger.approval(job_id)
            if job["state"] != "running" or not manifest.hash == job["manifest_hash"] == approval["manifest_hash"]:
                raise ApprovalRequired(f"job {job_id} is no longer cleared to run (state {job['state']})",
                                       reason=job["reason"] or "approval_required")
            if ledger.open_attempts(job_id):
                raise UnknownRemote(f"job {job_id} has an unresolved attempt; refusing to submit")
            self.check_mode(job_id, live)
            previous = ledger.attempts(job_id, shot_id)
            if len(previous) >= MAX_ATTEMPTS:
                broke = previous[-1].state in (FAILED, KILLED)
                raise BrokerError(f"shot {shot_id} has used all {MAX_ATTEMPTS} attempts",
                                  reason="attempts_exhausted", exit_code=EXIT_PROVIDER if broke else EXIT_QA)
            new = manifest.reservation_usd
            projected = ledger.spend(job_id) + ledger.reservations(job_id) + new
            cap = effective_cap(Decimal(approval["cap_usd"]), manifest.cap_usd, manifest.smoke)
            if projected > cap:
                raise CapExceeded(f"shot {shot_id} could take the job to ${projected:.2f}, over the ${cap:.2f} cap")
            if live and (total := ledger.live_committed() + new) > LIVE_TOTAL_USD:
                raise CapExceeded(f"shot {shot_id} could take live spending to ${total:.2f}, "
                                  f"over the ${LIVE_TOTAL_USD} total for all live jobs")
            if not manifest.smoke and projected >= PAUSE_USD and not ledger.resumed(approval):
                raise PausedAt40(f"shot {shot_id} could take the job to ${projected:.2f}; "
                                 f"paused at ${PAUSE_USD}, run `crb resume {job_id}` to say yes")
            number = len(previous) + 1
            attempt = Attempt(
                id=f"{job_id}-{shot_id}-a{number}", job_id=job_id, shot_id=shot_id, number=number,
                manifest_hash=manifest.hash, shot_hash=manifest.shot_hash(shot), state=RESERVED,
                provider=provider_name, reserved_usd=new,
                limit_seconds=manifest.timeout_seconds + manifest.startup_seconds, shot=shot, workflow=workflow,
                files=manifest.upload_files(shot),
                timeout_seconds=manifest.timeout_seconds, gpu=manifest.gpu, rate=manifest.rate, live=live)
            ledger.insert_reserved(attempt)
        return attempt
