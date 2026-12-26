"""Runs approved jobs one shot at a time, and stops them."""
from __future__ import annotations

import fcntl
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .guard import SpendGuard
from .ledger import Ledger
from .manifest import file_sha256
from .models import (EXIT_UNKNOWN, FAILED, KILLED, R_CANCELLED, R_FAILED, R_RUNNING, R_SUCCEEDED, R_TERMINAL,
                     R_UNKNOWN, SUCCEEDED, Attempt, BrokerError, Clock, ManifestError, ProviderDropped,
                     ProviderFailure, ProviderNetworkError, ProviderRejected, RemoteJob, UnknownRemote)
from .providers.base import Provider

log = logging.getLogger("crb")
CANCEL_TRIES = 3
LOST_CHECKS = 3
CONFIRM_POLLS = 12
KILL_ROUNDS = 5


@contextmanager
def run_lock(home: Path):
    """One runner per CRB_HOME: work is serial, and two runners could misread each other's attempts."""
    with open(Path(home) / "run.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BrokerError("another crb command is working on jobs in this CRB_HOME",
                              reason="busy", exit_code=EXIT_UNKNOWN) from None
        yield


def cancel_and_confirm(provider: Provider, ref: str, clock: Clock) -> RemoteJob | None:
    """Cancel, then confirm with poll and list_running. None means it could not be confirmed."""
    for tries_left in reversed(range(CANCEL_TRIES)):
        try:
            provider.cancel(ref)
        except ProviderFailure as exc:
            log.warning("cancel %s: %s", ref, exc)  # often: already finished. The poll below decides.
        except ProviderNetworkError as exc:  # asking twice is harmless; giving up leaves a paid job running
            if not tries_left:
                raise
            log.warning("cancel %s: %s; trying again", ref, exc)
            clock.sleep(provider.poll_interval_s)
            continue
        break
    lost = 0
    for _ in range(CONFIRM_POLLS):
        try:
            remote = provider.poll(ref)
            if remote.state in R_TERMINAL and all(j.ref != ref for j in provider.list_running()):
                return remote
        except ProviderDropped as exc:
            lost += 1  # in all, not in a row: other paid jobs may be waiting for their cancel
            if lost == LOST_CHECKS:
                raise
            log.warning("%s; asking again", exc)
        clock.sleep(provider.poll_interval_s)
    return None


