"""crb: the command line."""
from __future__ import annotations

import argparse
import logging
import os
import pwd
import sys
import traceback
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import package, qa
from .guard import SpendGuard, effective_cap
from .ledger import Ledger, crb_home
from .manifest import load_frozen, load_manifest
from .models import (EXIT_OK, EXIT_QA, EXIT_UNKNOWN, ApprovalRequired, BrokerError, Clock,
                     ManifestError, UsageError, redact, redact_json, usd_str)
from .runner import Runner, kill, run_lock

log = logging.getLogger("crb")
# Fixed on purpose: trusting $TMPDIR would let the environment decide what counts as a test folder.
_TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")


class _Redacting(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def _setup_logging(home: Path) -> None:
    for handler in log.handlers[:]:
        log.removeHandler(handler)
        handler.close()
    (home / "logs").mkdir(parents=True, exist_ok=True)
    for handler in (logging.StreamHandler(sys.stderr), logging.FileHandler(home / "logs" / "crb.log")):
        handler.setFormatter(_Redacting("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def say(text: object) -> None:
    print(redact(text))


def say_json(data: object) -> None:
    print(redact_json(data, indent=2))


def _money(text: str) -> Decimal:
    try:
        value = Decimal(text.removeprefix("$"))
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"not a dollar amount: {text}")
    return value


def _human_yes(home: Path, question: str) -> str:
    """A person at a terminal has to say yes. The test bypass only works inside a system temp folder."""
    in_temp = any(home.is_relative_to(Path(root).resolve()) for root in _TEMP_ROOTS)
    if os.environ.get("CRB_TEST_APPROVE") == "1" and os.environ.get("CRB_HOME") and in_temp:
        return "test"
    if not sys.stdin.isatty():
        raise ApprovalRequired("approval needs a person at an interactive terminal")
    if input(f"{question} Type yes: ").strip().lower() != "yes":
        raise ApprovalRequired("not approved")
    return "terminal"


def job_status(ledger: Ledger, job_id: str) -> dict:
    job, approval = ledger.job(job_id), ledger.approval(job_id)
    manifest = load_frozen(ledger.frozen_dir(job_id, job["manifest_hash"]))
    valid = bool(approval and approval["manifest_hash"] == manifest.hash and job["state"] not in ("planned", "killed"))
    shots = []
    for shot in manifest.shots:
        status, render = ledger.shot_status(job_id, shot.id, manifest.shot_hash(shot))
        shots.append({
            "id": shot.id, "status": status, "output": render.output_path if render else None,
            "attempts": [{"number": a.number, "state": a.state, "reserved_usd": usd_str(a.reserved_usd),
                          "actual_usd": usd_str(a.actual_usd), "live": a.live, "error": a.error}
                         for a in ledger.attempts(job_id, shot.id)]})
    return {
        "job": job_id, "client_ref": job["client_ref"], "state": job["state"], "reason": job["reason"],
        "manifest_sha256": manifest.hash, "smoke": manifest.smoke, "approved": valid,
        "effective_cap_usd": usd_str(effective_cap(Decimal(approval["cap_usd"]), manifest.cap_usd, manifest.smoke))
        if valid else None,
        "spent_usd": usd_str(ledger.spend(job_id)),
        "reservations_usd": usd_str(ledger.reservations(job_id)),
        "shots": shots,
    }


def _fake_provider(home: Path):
    from .providers.fake import FakeProvider
    return FakeProvider(home / "fake_provider")


def _check_live_home(home: Path) -> None:
    """The $5 live total is kept in one ledger, so live runs may only use the default one. Otherwise pointing
    CRB_HOME at an empty folder would reset the total, and one in /tmp would allow test approvals."""
    default = (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cloud-render-broker").resolve()
    if home != default:
        raise UsageError(f"live runs only use the default ledger in {default}; unset CRB_HOME")


def _live_provider(args, ledger: Ledger, transport):
    from .providers import comfy_cloud
    rate = Decimal(0)  # only until the first attempt: each one is priced at its own
    if args.command == "run":  # killing must work whatever the manifest says now
        rate = SpendGuard(ledger).check_live(args.job).rate
    return comfy_cloud.ComfyCloudProvider(comfy_cloud.load_api_key(), rate, transport or comfy_cloud.urllib_transport)


# --- commands ------------------------------------------------------------------

def cmd_plan(args, ledger, provider, clock) -> int:
    manifest = load_manifest(args.manifest)
    if missing := provider.check(manifest):
        raise ManifestError("; ".join(missing))
    with run_lock(ledger.home):
        job_id = ledger.add_manifest(manifest, Path(args.manifest).resolve(), args.job)
    info = {"job": job_id, "manifest_sha256": manifest.hash, "shots": len(manifest.shots),
            "reservation_per_attempt_usd": usd_str(manifest.reservation_usd),
            "estimate_usd": usd_str(manifest.estimate_usd), "cap_usd": str(manifest.cap_usd)}
    if args.json:
        say_json(info)
    else:
        say(f"{job_id}: {info['shots']} shots, worst case ${manifest.estimate_usd:.2f} for one attempt each, "
            f"job cap ${manifest.cap_usd}\nnext: crb approve {job_id} --cap {manifest.cap_usd}")
    if manifest.estimate_usd > manifest.cap_usd:
        log.warning("the worst case is over the cap; the job may stop before every shot is rendered")
    return EXIT_OK


def cmd_approve(args, ledger, provider, clock) -> int:
    if args.cap <= 0:
        raise UsageError("--cap must be above 0")
    with run_lock(ledger.home):
        manifest = SpendGuard(ledger).current_manifest(args.job)
        cap = effective_cap(args.cap, manifest.cap_usd, manifest.smoke)
        was_killed = ledger.job(args.job)["state"] == "killed"
        method = _human_yes(ledger.home, f"Approve {args.job}: {len(manifest.shots)} shots, worst case "
                                         f"${manifest.estimate_usd:.2f}, spend cap ${cap:.2f}?")
        ledger.add_approval(args.job, "approve", manifest.hash, manifest.estimate_usd, args.cap, method)
        if not ledger.set_state(args.job, "approved", unless_killed=not was_killed):
            raise ApprovalRequired(f"job {args.job} was killed meanwhile; approve it again to continue", reason="killed")
    say(f"approved {args.job} with an effective cap of ${cap:.2f}")
    return EXIT_OK


def cmd_resume(args, ledger, provider, clock) -> int:
    with run_lock(ledger.home):
        job = ledger.job(args.job)
        if (job["state"], job["reason"]) != ("halted", "paused_at_40"):
            raise UsageError(f"job {args.job} is not paused at $40 (state {job['state']})")
        manifest, approval = SpendGuard(ledger).approved_manifest(args.job)
        committed = ledger.spend(args.job) + ledger.reservations(args.job)
        method = _human_yes(ledger.home, f"Continue {args.job} past $40? Committed so far: ${committed:.2f}.")
        ledger.add_approval(args.job, "resume", manifest.hash, manifest.estimate_usd,
                            Decimal(approval["cap_usd"]), method)
        if not ledger.set_state(args.job, "approved", "resumed past $40", unless_killed=True):
            raise ApprovalRequired(f"job {args.job} was killed meanwhile; approve it again to continue", reason="killed")
    say(f"yes recorded; next: crb run {args.job}")
    return EXIT_OK


def cmd_run(args, ledger, provider, clock) -> int:
    with run_lock(ledger.home):
        Runner(ledger, provider, clock, args.live).run(args.job)
    say(f"{args.job}: all shots rendered, ${ledger.spend(args.job):.2f} spent; next: crb qa {args.job}")
    return EXIT_OK


def cmd_status(args, ledger, provider, clock) -> int:
    jobs, code = [], EXIT_OK
    for job_id in [args.job] if args.job else ledger.job_ids():
        try:
            jobs.append(job_status(ledger, job_id))
        except ManifestError as exc:  # its frozen copy is damaged or gone; the other jobs can still be shown
            if args.job:
                raise
            log.error("%s: %s", job_id, exc)
            code = exc.exit_code
    if args.json:
        say_json(jobs[0] if args.job else jobs)
        return code
    for s in jobs:
        say(f"{s['job']}  {s['state']}{' (' + s['reason'] + ')' if s['reason'] else ''}  "
            f"spent ${s['spent_usd']}  reserved ${s['reservations_usd']}  cap ${s['effective_cap_usd'] or '-'}")
        for shot in s["shots"]:
            say(f"  {shot['id']}: {shot['status']}, {len(shot['attempts'])} attempt(s)")
    return code


def cmd_kill(args, ledger, provider, clock) -> int:
    if bool(args.job) == args.all:
        raise UsageError("give one JOB or --all")
    result = kill(ledger, provider, clock, args.job, args.live)
    say_json(result)
    return EXIT_UNKNOWN if result["problems"] else EXIT_OK


def cmd_qa(args, ledger, provider, clock) -> int:
    result = qa.run_qa(ledger, args.job, SpendGuard(ledger).current_manifest(args.job))
    for shot in result["shots"]:
        problems = "; ".join(f"{k}: {v}" for k, v in shot["problems"].items())
        say(f"{shot['id']}: {'pass' if shot['passed'] else 'FAIL ' + problems}")
    say(f"contact sheet: {result['contact_sheet']}")
    return EXIT_OK if result["passed"] else EXIT_QA


def cmd_review(args, ledger, provider, clock) -> int:
    manifest = SpendGuard(ledger).current_manifest(args.job)
    shot_hash = manifest.shot_hash(manifest.shot(args.shot))
    render = ledger.current_render(args.job, args.shot, shot_hash)
    if render is None:
        raise UsageError(f"shot {args.shot} has no render to review")
    ledger.add_qa(render.id, "human", args.verdict == "pass", {"reason": args.reason})
    ledger.event(args.job, "review", attempt=render.id, verdict=args.verdict, reason=args.reason)
    say(f"{args.shot}: {ledger.shot_status(args.job, args.shot, shot_hash)[0]}")
    return EXIT_OK


def cmd_package(args, ledger, provider, clock) -> int:
    manifest = SpendGuard(ledger).current_manifest(args.job)
    say(package.build(ledger, args.job, manifest, final=args.final))
    return EXIT_OK


def cmd_reconcile(args, ledger, provider, clock) -> int:
    ledger.job(args.job)
    spent, held = ledger.spend(args.job), ledger.reservations(args.job)
    difference = args.billed - spent
    result = {"job": args.job, "ledger_usd": usd_str(spent), "billed_usd": usd_str(args.billed),
              "difference_usd": usd_str(difference),
              "difference_percent": f"{difference / spent * 100:.2f}" if spent else None,
              "reservations_held_usd": usd_str(held)}
    ledger.event(args.job, "reconcile", **result)
    say_json(result)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crb", description="Spend-capped cloud ComfyUI render broker")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text, job=True):
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=func)
        if job:
            p.add_argument("job")
        return p

    p = add("plan", cmd_plan, "validate and freeze a manifest", job=False)
    p.add_argument("manifest")
    p.add_argument("--job", help="add this manifest as a new version of an existing job; its spend carries over")
    p.add_argument("--json", action="store_true")
    p = add("approve", cmd_approve, "approve the frozen manifest and a spend cap (needs a terminal)")
    p.add_argument("--cap", type=_money, required=True)
    p = add("run", cmd_run, "render on the fake provider, or with --live on Comfy Cloud")
    p.add_argument("--live", action="store_true", help="use the paid service (experimental): smoke jobs only, $5 in total")
    add("resume", cmd_resume, "say yes to continuing past $40 (needs a terminal)")
    p = add("status", cmd_status, "show jobs, spend and shots", job=False)
    p.add_argument("job", nargs="?")
    p.add_argument("--json", action="store_true")
    p = add("kill", cmd_kill, "cancel a job, or everything running", job=False)
    p.add_argument("job", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--live", action="store_true", help="cancel on Comfy Cloud")
    add("qa", cmd_qa, "run the automatic checks and make the contact sheet")
    p = add("review", cmd_review, "record a human verdict on a shot")
    p.add_argument("shot")
    p.add_argument("verdict", choices=("pass", "fail"))
    p.add_argument("--reason")
    p = add("package", cmd_package, "build the delivery folder")
    p.add_argument("--final", action="store_true", help="require every shot accepted and close the job")
    p = add("reconcile", cmd_reconcile, "compare the ledger with the bill")
    p.add_argument("--billed", type=_money, required=True)
    return parser


def main(argv: list[str] | None = None, *, provider=None, transport=None,
         clock: Clock | None = None) -> int:
    """`provider`, `transport` (HTTP, for the live provider) and `clock` are injection points for tests; there is no flag for them."""
    args = build_parser().parse_args(argv)
    ledger = None
    try:
        live = getattr(args, "live", False)
        home = crb_home()
        if live and args.command == "run" and provider is None and transport is None:
            _check_live_home(home)
        ledger = Ledger(home)
        _setup_logging(home)
        if provider is None:
            provider = _live_provider(args, ledger, transport) if live else _fake_provider(home)
        return args.func(args, ledger, provider, clock or Clock())
    except BrokerError as exc:
        print(redact(f"crb: {exc}"), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("crb: interrupted. A remote job may still be running: `crb run JOB` picks it up, "
              "`crb kill JOB` stops it (add --live for a live job)", file=sys.stderr)
        return EXIT_UNKNOWN
    except Exception:
        print(redact(traceback.format_exc()), file=sys.stderr)
        return 1
    finally:
        if ledger:
            ledger.close()


if __name__ == "__main__":
    sys.exit(main())
