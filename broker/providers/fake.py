"""Deterministic local stand-in for a cloud provider. Makes real mp4 files with ffmpeg, costs nothing.

"Remote" state lives in its own folder so it survives a crash of the broker. Behaviour per shot is
read from scenario.json in that folder, e.g. {"s01": ["fail", "success"], "s02": "hang"}: one entry
per attempt, a bare string for every attempt, "success" when nothing is listed.
"""
from __future__ import annotations

import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

from ..models import (R_CANCELLED, R_FAILED, R_RUNNING, R_SUCCEEDED, Attempt, ProviderFailure,
                      ProviderNetworkError, RemoteJob, usd)
from ..qa import FFMPEG
from .base import Provider, missing_items

NODES = {"LoadImage", "WanImageToVideo", "Wan22ImageToVideoLatent", "UNETLoader", "CLIPLoader", "VAELoader",
         "CLIPTextEncode", "KSampler", "KSamplerAdvanced", "ModelSamplingSD3", "VAEDecode", "CreateVideo",
         "SaveVideo", "LoraLoaderModelOnly"}
MODELS = {"wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors", "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
          "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "wan_2.1_vae.safetensors"}
LORAS = {"placeholder_product_style.safetensors", "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors",
         "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors"}
BEHAVIORS = {"success", "fail", "hang", "crash_after_submit", "network_error_after_submit",
             "unknown_cost", "black", "frozen", "wrong_duration"}
EXECUTION_SECONDS = 60


class SimulatedCrash(BaseException):
    """Stands in for the process dying: not an Exception, so nothing in the broker handles it."""


class FakeProvider(Provider):
    name = "fake"
    poll_interval_s = 1.0

    def __init__(self, root: Path, scenario: dict | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._state_path = self.root / "state.json"
        scenario_path = self.root / "scenario.json"
        if scenario is None:
            scenario = json.loads(scenario_path.read_text()) if scenario_path.exists() else {}
        self.scenario = scenario
        self._load()

    def _load(self) -> None:
        """Another process (say, `crb kill`) may have changed the "remote" side."""
        self.state = (json.loads(self._state_path.read_text()) if self._state_path.exists()
                      else {"submits": 0, "cancels": 0, "jobs": {}})

    def _save(self) -> None:
        tmp = self._state_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        os.replace(tmp, self._state_path)

    def _job(self, ref: str) -> dict:
        self._load()
        try:
            return self.state["jobs"][ref]
        except KeyError:
            raise ProviderFailure(f"fake provider has no job {ref}") from None

    def _behavior(self, attempt: Attempt) -> str:
        plan = self.scenario.get(attempt.shot_id, [])
        behavior = plan if isinstance(plan, str) else (plan[attempt.number - 1:attempt.number] or ["success"])[0]
        if behavior not in BEHAVIORS:
            raise ProviderFailure(f"unknown fake behaviour: {behavior}")
        return behavior

    def check(self, manifest) -> list[str]:
        return missing_items(manifest, NODES, MODELS, LORAS)

    def submit(self, attempt: Attempt) -> str:
        behavior = self._behavior(attempt)
        self._load()
        self.state["submits"] += 1
        ref = f"fake-{self.state['submits']:04d}"
        shot = attempt.shot
        self.state["jobs"][ref] = {
            "state": R_RUNNING, "behavior": behavior,
            "seconds": min(EXECUTION_SECONDS, attempt.timeout_seconds), "timeout": attempt.timeout_seconds,
            "rate": str(attempt.rate), "seed": shot.seed, "duration_s": shot.duration_s, "fps": shot.fps,
            "width": shot.width, "height": shot.height}
        self._save()
        if behavior == "crash_after_submit":
            raise SimulatedCrash(f"simulated crash after submitting {attempt.id}")
        if behavior == "network_error_after_submit":
            raise ProviderNetworkError("simulated connection drop after submission")
        return ref

    def poll(self, ref: str) -> RemoteJob:
        job = self._job(ref)
        if job["state"] == R_RUNNING and job["behavior"] != "hang":
            job["state"] = R_FAILED if job["behavior"] == "fail" else R_SUCCEEDED
            self._save()
        error = "simulated infrastructure failure" if job["state"] == R_FAILED else None
        return RemoteJob(ref, job["state"], error)

    def cancel(self, ref: str) -> None:
        job = self._job(ref)
        self.state["cancels"] += 1
        if job["state"] == R_RUNNING:
            job["state"] = R_CANCELLED
            job["seconds"] = job["timeout"]
        self._save()

    def fetch(self, ref: str, destination: Path) -> None:
        job = self._job(ref)
        if job["state"] != R_SUCCEEDED:
            raise ProviderFailure(f"fake job {ref} has no output")
        size, rate = f"{job['width']}x{job['height']}", job["fps"]
        seconds = job["duration_s"] + (1 if job["behavior"] == "wrong_duration" else 0)
        source = {
            "black": f"color=c=black:size={size}:rate={rate}:duration={seconds}",
            "frozen": f"smptebars=size={size}:rate={rate}:duration={seconds}",
        }.get(job["behavior"], f"testsrc2=size={size}:rate={rate}:duration={seconds},hue=h={job['seed'] % 360}")
        out = self.root / f"{ref}.mp4"
        done = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi", "-i", source,
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out)],
            capture_output=True, text=True)
        if done.returncode:
            raise ProviderFailure(f"fake render failed: {done.stderr.strip()}")
        Path(destination).write_bytes(out.read_bytes())

    def cost(self, ref: str) -> Decimal | None:
        job = self._job(ref)
        if job["behavior"] == "unknown_cost":
            return None
        return usd(Decimal(str(job["seconds"])) * Decimal(job["rate"]) / 3600)

    def list_running(self) -> list[RemoteJob]:
        self._load()
        return [RemoteJob(ref, job["state"]) for ref, job in self.state["jobs"].items() if job["state"] == R_RUNNING]