class Runner:
    def __init__(self, ledger: Ledger, provider: Provider, clock: Clock | None = None, live: bool = False):
        self.ledger = ledger
        self.guard = SpendGuard(ledger)
        self.provider = provider
        self.clock = clock or Clock()
        self.live = live

    def run(self, job_id: str) -> None:
        if self.live:
            self.guard.check_live(job_id)
        else:
            self.guard.check_mode(job_id, False)
        manifest, _ = self.guard.approved_manifest(job_id)
        if missing := self.provider.check(manifest):
            raise ManifestError("; ".join(missing))
        done = "packaged" if self.ledger.job(job_id)["state"] == "packaged" else "rendered"
        if not self.ledger.set_state(job_id, "running", unless_killed=True):
            self.guard.approved_manifest(job_id)  # raises: killed in the meantime
        try:
            for attempt in self.ledger.open_attempts(job_id):
                self._recover(attempt)
                if attempt.state == SUCCEEDED:
                    done = "rendered"  # an earlier delivery does not have this render
            for shot in manifest.shots:
                while self.ledger.shot_status(job_id, shot.id, manifest.shot_hash(shot))[0] in ("pending", "rejected"):
                    done = "rendered"
                    self._attempt(job_id, shot.id)
        except BrokerError as exc:
            self.ledger.set_state(job_id, "halted", exc.reason, unless_killed=True)
            raise
        self.ledger.set_state(job_id, done, unless_killed=True)

    def _unknown(self, attempt: Attempt, message: str) -> UnknownRemote:
        self.ledger.mark_unknown(attempt, message)
        advice = ("`crb run` checks it again, `crb kill` stops it" if attempt.provider_ref else
                  "its remote job cannot be identified, so only `crb kill --all` is sure to stop it")
        return UnknownRemote(f"{attempt.id}: {message}. The full reservation is held until its cost is known, and "
                             f"nothing was resubmitted; {advice}")

    def _recover(self, attempt: Attempt) -> None:
        """Settle an attempt left over from an earlier run by looking it up. Never resubmits."""
        log.info("checking earlier attempt %s (%s)", attempt.id, attempt.state)
        if not attempt.provider_ref:  # a provider's listing does not say which attempt a job belongs to
            raise self._unknown(attempt, "it may have been submitted, but no job id was stored")
        self._watch(attempt)

    def _attempt(self, job_id: str, shot_id: str) -> None:
        attempt = self.guard.authorize(job_id, shot_id, self.provider.name, self.live)
        log.info("submitting %s, reserved $%s", attempt.id, attempt.reserved_usd)
        started = self.clock.now()
        try:
            ref = self.provider.submit(attempt)
        except ProviderRejected as exc:
            self.ledger.close_attempt(attempt, FAILED, 0, error=str(exc))
            raise
        except Exception as exc:  # anything else may have happened after the provider got it
            raise self._unknown(attempt, f"submission outcome unknown: {exc}") from exc
        self.ledger.mark_submitted(attempt, ref, started)
        self._watch(attempt)

    def _watch(self, attempt: Attempt) -> None:
        """Follow a submitted attempt to its end. Returns after success or a retryable failure."""
        ref = attempt.provider_ref
        self.provider.rate = attempt.reserved_rate  # the manifest may have been planned again at another one
        deadline = attempt.submitted_at + attempt.limit_seconds
        stop_at = self.clock.monotonic() + attempt.limit_seconds  # as well, because the clock can be set back
        lost_late = 0
        try:
            while True:
                asked, unseen = self.clock.monotonic(), False
                try:
                    remote = self.provider.poll(ref)
                except ProviderDropped as exc:  # it may still be running up a bill, so keep enforcing its time limit
                    log.warning("%s: %s; asking again", attempt.id, exc)
                    remote = RemoteJob(ref, R_RUNNING)
                    took = self.clock.monotonic() - asked  # up to a minute, but none of the time the Mac slept
                    if self.clock.now() - took > deadline + self.provider.poll_interval_s:
                        # Long past the limit, after a crash or a sleep. It may have finished: look a few times first.
                        lost_late += 1
                        unseen = lost_late < LOST_CHECKS
                if remote.state in R_TERMINAL:
                    break
                if remote.state == R_UNKNOWN:
                    raise self._unknown(attempt, "the provider reported a state the broker does not know")
                killed = self.ledger.job(attempt.job_id)["state"] == KILLED
                left = min(deadline - self.clock.now(), stop_at - self.clock.monotonic())
                if unseen:
                    left = self.provider.poll_interval_s
                if killed or left <= 0:
                    self._stop(attempt, "killed by operator" if killed else "timed out")
                    return
                self.clock.sleep(min(self.provider.poll_interval_s, left))
            self._settle(attempt, remote)
        except ProviderNetworkError as exc:
            raise self._unknown(attempt, str(exc)) from exc

    def _stop(self, attempt: Attempt, why: str) -> None:
        log.warning("%s %s, cancelling", attempt.id, why)
        remote = cancel_and_confirm(self.provider, attempt.provider_ref, self.clock)
        if remote is None:
            raise self._unknown(attempt, f"{why}, and the cancel could not be confirmed")
        if remote.state != R_CANCELLED:  # it ended on its own first; it is paid for, so keep the result
            self._settle(attempt, remote)
            return
        self.ledger.close_attempt(attempt, KILLED, self.provider.cost(attempt.provider_ref), error=why)
        raise ProviderFailure(f"{attempt.id} {why}; cancel confirmed", reason=why.replace(" ", "_"))

    def _settle(self, attempt: Attempt, remote: RemoteJob) -> None:
        ref = attempt.provider_ref
        if remote.state == R_SUCCEEDED:
            out = self.ledger.job_dir(attempt.job_id) / "renders" / f"{attempt.id}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.provider.fetch(ref, out)
                sha = file_sha256(out)
            except ProviderFailure as exc:
                self.ledger.close_attempt(attempt, FAILED, self.provider.cost(ref), error=str(exc))
                raise
            except OSError as exc:
                raise self._unknown(attempt, f"finished remotely but could not be saved: {exc}") from exc
            self.ledger.close_attempt(attempt, SUCCEEDED, self.provider.cost(ref),
                                      output_path=str(out), output_sha256=sha)
            log.info("%s done, cost %s", attempt.id, attempt.actual_usd)
        elif remote.state == R_FAILED:
            self.ledger.close_attempt(attempt, FAILED, self.provider.cost(ref), error=remote.error or "provider failure")
            log.warning("%s failed: %s", attempt.id, remote.error)
        else:
            self.ledger.close_attempt(attempt, KILLED, self.provider.cost(ref), error="cancelled remotely")
            raise ProviderFailure(f"{attempt.id} was cancelled outside this run", reason="cancelled_remotely")


def _may_be_running(ledger: Ledger, job_id: str | None = None) -> list[Attempt]:
    """Not those that an earlier kill found finished: their cost is known, only the clip is not collected yet."""
    return [a for a in ledger.open_attempts(job_id) if a.actual_usd is None]


def _jobs_to_kill(ledger: Ledger, job_id: str | None, live: bool) -> list[str]:
    if job_id:
        return [ledger.job(job_id)["id"]]
    # Simulated work costs nothing, so a live kill leaves it alone. The reverse is not true.
    is_open = {a.job_id: a.live for a in _may_be_running(ledger)}
    return [j for j in ledger.job_ids() if (is_open[j] or not live if j in is_open
                                            else ledger.job(j)["state"] == "running")]


