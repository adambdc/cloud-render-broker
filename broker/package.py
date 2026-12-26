"""Build the local delivery folder."""
from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path

from .guard import effective_cap
from .manifest import file_sha256
from .models import QAFailure, usd, usd_str
from .qa import contact_sheet


def receipt(ledger, job_id: str, manifest) -> dict:
    approval = ledger.approval(job_id)
    attempts = ledger.attempts(job_id)
    return {
        "job": job_id, "client_ref": manifest.client_ref, "manifest_sha256": manifest.hash,
        "simulated": all(a.provider == "fake" for a in attempts),
        "gpu": manifest.gpu, "gpu_rate_usd_per_hour": str(manifest.rate),
        "cap_usd": usd_str(effective_cap(usd(approval["cap_usd"]), manifest.cap_usd, manifest.smoke))
        if approval else None,
        "spent_usd": usd_str(ledger.spend(job_id)),
        "reservations_held_usd": usd_str(ledger.reservations(job_id)),
        "attempts": [{"id": a.id, "shot": a.shot_id, "state": a.state, "provider": a.provider, "live": a.live,
                      "reserved_usd": usd_str(a.reserved_usd), "actual_usd": usd_str(a.actual_usd)}
                     for a in attempts],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def build(ledger, job_id: str, manifest, *, final: bool) -> Path:
    """Final: every shot must be accepted. Otherwise a draft folder with whatever is accepted so far."""
    accepted, waiting = [], []
    for shot in manifest.shots:
        status, render = ledger.shot_status(job_id, shot.id, manifest.shot_hash(shot))
        if status != "accepted":
            waiting.append(f"{shot.id} ({status})")
            continue
        if not Path(render.output_path).is_file() or file_sha256(render.output_path) != render.output_sha256:
            raise QAFailure(f"shot {shot.id}: the file changed or vanished since it was downloaded")
        accepted.append((shot, render))
    if not accepted or (final and waiting):
        raise QAFailure(f"not accepted yet: {', '.join(waiting)}", reason="shots_not_accepted")

    folder = ledger.job_dir(job_id) / ("delivery" if final else "delivery-draft")
    # Built next to it and moved in when complete, so a failure leaves the previous delivery as it was.
    tmp = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f".{folder.name}-"))
    try:
        new = tmp / "new"
        (new / "shots").mkdir(parents=True)
        for shot, render in accepted:
            shutil.copyfile(render.output_path, new / "shots" / f"{shot.id}.mp4")
        if not contact_sheet([Path(r.output_path) for _, r in accepted], new / "contact_sheet.png"):
            raise QAFailure("could not build the contact sheet")
        (new / "manifest.sha256").write_text(manifest.hash + "\n")
        (new / "receipt.json").write_text(json.dumps(receipt(ledger, job_id, manifest), indent=2) + "\n")
        if folder.exists():
            folder.rename(tmp / "previous")  # not deleted here: a file locked in Finder would block the new folder
        new.rename(folder)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # only locked files stay behind in it
    if final and ledger.job(job_id)["state"] not in ("planned", "killed"):  # those still need a fresh approval
        ledger.set_state(job_id, "packaged", unless_killed=True)
    ledger.event(job_id, "package", folder=str(folder), final=final)
    return folder
