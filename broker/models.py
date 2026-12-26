"""Shared types: exit codes, errors, money, clock, redaction."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal
from typing import Any

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_APPROVAL = 3
EXIT_CAP = 4
EXIT_PROVIDER = 5
EXIT_QA = 6
EXIT_UNKNOWN = 7

# Attempt states
RESERVED = "reserved"
SUBMITTED = "submitted"
SUCCEEDED = "succeeded"
FAILED = "failed"
KILLED = "killed"
UNKNOWN = "unknown"
OPEN_STATES = (RESERVED, SUBMITTED, UNKNOWN)  # the remote side may still be running

# Remote states reported by a provider
R_QUEUED, R_RUNNING = "queued", "running"
R_SUCCEEDED, R_FAILED, R_CANCELLED = "succeeded", "failed", "cancelled"
R_UNKNOWN = "unknown"
R_TERMINAL = (R_SUCCEEDED, R_FAILED, R_CANCELLED)


class BrokerError(Exception):
    exit_code = 1
    reason = "error"

    def __init__(self, message: str, *, reason: str | None = None, exit_code: int | None = None):
        super().__init__(message)
        if reason:
            self.reason = reason
        if exit_code is not None:
            self.exit_code = exit_code


class ManifestError(BrokerError):
    exit_code, reason = EXIT_INVALID, "invalid_manifest"


class UsageError(BrokerError):
    exit_code, reason = EXIT_INVALID, "usage"


class ApprovalRequired(BrokerError):
    exit_code, reason = EXIT_APPROVAL, "approval_required"


class PausedAt40(ApprovalRequired):
    reason = "paused_at_40"


class CapExceeded(BrokerError):
    exit_code, reason = EXIT_CAP, "cap_would_be_exceeded"


class ProviderFailure(BrokerError):
    exit_code, reason = EXIT_PROVIDER, "provider_failure"


class ProviderRejected(ProviderFailure):
    """The provider definitely did not accept the submission, so nothing ran."""
    reason = "submission_rejected"


class LiveLocked(BrokerError):
    exit_code, reason = EXIT_PROVIDER, "live_locked"


class QAFailure(BrokerError):
    exit_code, reason = EXIT_QA, "qa_failure"


class UnknownRemote(BrokerError):
    """We cannot tell what the remote side is doing. Never resubmit on this."""
    exit_code, reason = EXIT_UNKNOWN, "unknown_remote_state"


class ProviderNetworkError(UnknownRemote):
    pass


class ProviderDropped(ProviderNetworkError):
    """The request got no usable answer. A read may be asked again; a submission never."""


_USD_STEP = Decimal("0.000001")


def usd(value: Any) -> Decimal:
    """Money as Decimal, rounded up to a millionth of a dollar (never under-counts)."""
    return Decimal(str(value)).quantize(_USD_STEP, rounding=ROUND_UP)


def usd_str(value: Decimal | None) -> str | None:
    return None if value is None else f"{value:.6f}"


class Clock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        """For measuring: nobody can set it. It stands still while the Mac sleeps."""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass
class Attempt:
    id: str
    job_id: str
    shot_id: str
    number: int
    manifest_hash: str
    shot_hash: str
    state: str
    provider: str
    reserved_usd: Decimal
    limit_seconds: float
    provider_ref: str | None = None
    actual_usd: Decimal | None = None
    submitted_at: float | None = None
    output_path: str | None = None
    output_sha256: str | None = None
    error: str | None = None
    live: bool = False  # sent to the real, paid service
    # Submission payload. Filled in by the Spend Guard only, never stored.
    shot: Any = None
    workflow: dict | None = field(default=None, repr=False)
    files: dict = field(default_factory=dict, repr=False)  # name used in the workflow -> (local path, sha256)
    timeout_seconds: float | None = None
    gpu: str | None = None
    rate: Decimal | None = None

    @property
    def reserved_rate(self) -> Decimal:
        """USD per hour behind the reservation, which was rounded up: a cost at this rate never under-counts."""
        return self.reserved_usd * 3600 / Decimal(str(self.limit_seconds))


@dataclass(frozen=True)
class RemoteJob:
    ref: str
    state: str
    error: str | None = None


# --- secrets -----------------------------------------------------------------

_known_secrets: set[str] = set()
_PATTERNS = (
    re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?)[^\r\n\"',}]+"),
    re.compile(r"(?i)(x-api-key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(bearer\s+)[^\s\"',}]+"),
    re.compile(r"(?i)(comfyui-)[A-Za-z0-9_\-]+"),
)


def register_secret(value: str) -> None:
    if value:
        _known_secrets.add(value)


def redact(text: Any) -> str:
    out = str(text)
    for secret in _known_secrets:
        out = out.replace(secret, "[REDACTED]")
    for pattern in _PATTERNS:
        out = pattern.sub(r"\1[REDACTED]", out)
    return out


def redact_json(data: Any, **options) -> str:
    """JSON text with every string in it redacted. Redacting the finished text could eat an escaped quote."""
    def clean(value):
        if isinstance(value, dict):
            return {redact(k): clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value if value is None or isinstance(value, (bool, int, float)) else redact(value)
    return json.dumps(clean(data), **options)