@dataclass
class _Kill:
    """One `crb kill` in progress, and what came of it so far."""
    ledger: Ledger
    provider: Provider
    clock: Clock
    killed: list[str] = field(default_factory=list)  # refs whose cancel is confirmed
    problems: list[str] = field(default_factory=list)
    tried: set[str] = field(default_factory=set)  # refs
    remaining: list[str] = field(default_factory=list)  # refs in the last full listing

    def close(self, attempt: Attempt, actual: Decimal | None, error: str) -> None:
        """A running `crb run` may have settled the attempt meanwhile, even with a finished render: keep that."""
        with self.ledger.transaction():
            if any(a.id == attempt.id for a in self.ledger.open_attempts(attempt.job_id)):
                self.ledger.close_attempt(attempt, KILLED, actual, error=error)

    def stop(self, ref: str, attempt: Attempt | None = None) -> None:
        self.tried.add(ref)
        try:
            remote = cancel_and_confirm(self.provider, ref, self.clock)
        except (UnknownRemote, ProviderFailure) as exc:  # report it and go on: the others still need stopping
            remote, why = None, str(exc)
        else:
            why = "cancel could not be confirmed"
        if remote is None:
            self.problems.append(f"{ref}: {why}")
            if attempt:
                self.ledger.mark_unknown(attempt, why)
            return
        finished = remote.state == R_SUCCEEDED
        if finished:
            log.warning("%s finished before it could be cancelled", ref)
        elif ref not in self.killed:  # --all may have met it in the listing before its attempt had the id
            self.killed.append(ref)
        if attempt:
            self.provider.rate = attempt.reserved_rate
            cost = self.provider.cost(ref)
            if finished:  # it is paid for, and a `crb run` that is about to save the clip may still fail to
                self.ledger.mark_unknown(attempt, "finished before it could be cancelled; approve and run the job "
                                                  "to collect the clip", cost)
            else:
                self.close(attempt, cost, "killed by operator")

    def stop_attempts(self, jobs: list[str], live: bool) -> list[Attempt]:
        """Stop the open attempts of these jobs. Returns those without a stored ref, which it cannot stop."""
        without_ref = []
        for job in jobs:
            for attempt in _may_be_running(self.ledger, job):
                if attempt.live != live:
                    self.problems.append(
                        f"{attempt.id}: this attempt is {'live' if attempt.live else 'simulated'}; "
                        f"run `crb kill {job}{' --live' if attempt.live else ''}` to cancel and confirm")
                elif attempt.provider_ref:
                    self.stop(attempt.provider_ref, attempt)
                else:
                    without_ref.append(attempt)
        return without_ref

    def list_remaining(self) -> None:
        self.remaining = [j.ref for j in self.provider.list_running()]

    def stop_listed(self) -> None:
        """Stop everything else that the provider lists as running."""
        try:
            for _ in range(KILL_ROUNDS):  # a long listing can arrive in pages
                leftovers = [j.ref for j in self.provider.list_running() if j.ref not in self.tried]
                if not leftovers:
                    break
                for ref in leftovers:
                    self.stop(ref)
            self.list_remaining()
        except (UnknownRemote, ProviderFailure) as exc:
            self.problems.append(str(exc))

    def settle_without_ref(self, attempts: list[Attempt], job_id: str | None) -> None:
        """Close attempts without a stored ref if nothing runs on the account; otherwise they stay unknown."""
        try:
            with run_lock(self.ledger.home):  # held elsewhere means a submission may be in flight right now
                # Now nothing is being submitted, so look again: one may have got through after the reads above.
                ids = {a.id for a in attempts}
                still_open = [a for a in self.ledger.open_attempts(job_id) if a.id in ids]
                for attempt in [a for a in still_open if a.provider_ref]:
                    self.stop(attempt.provider_ref, attempt)
                self.list_remaining()
                for attempt in [a for a in still_open if not a.provider_ref]:
                    if not self.remaining:  # nothing runs on the account, so this cannot be running either
                        self.close(attempt, None, "killed; no remote job found")
                    else:
                        self.ledger.mark_unknown(attempt, "killed, but its remote job cannot be identified")
                        self.problems.append(f"{attempt.id}: its remote job cannot be identified; "
                                             "use `crb kill --all`")
        except BrokerError as exc:
            self.problems.append(f"{exc}; a submission may be in flight, run kill again")


def kill(ledger: Ledger, provider: Provider, clock: Clock, job_id: str | None = None,
         live: bool = False) -> dict:
    """Stop one job, or with job_id=None everything the provider lists as running.

    `provider` can only stop attempts of its own kind (live or simulated). Without `live`, a job with open live
    attempts is still marked killed, so a running `crb run` cancels it, but it is reported as not confirmed.
    """
    jobs = _jobs_to_kill(ledger, job_id, live)
    for job in jobs:
        ledger.set_state(job, KILLED, "killed by operator")  # first, so a live runner submits nothing more

    current = _Kill(ledger, provider, clock)
    without_ref = current.stop_attempts(jobs, live)
    if job_id is None:
        current.stop_listed()
    if without_ref:
        current.settle_without_ref(without_ref, job_id)
    if job_id is None and current.remaining:
        current.problems.append(f"still running: {', '.join(current.remaining)}")
    ledger.event(job_id, "kill", killed=current.killed, problems=current.problems)
    return {"jobs": jobs, "cancelled": current.killed, "problems": current.problems}
