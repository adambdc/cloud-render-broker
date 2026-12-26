"""Automatic checks and contact sheet, using ffprobe and ffmpeg only."""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from .models import QAFailure


def _tool(name: str) -> str:
    homebrew = Path("/opt/homebrew/bin") / name
    return str(homebrew) if homebrew.exists() else (shutil.which(name) or name)


FFMPEG, FFPROBE = _tool("ffmpeg"), _tool("ffprobe")
DURATION_TOLERANCE_S = 0.25
FPS_TOLERANCE = 0.01
BLACK_SECONDS = 0.5    # a black section this long fails
FREEZE_SECONDS = 1.0   # a frozen section this long fails
TOOL_TIMEOUT_S = 600   # far longer than a 60 s clip needs, even on a busy Mac
CHECKS = ("decode", "duration", "fps", "resolution", "black", "frozen")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    """Raises QAFailure if the tool was stopped, which says nothing about the video."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                              timeout=TOOL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise QAFailure(f"{args[0]} did not finish within {TOOL_TIMEOUT_S} s") from None
    if done.returncode < 0 or done.returncode == 255:  # ffmpeg catches SIGTERM and exits with 255
        raise QAFailure(f"{args[0]} was stopped by a signal")
    return done


def _check_tools() -> None:
    """A broken ffmpeg must not look like a broken video: a rejected shot is rendered, and paid for, again."""
    for tool in (FFPROBE, FFMPEG):
        try:
            works = _run([tool, "-version"]).returncode == 0
        except (OSError, QAFailure):
            works = False
        if not works:
            raise QAFailure(f"{tool} does not run on this machine; nothing was checked")


def probe(path: Path) -> dict | None:
    done = _run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height,avg_frame_rate,duration:format=duration", "-of", "json", str(path)])
    try:
        data = json.loads(done.stdout)
        stream = data["streams"][0]
        return {"width": stream["width"], "height": stream["height"],
                "fps": float(Fraction(stream["avg_frame_rate"])),
                "duration_s": float(stream.get("duration") or data["format"]["duration"])}
    except (ValueError, KeyError, IndexError, ZeroDivisionError):
        return None


def check_video(path: Path, shot) -> dict:
    """Compare one file with its shot's expected output. Returns {"passed", "checks", "problems", "found"}."""
    problems: dict[str, str] = {}
    found = probe(path)
    if found is None:
        problems["decode"] = "not a readable video"
    else:
        # Short clips get a shorter limit, or a fully black or frozen one could slip under it.
        black = min(BLACK_SECONDS, shot.duration_s / 2)
        freeze = min(FREEZE_SECONDS, shot.duration_s / 2)
        done = _run([FFMPEG, "-hide_banner", "-nostats", "-xerror", "-i", str(path), "-map", "0:v:0", "-vf",
                     f"blackdetect=d={black}:pix_th=0.10,freezedetect=n=-60dB:d={freeze}", "-f", "null", "-"])
        if done.returncode:
            if "No such filter" in done.stderr:
                raise QAFailure(f"{FFMPEG} is built without a filter that qa needs")
            problems["decode"] = "video does not decode cleanly"
        if abs(found["duration_s"] - shot.duration_s) > DURATION_TOLERANCE_S:
            problems["duration"] = f"{found['duration_s']:.2f} s, expected {shot.duration_s} s"
        if abs(found["fps"] - shot.fps) > FPS_TOLERANCE:
            problems["fps"] = f"{found['fps']:.3f}, expected {shot.fps}"
        if (found["width"], found["height"]) != (shot.width, shot.height):
            problems["resolution"] = f"{found['width']}x{found['height']}, expected {shot.width}x{shot.height}"
        if m := re.search(r"black_start:\s*([\d.]+)", done.stderr):
            problems["black"] = f"black section from {m.group(1)} s"
        if m := re.search(r"freeze_start:\s*([\d.]+)", done.stderr):
            problems["frozen"] = f"frozen section from {m.group(1)} s"
    return {"passed": not problems, "problems": problems, "found": found,
            "checks": {name: name not in problems for name in CHECKS} if found else {"decode": False}}


def contact_sheet(videos: list[Path], out: Path) -> bool:
    """One middle frame per shot, in order, tiled into one image."""
    with tempfile.TemporaryDirectory() as tmp:
        count = 0
        for video in videos:
            found = probe(video)
            if not found:
                continue
            frame = Path(tmp) / f"{count + 1:03d}.png"
            _run([FFMPEG, "-v", "error", "-y", "-ss", f"{found['duration_s'] / 2:.3f}", "-i", str(video),
                  "-frames:v", "1", "-vf",
                  "scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2", str(frame)])
            count += frame.exists()
        if not count:
            return False
        columns = min(5, count)
        done = _run([FFMPEG, "-v", "error", "-y", "-i", str(Path(tmp) / "%03d.png"), "-frames:v", "1", "-vf",
                     f"tile={columns}x{math.ceil(count / columns)}:padding=8:margin=8:color=white", str(out)])
        return done.returncode == 0 and out.exists()


def run_qa(ledger, job_id: str, manifest) -> dict:
    """Check the current render of every shot and record the results."""
    _check_tools()
    shots, videos = [], []
    for shot in manifest.shots:
        render = ledger.current_render(job_id, shot.id, manifest.shot_hash(shot))
        if render is None:
            shots.append({"id": shot.id, "passed": False, "problems": {"render": "not rendered yet"}})
            continue
        result = check_video(Path(render.output_path), shot)
        ledger.add_qa(render.id, "auto", result["passed"], result)
        videos.append(Path(render.output_path))
        shots.append({"id": shot.id, "attempt": render.id, **result})
    sheet = ledger.job_dir(job_id) / "contact_sheet.png"
    sheet.unlink(missing_ok=True)
    made = contact_sheet(videos, sheet)
    passed = all(s["passed"] for s in shots)
    ledger.event(job_id, "qa", passed=passed)
    return {"passed": passed, "shots": shots, "contact_sheet": str(sheet) if made else None}
