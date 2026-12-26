"""Load, validate, hash and freeze job manifests (JSON)."""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import ManifestError, usd

_HERE = Path(__file__).resolve().parent
# An installed copy has the formats inside the package; this repository has them next to it.
FORMATS_DIR = _HERE / "formats" if (_HERE / "formats").is_dir() else _HERE.parent / "formats"
PROVIDERS = ("fake", "comfy_cloud")
HARD_CAP_USD = Decimal("50.00")
SMOKE_CAP_USD = Decimal("5.00")

_TOP_FIELDS = {
    "client_ref", "format", "provider", "gpu", "gpu_rate_usd_per_hour", "timeout_seconds",
    "startup_seconds", "shots", "models", "nodes", "loras", "cap_usd", "smoke",
}
_SHOT_FIELDS = {"id", "workflow", "inputs", "seed", "output"}
_OUTPUT_FIELDS = {"duration_s", "fps", "width", "height"}
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
_PHONE_RE = re.compile(r"\d{3}[-_]?\d{3}[-_]?\d{4}")
_KEY_RE = re.compile(r"(?i)comfyui-[a-z0-9]{20,}|bearer\s+\S{8,}")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_MODEL_FILE_RE = re.compile(r"(?i)\.(safetensors|ckpt|gguf|pth|pt)$")


def file_sha256(path: Path | str) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _hash(data: Any) -> str:
    return hashlib.sha256(canonical_json(data).encode()).hexdigest()


def is_file_input(key: str) -> bool:
    return key == "image" or key.endswith(("_image", "_video", "_audio", "_file"))


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _fill(value: Any, variables: dict) -> Any:
    if isinstance(value, dict):
        return {k: _fill(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, variables) for v in value]
    if isinstance(value, str):
        whole = _PLACEHOLDER_RE.fullmatch(value)
        if whole:  # keep the variable's own type (int seed stays int)
            return variables[whole.group(1)]
        return _PLACEHOLDER_RE.sub(lambda m: str(variables[m.group(1)]), value)
    return value


@dataclass(frozen=True)
class Shot:
    id: str
    workflow: str
    inputs: dict
    seed: int
    duration_s: float
    fps: float
    width: int
    height: int


class Manifest:
    """A validated manifest. `files` maps each path written in it to (real path, sha256)."""

    def __init__(self, raw: dict, files: dict[str, tuple[Path, str]], workflows: dict[str, dict]):
        self.raw = raw
        self.files = files
        self._workflows = workflows
        self.client_ref: str = raw["client_ref"]
        self.format: str = raw["format"]
        self.provider: str = raw["provider"]
        self.gpu: str = raw["gpu"]
        self.rate = Decimal(str(raw["gpu_rate_usd_per_hour"]))
        self.timeout_seconds = raw["timeout_seconds"]
        self.startup_seconds = raw["startup_seconds"]
        self.cap_usd = Decimal(str(raw["cap_usd"]))
        self.smoke: bool = raw["smoke"]
        self.shots = [Shot(s["id"], s["workflow"], s["inputs"], s["seed"], **s["output"]) for s in raw["shots"]]
        self.hash = _hash({"manifest": raw, "files": {ref: sha for ref, (_, sha) in files.items()}})

    # What the provider must have. Workflow contents count even if the manifest forgot to list them.
    @property
    def required_nodes(self) -> list[str]:
        used = {n["class_type"] for wf in self._workflows.values() for n in wf.values()}
        return sorted(used | set(self.raw["nodes"]))

    @property
    def required_loras(self) -> list[str]:
        return sorted(set(self.raw["loras"]))

    @property
    def required_models(self) -> list[str]:
        used = {s for wf in self._workflows.values() for s in _strings(wf) if _MODEL_FILE_RE.search(s)}
        return sorted((used | set(self.raw["models"])) - set(self.raw["loras"]))

    @property
    def reservation_usd(self) -> Decimal:
        seconds = Decimal(str(self.timeout_seconds)) + Decimal(str(self.startup_seconds))
        return usd(seconds * self.rate / Decimal(3600))

    @property
    def estimate_usd(self) -> Decimal:
        """Worst case for one attempt per shot."""
        return self.reservation_usd * len(self.shots)

    def shot(self, shot_id: str) -> Shot:
        for shot in self.shots:
            if shot.id == shot_id:
                return shot
        raise ManifestError(f"no such shot: {shot_id}")

    def _shot_files(self, shot: Shot) -> dict[str, str]:
        refs = [shot.workflow] + [v for k, v in shot.inputs.items() if is_file_input(k)]
        return {ref: self.files[ref][1] for ref in refs}

    def shot_hash(self, shot: Shot) -> str:
        """Everything that decides what the shot looks like; caps and timeouts do not."""
        raw = next(s for s in self.raw["shots"] if s["id"] == shot.id)
        return _hash({"shot": raw, "files": self._shot_files(shot)})

    def render_workflow(self, shot: Shot) -> dict:
        return _fill(self._workflows[shot.workflow], self._variables(shot))

    def _upload_name(self, ref: str) -> str:
        """Content-addressed, so the original file name never leaves this Mac."""
        return self.files[ref][1][:16] + Path(ref).suffix

    def upload_files(self, shot: Shot) -> dict[str, tuple[Path, str]]:
        """The shot's input files, by the name `render_workflow` puts in the workflow."""
        return {self._upload_name(v): self.files[v] for k, v in shot.inputs.items() if is_file_input(k)}

    def _variables(self, shot: Shot) -> dict:
        variables = {
            "seed": shot.seed, "duration_s": shot.duration_s, "fps": shot.fps,
            "width": shot.width, "height": shot.height, "frames": round(shot.duration_s * shot.fps),
        }
        for key, value in shot.inputs.items():
            if is_file_input(key):
                value = self._upload_name(value)
            variables[key] = value
        return variables

    def freeze(self, dest: Path) -> None:
        """Copy the manifest and every referenced file so later edits cannot reach a submission."""
        dest.mkdir(parents=True, exist_ok=True)
        index = {}
        for ref, (path, sha) in self.files.items():
            index[ref] = sha + Path(ref).suffix
            shutil.copyfile(path, dest / index[ref])
        (dest / "files.json").write_text(json.dumps(index, indent=2, sort_keys=True))
        (dest / "manifest.json").write_text(json.dumps(self.raw, indent=2, sort_keys=True))
        if load_frozen(dest).hash != self.hash:
            raise ManifestError("a referenced file changed while the manifest was being frozen; plan again")


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ManifestError(f"duplicate key in JSON: {key}")
        out[key] = value
    return out


