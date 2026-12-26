"""Comfy Cloud adapter (v2 assets and jobs, v1 for listing). Reachable only through `--live`.

EXPERIMENTAL: unverified against the live API. It is written from docs.comfy.org/openapi-v2.yaml and
openapi-cloud.yaml, and has only been tested against mocks.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import mimetypes
import os
import re
import subprocess
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

from ..models import (R_CANCELLED, R_FAILED, R_QUEUED, R_RUNNING, R_SUCCEEDED, R_UNKNOWN, Attempt,
                      ProviderDropped, ProviderFailure, ProviderNetworkError, ProviderRejected, RemoteJob,
                      redact, register_secret, usd)
from .base import Provider, missing_items

BASE_URL = "https://cloud.comfy.org"
KEYCHAIN_SERVICE = "comfy-cloud-api"
KEY_VARIABLE = "COMFY_CLOUD_API_KEY"
ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
MAX_REDIRECTS = 5

# v2 JobStatus and v1 JobEntry words, plus common spellings. Anything not listed is treated as unknown, never as done.
_STATES = {
    "queued": R_QUEUED, "pending": R_QUEUED, "waiting": R_QUEUED,
    "running": R_RUNNING, "in_progress": R_RUNNING, "executing": R_RUNNING,
    "cancelling": R_RUNNING, "canceling": R_RUNNING,
    "succeeded": R_SUCCEEDED, "success": R_SUCCEEDED, "completed": R_SUCCEEDED,
    "failed": R_FAILED, "error": R_FAILED, "expired": R_FAILED,
    "cancelled": R_CANCELLED, "canceled": R_CANCELLED,
}


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError:
            return None


Transport = Callable[[str, str, dict, "bytes | None"], Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand redirects back to `_request`, which decides again for each hop whether the key may go along."""

    def redirect_request(self, *args, **kwargs):
        return None


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float = 60) -> Response:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as reply:
            return Response(reply.status, reply.read(), dict(reply.headers))
    except urllib.error.HTTPError as exc:
        with exc:
            return Response(exc.code, exc.read(), dict(exc.headers))


def read_keychain_key(service: str = KEYCHAIN_SERVICE) -> str:
    done = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                          capture_output=True, text=True)
    if done.returncode or not done.stdout.strip():
        raise ProviderFailure(f"no API key in Keychain service {service}")
    return done.stdout.strip()


def _env_file_value(path: Path, name: str) -> str:
    """One variable from a KEY=VALUE file. Nothing else in the file is used."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        raise ProviderFailure(f"cannot read {path}: {type(exc).__name__}") from None
    value = ""
    for line in lines:
        key, separator, rest = line.strip().removeprefix("export ").partition("=")
        if separator and key.strip() == name:  # a comment line never matches: its key starts with #
            rest = rest.strip()
            quoted = re.fullmatch(r"""(["'])(.*?)\1\s*(?:#.*)?""", rest)
            value = quoted.group(2) if quoted else re.split(r"\s+#", rest)[0]
    return value.strip()


def load_api_key() -> str:
    """Environment, then the project .env, then Keychain. Only the live path may call this."""
    key = (os.environ.get(KEY_VARIABLE, "").strip() or _env_file_value(ENV_FILE, KEY_VARIABLE)
           or read_keychain_key())
    register_secret(key)  # before anything can log it
    if not re.fullmatch(r"[!-~]+", key):
        raise ProviderFailure(f"the value of {KEY_VARIABLE} is not a usable API key")
    return key


def _multipart(fields: dict[str, str], filename: str, content_type: str, content: bytes) -> tuple[bytes, str]:
    """Returns (body, Content-Type). The file goes last: Comfy Cloud ignores every part after it."""
    boundary = f"crb-{uuid.uuid4().hex}"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
             for name, value in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                 f"Content-Type: {content_type}\r\n\r\n".encode())
    return b"".join([*parts, content, f"\r\n--{boundary}--\r\n".encode()]), f"multipart/form-data; boundary={boundary}"


def _replace(value: Any, assets: dict[str, dict]) -> Any:
    """Swap every string that is an uploaded file's name for its asset reference."""
    if isinstance(value, dict):
        return {k: _replace(v, assets) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace(v, assets) for v in value]
    if isinstance(value, str):
        if value in assets:
            return assets[value]
        if any(name in value for name in assets):
            raise ProviderRejected("the workflow uses an input file name inside a longer text; "
                                   "the placeholder must be the whole value")
    return value


