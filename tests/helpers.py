"""Shared fixtures: a temp CRB_HOME, small manifests, a fast clock, an in-process CLI."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from broker import cli  # noqa: E402
from broker.ledger import Ledger  # noqa: E402
from broker.providers.fake import FakeProvider  # noqa: E402

EXAMPLE = ROOT / "examples" / "vertical-product-spot-10.json"
WORKFLOW = {
    "1": {"class_type": "LoadImage", "inputs": {"image": "{{image}}"}},
    "2": {"class_type": "KSampler", "inputs": {"seed": "{{seed}}"}},
}


class FakeClock:
    def __init__(self):
        self.time = 1_000_000.0
        self.passed = 0.0  # real waiting, whatever the clock is set to
        self.on_sleep = None

    def now(self):
        return self.time

    def monotonic(self):
        return self.passed

    def sleep(self, seconds):
        self.time += seconds
        self.passed += seconds
        if self.on_sleep:
            self.on_sleep()


class BrokerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="crb-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        patcher = mock.patch.dict(os.environ, {"CRB_HOME": str(self.home), "CRB_TEST_APPROVE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = FakeClock()
        self.log = ""  # everything the CLI printed during the test

    def write_manifest(self, shots=1, **changes):
        """Small, quick shots. rate=3600 with a 10 s limit makes one reservation cost exactly $10."""
        folder = self.tmp / "project"
        folder.mkdir(exist_ok=True)
        (folder / "workflow_api.json").write_text(json.dumps(WORKFLOW))
        (folder / "still.png").write_bytes(b"placeholder still")
        data = {
            "client_ref": "ref-a1", "format": "vertical-product-spot", "provider": "fake", "gpu": "test-gpu",
            "gpu_rate_usd_per_hour": 3.6, "timeout_seconds": 90, "startup_seconds": 10, "cap_usd": 50,
            "smoke": False, "models": [], "nodes": [], "loras": [],
            "shots": [{"id": f"s{i:02d}", "workflow": "workflow_api.json", "inputs": {"image": "still.png"},
                       "seed": i, "output": {"duration_s": 1.0, "fps": 16, "width": 90, "height": 160}}
                      for i in range(1, shots + 1)],
        }
        data.update(changes)
        path = folder / "manifest.json"
        path.write_text(json.dumps(data))
        return path

    def scenario(self, plan):
        folder = self.home / "fake_provider"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "scenario.json").write_text(json.dumps(plan))

    def crb(self, *argv, code=0, **deps):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = cli.main([str(a) for a in argv], clock=self.clock, **deps)
        self.log += out.getvalue() + err.getvalue()
        self.assertEqual(got, code, f"crb {argv}: {out.getvalue()}{err.getvalue()}")
        return out.getvalue()

    def plan(self, manifest=None, **changes):
        path = manifest or self.write_manifest(**changes)
        return json.loads(self.crb("plan", path, "--json"))["job"]

    def approved(self, cap=50, **changes):
        job = self.plan(**changes)
        self.crb("approve", job, "--cap", cap)
        return job

    def status(self, job):
        return json.loads(self.crb("status", job, "--json"))

    @property
    def remote(self):
        return FakeProvider(self.home / "fake_provider")

    @property
    def submits(self):
        return self.remote.state["submits"]

    def ledger(self):
        ledger = Ledger(self.home)
        self.addCleanup(ledger.close)
        return ledger