def _bad_constant(name):
    raise ManifestError(f"{name} is not allowed in JSON")


def _finite(text):
    value = float(text)
    if math.isinf(value):  # 1e999; it could not be written back as JSON
        raise ManifestError(f"{text} is too large for a number in JSON")
    return value


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"),
                          object_pairs_hook=_no_duplicates, parse_constant=_bad_constant, parse_float=_finite)
    except OSError as exc:
        raise ManifestError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise ManifestError(f"{path} is not valid JSON: {exc}") from exc


def _fields(data: Any, allowed: set[str], where: str) -> None:
    if not isinstance(data, dict):
        raise ManifestError(f"{where} must be an object")
    if missing := allowed - data.keys():
        raise ManifestError(f"{where} is missing: {', '.join(sorted(missing))}")
    if extra := data.keys() - allowed:
        raise ManifestError(f"{where} has unknown fields: {', '.join(sorted(extra))}")


def _number(value: Any, where: str, low: float, high: float, *, integer=False, above_low=False) -> None:
    ok = isinstance(value, int if integer else (int, float)) and not isinstance(value, bool)
    if not ok or not low <= value <= high or (above_low and value == low):
        kind = "a whole number" if integer else "a number"
        raise ManifestError(f"{where} must be {kind} {'above' if above_low else 'from'} {low} up to {high}")