def _option_strings(value: Any) -> set[str]:
    """Every string inside a node's input options; loader nodes list installed files there."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return set().union(*map(_option_strings, value)) if value else set()
    return set()


def _output_url(output: dict) -> str | None:
    url, asset_id = output.get("url"), output.get("id")
    if isinstance(url, str) and (urlsplit(url).scheme or url.startswith("/")):
        return url
    if isinstance(asset_id, str) and asset_id:  # no url, or one relative to an unknown place
        return f"/api/v2/assets/{quote(asset_id, safe='')}/content"
    return None


def _is_video(output: dict) -> bool:
    return (output.get("type") == "video" or str(output.get("content_type")).startswith("video/")
            or any(urlsplit(str(output.get(k))).path.lower().endswith((".mp4", ".webm", ".mov"))
                   for k in ("name", "url")))


class ComfyCloudProvider(Provider):
    name = "comfy_cloud"
    poll_interval_s = 5.0

    def __init__(self, api_key: str, gpu_rate_usd_per_hour: Decimal, transport: Transport = urllib_transport,
                 base_url: str = BASE_URL):
        register_secret(api_key)
        self._key = api_key
        self.rate = Decimal(str(gpu_rate_usd_per_hour))
        self.transport = transport
        self.base_url = base_url
        self._assets: dict[str, dict] = {}  # sha256 of a local file -> its asset reference, for this run

    def _auth(self, url: str) -> dict:
        """v1 takes X-API-Key, v2 takes a bearer token. The key only ever goes to Comfy Cloud."""
        parts = urlsplit(url)
        if parts.netloc != urlsplit(self.base_url).netloc:
            return {}
        if parts.path.startswith("/api/") and not parts.path.startswith("/api/v2/"):
            return {"X-API-Key": self._key}
        return {"Authorization": f"Bearer {self._key}"}

    def _request(self, method: str, url: str, body: Any = None, headers: dict | None = None) -> Response:
        """`body` is sent as JSON, or as it is when it is bytes. Redirects are followed for GET only."""
        url = urljoin(self.base_url, url)
        headers = {"Accept": "*/*", **(headers or {})}
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        for _ in range(MAX_REDIRECTS + 1):
            if urlsplit(url).scheme != "https":
                raise ProviderFailure("refusing a non-https URL from the provider")
            try:
                reply = self.transport(method, url, {**headers, **self._auth(url)}, body)
            except (OSError, http.client.HTTPException) as exc:  # URLError and timeouts are OSErrors
                raise ProviderDropped(redact(f"{method} {urlsplit(url).path}: {exc}")) from None
            location = next((v for k, v in reply.headers.items() if k.lower() == "location"), None)
            if method != "GET" or reply.status not in (301, 302, 303, 307, 308) or not location:
                return reply
            url = urljoin(url, location)
        raise ProviderDropped(f"{method}: more than {MAX_REDIRECTS} redirects")

    @staticmethod
    def _describe(what: str, reply: Response) -> str:
        return redact(f"{what}: HTTP {reply.status} {reply.body[:300].decode('utf-8', 'replace')}")

    def _read(self, url: str) -> Response:
        """GET a status. Being sent to a page that is not https, such as a wifi sign-in, is no answer."""
        try:
            return self._request("GET", url)
        except ProviderFailure as exc:
            raise ProviderDropped(str(exc)) from None

    def _unreadable(self, what: str, reply: Response) -> ProviderNetworkError:
        """A refusal stands. A server error or a proxy's page instead of an answer may be gone at the next try."""
        refused = 400 <= reply.status < 500 and reply.status not in (408, 429)
        return (ProviderNetworkError if refused else ProviderDropped)(self._describe(what, reply))

    def check(self, manifest) -> list[str]:
        reply = self._request("GET", "/api/object_info")
        info = reply.json()
        if reply.status != 200 or not isinstance(info, dict):
            raise ProviderFailure(self._describe("object_info", reply))
        files = _option_strings([node.get("input", {}) for node in info.values() if isinstance(node, dict)])
        return missing_items(manifest, set(info), files, files)

    def _upload(self, name: str, path: Path, sha256: str) -> dict:
        """Upload one input file, once per run, and return the reference to put in the workflow."""
        if sha256 in self._assets:
            return self._assets[sha256]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ProviderRejected("an input file has an unusual file extension")
        content = Path(path).read_bytes()
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ProviderRejected(f"input file {name} changed since it was approved")
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        body, content_type = _multipart({"content_type": kind, "file_path": name}, name, kind, content)
        reply = self._request("POST", "/api/v2/assets", body, {"Content-Type": content_type})
        data = reply.json()
        if reply.status not in (200, 201) or not isinstance(data, dict) \
                or not isinstance(data.get("id"), str) or not data["id"]:
            raise ProviderRejected(self._describe("still upload failed", reply))
        info = {k: data[k] for k in ("id", "hash", "file_path") if isinstance(data.get(k), str)}
        self._assets[sha256] = {"__type": "core/ASSET", "info": info}
        return self._assets[sha256]

    def submit(self, attempt: Attempt) -> str:
        try:
            workflow = _replace(attempt.workflow, {name: self._upload(name, path, sha)
                                                   for name, (path, sha) in attempt.files.items()})
        except ProviderRejected:
            raise
        except Exception as exc:  # whatever it was, no job was requested yet, so nothing can be running
            raise ProviderRejected(f"still upload failed, nothing was submitted: {exc}") from exc
        reply = self._request("POST", "/api/v2/jobs", {"workflow": workflow}, {"Idempotency-Key": attempt.id})
        data = reply.json()
        if 200 <= reply.status < 300:
            if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]:
                return data["id"]
            raise ProviderNetworkError("submission accepted but the reply had no job id")
        if reply.status == 422 and (not reply.body or b"idempoten" in reply.body.lower()):
            # The key was already used: an earlier request got through. Never submit again.
            if attempt.provider_ref:
                return attempt.provider_ref
            raise ProviderNetworkError(f"idempotency key {attempt.id} was already used and no job id is stored")
        if reply.status in (400, 401, 402, 403, 404, 413, 422, 429):
            raise ProviderRejected(self._describe("submission rejected", reply))
        raise ProviderNetworkError(self._describe("submission outcome unknown", reply))

    def _get_job(self, ref: str) -> dict:
        reply = self._read(f"/api/v2/jobs/{quote(ref, safe='')}")
        data = reply.json()
        if reply.status != 200 or not isinstance(data, dict):
            raise self._unreadable(f"cannot read job {ref}", reply)
        return data

    def poll(self, ref: str) -> RemoteJob:
        data = self._get_job(ref)
        state = _STATES.get(str(data.get("status", "")).lower(), R_UNKNOWN)
        error = data.get("error")
        return RemoteJob(ref, state, error=redact(error) if error else None)

    def cancel(self, ref: str) -> None:
        reply = self._request("POST", f"/api/v2/jobs/{quote(ref, safe='')}/cancel")
        if 200 <= reply.status < 300:
            return
        kind = ProviderFailure if reply.status in (404, 409) else ProviderNetworkError
        raise kind(self._describe(f"cannot cancel job {ref}", reply))

    def fetch(self, ref: str, destination: Path) -> None:
        outputs = [o for o in self._get_job(ref).get("outputs") or [] if isinstance(o, dict) and _output_url(o)]
        if not outputs:
            raise ProviderFailure(f"job {ref} finished without a downloadable output")
        # The content URL redirects to signed storage; `_request` follows it without the key.
        reply = self._request("GET", _output_url(next(filter(_is_video, outputs), outputs[0])))
        if reply.status != 200 or not reply.body:
            raise ProviderNetworkError(self._describe(f"cannot download output of {ref}",
                                                      Response(reply.status)))
        destination = Path(destination)
        tmp = destination.with_name(destination.name + ".part")
        tmp.write_bytes(reply.body)
        os.replace(tmp, destination)

    def cost(self, ref: str) -> Decimal | None:
        try:
            metrics = self._get_job(ref).get("metrics")
        except ProviderNetworkError:
            return None
        ms = metrics.get("execution_ms") if isinstance(metrics, dict) else None
        if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 0 <= ms < float("inf"):
            return None
        return usd(Decimal(str(ms)) / 1000 * self.rate / 3600)

    def list_running(self) -> list[RemoteJob]:
        # v2 answers 501 for listing on Comfy Cloud. A long list may arrive in pages; callers that need
        # it empty (kill --all) cancel what they see and ask again.
        reply = self._read("/api/jobs?status=pending,in_progress")
        data = reply.json()
        jobs = data.get("jobs") if isinstance(data, dict) else data
        if reply.status != 200 or not isinstance(jobs, list) \
                or not all(isinstance(j, dict) and isinstance(j.get("id"), str) for j in jobs):
            raise self._unreadable("cannot list running jobs", reply)
        return [RemoteJob(j["id"], _STATES.get(str(j.get("status", "")).lower(), R_UNKNOWN)) for j in jobs]
