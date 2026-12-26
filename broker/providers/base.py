"""Provider adapter contract."""
from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal
from pathlib import Path

from ..manifest import Manifest
from ..models import Attempt, RemoteJob


class Provider(ABC):
    """Errors mean:
    ProviderRejected      the submission was definitely not accepted; nothing ran.
    ProviderFailure       a definite failure.
    ProviderNetworkError  outcome unknown; the caller must not resubmit.
    ProviderDropped       a ProviderNetworkError that may pass: the runner repeats a status check that raises it.
    """
    name: str
    poll_interval_s: float = 5.0
    rate: Decimal = Decimal(0)  # USD per hour, for cost(); set to the attempt's own rate before each use

    @abstractmethod
    def check(self, manifest: Manifest) -> list[str]:
        """Free check. Returns one line per missing node, model or LoRA."""

    @abstractmethod
    def submit(self, attempt: Attempt) -> str:
        """Submit once and return the provider's job ref."""

    @abstractmethod
    def poll(self, ref: str) -> RemoteJob: ...

    @abstractmethod
    def cancel(self, ref: str) -> None: ...

    @abstractmethod
    def fetch(self, ref: str, destination: Path) -> None: ...

    @abstractmethod
    def cost(self, ref: str) -> Decimal | None:
        """Actual cost in USD, or None if it cannot be read."""

    @abstractmethod
    def list_running(self) -> list[RemoteJob]:
        """Everything queued or running on the account. It does not say which attempt a job belongs to."""


def missing_items(manifest: Manifest, nodes: set[str], models: set[str], loras: set[str]) -> list[str]:
    return ([f"missing node: {n}" for n in manifest.required_nodes if n not in nodes]
            + [f"missing model: {m}" for m in manifest.required_models if m not in models]
            + [f"missing LoRA: {x}" for x in manifest.required_loras if x not in loras])