def _text(value: Any, where: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{where} must be non-empty text")


def check_client_ref(value: Any) -> None:
    _text(value, "client_ref")
    digits_only = not re.search(r"[A-Za-z]", value) and len(re.sub(r"\D", "", value)) >= 7
    if "@" in value or _PHONE_RE.search(value) or digits_only:
        raise ManifestError("client_ref looks like an email or phone number; use an opaque reference")
    if not _REF_RE.fullmatch(value):
        raise ManifestError("client_ref must be an opaque reference: letters, digits, - and _ (max 64)")


def load_format(name: Any) -> dict:
    _text(name, "format")
    path = FORMATS_DIR / f"{name}.yaml"
    if not _REF_RE.fullmatch(name) or not path.is_file():
        raise ManifestError(f"unknown format: {name}")
    return _read_json(path)  # JSON is valid YAML, so the standard library is enough


def _check_workflow(wf: Any, ref: str) -> dict:
    if not isinstance(wf, dict) or not wf:
        raise ManifestError(f"{ref} is not an API-format workflow")
    for node_id, node in wf.items():
        if not isinstance(node, dict) or not isinstance(node.get("class_type"), str) \
                or not isinstance(node.get("inputs"), dict):
            raise ManifestError(f"{ref}: node {node_id} is not API format (export with 'Save (API Format)')")
    return wf


def _validate(raw: Any) -> None:
    _fields(raw, _TOP_FIELDS, "manifest")
    if any(_KEY_RE.search(s) for s in _strings(raw)):
        raise ManifestError("the manifest contains something that looks like an API key; remove it")
    check_client_ref(raw["client_ref"])
    fmt = load_format(raw["format"])
    if raw["provider"] not in PROVIDERS:
        raise ManifestError(f"provider must be one of: {', '.join(PROVIDERS)}")
    _text(raw["gpu"], "gpu")
    _number(raw["gpu_rate_usd_per_hour"], "gpu_rate_usd_per_hour", 0, 1_000_000, above_low=True)
    _number(raw["timeout_seconds"], "timeout_seconds", 0, 3600, above_low=True)
    _number(raw["startup_seconds"], "startup_seconds", 0, 3600)
    if not isinstance(raw["smoke"], bool):
        raise ManifestError("smoke must be true or false")
    limit = SMOKE_CAP_USD if raw["smoke"] else HARD_CAP_USD
    _number(raw["cap_usd"], "cap_usd", 0, float(limit), above_low=True)
    for name in ("models", "nodes", "loras"):
        if not isinstance(raw[name], list):
            raise ManifestError(f"{name} must be a list")
        for item in raw[name]:
            _text(item, f"every entry in {name}")
    shots = raw["shots"]
    if not isinstance(shots, list) or not shots:
        raise ManifestError("shots must be a non-empty list")
    if len(shots) > fmt["max_shots"]:
        raise ManifestError(f"format {raw['format']} allows at most {fmt['max_shots']} shots")
    seen = set()
    for i, shot in enumerate(shots, 1):
        _fields(shot, _SHOT_FIELDS, f"shot {i}")
        if not isinstance(shot["id"], str) or not _SHOT_ID_RE.fullmatch(shot["id"]):
            raise ManifestError(f"shot {i}: id must be letters, digits, - and _")
        where = f"shot {shot['id']}"
        if shot["id"].lower() in seen:
            raise ManifestError(f"{where}: duplicate id")
        seen.add(shot["id"].lower())
        _text(shot["workflow"], f"{where} workflow")
        _number(shot["seed"], f"{where} seed", 0, 2**64 - 1, integer=True)
        if not isinstance(shot["inputs"], dict) or "image" not in shot["inputs"]:
            raise ManifestError(f"{where}: inputs must include the still 'image'")
        for key, value in shot["inputs"].items():
            if is_file_input(key):
                _text(value, f"{where} input {key}")
            elif not isinstance(value, (str, int, float, bool)):
                raise ManifestError(f"{where} input {key} must be text, a number or true/false")
        out = shot["output"]
        _fields(out, _OUTPUT_FIELDS, f"{where} output")
        _number(out["duration_s"], f"{where} duration_s", 0, 60, above_low=True)
        _number(out["fps"], f"{where} fps", 0, 120, above_low=True)
        for side in ("width", "height"):
            _number(out[side], f"{where} {side}", 16, 4096, integer=True)
            if out[side] % 2:
                raise ManifestError(f"{where} {side} must be even")
        if fmt["orientation"] == "vertical" and out["height"] <= out["width"]:
            raise ManifestError(f"{where}: format {raw['format']} is vertical, height must exceed width")


def _load(raw: Any, resolve) -> Manifest:
    _validate(raw)
    files: dict[str, tuple[Path, str]] = {}
    workflows: dict[str, dict] = {}
    for shot in raw["shots"]:
        refs = [shot["workflow"]] + [v for k, v in shot["inputs"].items() if is_file_input(k)]
        for ref in refs:
            if ref in files:
                continue
            path = resolve(ref)
            try:
                if not path.is_file():
                    raise ManifestError(f"shot {shot['id']}: file not found: {ref}")
                files[ref] = (path, file_sha256(path))
            except OSError as exc:
                raise ManifestError(f"shot {shot['id']}: cannot read {ref}: {exc.strerror}") from exc
        if shot["workflow"] not in workflows:
            workflows[shot["workflow"]] = _check_workflow(_read_json(files[shot["workflow"]][0]), shot["workflow"])
    manifest = Manifest(raw, files, workflows)
    for shot in manifest.shots:
        used = {name for s in _strings(manifest._workflows[shot.workflow]) for name in _PLACEHOLDER_RE.findall(s)}
        if unknown := used - manifest._variables(shot).keys():
            raise ManifestError(f"shot {shot.id}: workflow needs inputs not given: {', '.join(sorted(unknown))}")
        if unused := {"image", "seed"} - used:
            raise ManifestError(
                f"shot {shot.id}: {shot.workflow} never uses "
                + " or ".join("{{%s}}" % name for name in sorted(unused)))
    return manifest


def load_manifest(path: Path | str) -> Manifest:
    path = Path(path).resolve()
    return _load(_read_json(path), lambda ref: path.parent / ref)


def load_frozen(directory: Path | str) -> Manifest:
    directory = Path(directory)
    index = _read_json(directory / "files.json")
    return _load(_read_json(directory / "manifest.json"),
                 lambda ref: directory / index.get(ref, "missing"))
