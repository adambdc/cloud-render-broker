"""Limits, unknown states, approvals, kill, manifest rules and QA details beyond the numbered checks."""
import io
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from helpers import ROOT, BrokerCase

from broker.guard import effective_cap
from broker.manifest import Shot, load_manifest
from broker.models import ManifestError, redact, usd
from broker.qa import FFMPEG, check_video
from broker.runner import run_lock

TEN_DOLLARS = {"gpu_rate_usd_per_hour": 3600, "timeout_seconds": 10, "startup_seconds": 0}


class Money(BrokerCase):
    def test_pause_at_40_then_resume(self):
        job = self.approved(shots=5, **TEN_DOLLARS)
        self.crb("run", job, code=3)  # three shots cost $30; the fourth would reach $40.00
        status = self.status(job)
        self.assertEqual((status["state"], status["reason"]), ("halted", "paused_at_40"))
        self.assertEqual(self.submits, 3)
        self.crb("run", job, code=3)  # still paused without a yes
        self.assertEqual(self.submits, 3)
        self.crb("resume", job)
        self.crb("run", job)  # up to exactly $50
        self.assertEqual(self.status(job)["spent_usd"], "50.000000")

    def test_new_approval_needs_its_own_yes(self):
        job = self.approved(shots=5, **TEN_DOLLARS)
        self.crb("run", job, code=3)
        self.crb("resume", job)
        self.crb("approve", job, "--cap", 50)
        self.crb("run", job, code=3)

    def test_resume_only_when_paused(self):
        self.crb("resume", self.approved(), code=2)

    def test_smoke_job_is_capped_at_5(self):
        job = self.approved(cap=50, smoke=True, cap_usd=5, gpu_rate_usd_per_hour=5.01,
                            timeout_seconds=3600, startup_seconds=0)
        self.crb("run", job, code=4)
        self.assertEqual(self.submits, 0)
        self.crb("plan", self.write_manifest(smoke=True, cap_usd=5.01), code=2)

    def test_nothing_raises_a_cap(self):
        d = Decimal
        self.assertEqual(effective_cap(d(900), d(900), False), d(50))
        self.assertEqual(effective_cap(d(900), d(900), True), d(5))
        self.assertEqual(effective_cap(d(12), d(50), False), d(12))
        self.crb("plan", self.write_manifest(cap_usd=50.01), code=2)

    def test_approved_cap_is_enforced(self):
        job = self.approved(cap=15, shots=2, **TEN_DOLLARS)
        self.crb("run", job, code=4)
        self.assertEqual(self.submits, 1)

    def test_fourth_attempt_refused(self):
        self.scenario({"s01": "fail"})
        job = self.approved()
        self.crb("run", job, code=5)
        self.assertEqual(self.submits, 3)
        self.crb("run", job, code=5)
        self.assertEqual(self.submits, 3)

    def test_revisions_count_as_attempts_and_spend_survives_replanning(self):
        job = self.approved()
        for _ in range(3):
            self.crb("run", job)
            self.crb("review", job, "s01", "fail", "--reason", "wrong label")
        path = self.write_manifest(gpu="other-gpu")
        self.crb("plan", path, "--job", job)
        self.crb("approve", job, "--cap", 50)
        self.crb("run", job, code=6)
        self.assertEqual(self.submits, 3)
        self.assertGreater(Decimal(self.status(job)["spent_usd"]), 0)

    def test_infra_failure_retries_within_budget(self):
        self.scenario({"s01": ["fail", "success"]})
        job = self.approved()
        self.crb("run", job)
        self.assertEqual([a["state"] for a in self.status(job)["shots"][0]["attempts"]], ["failed", "succeeded"])

    def test_unknown_cost_keeps_the_reservation(self):
        self.scenario({"s01": "unknown_cost"})
        job = self.approved()
        self.crb("run", job)
        status = self.status(job)
        self.assertEqual((status["spent_usd"], status["reservations_usd"]), ("0.000000", "0.100000"))

    def test_money_rounds_up(self):
        self.assertEqual(usd("0.0000001"), Decimal("0.000001"))

    def test_reconcile(self):
        job = self.approved(**TEN_DOLLARS)
        self.crb("run", job)
        result = json.loads(self.crb("reconcile", job, "--billed", "10.50"))
        self.assertEqual((result["difference_usd"], result["difference_percent"]), ("0.500000", "5.00"))


class UnknownState(BrokerCase):
    def test_network_error_after_submit_halts_with_7_and_keeps_reservation(self):
        self.scenario({"s01": "network_error_after_submit"})
        job = self.approved(shots=2)
        for _ in range(2):  # running again looks, and still does not resubmit
            self.crb("run", job, code=7)
            status = self.status(job)
            self.assertEqual((status["state"], status["reason"]), ("halted", "unknown_remote_state"))
            self.assertEqual(status["shots"][0]["attempts"][0]["state"], "unknown")
            self.assertEqual(status["reservations_usd"], "0.100000")
            self.assertEqual(self.submits, 1)
        self.crb("kill", job, code=7)      # it cannot tell which remote job is this one
        self.crb("kill", "--all")          # so stop everything; then it is certain
        self.assertEqual(self.remote.list_running(), [])
        self.assertEqual(self.status(job)["reservations_usd"], "0.100000")

    def test_a_listed_job_is_not_matched_to_an_attempt_without_a_ref(self):
        """No provider says which attempt a running job belongs to, so neither run nor kill may guess."""
        self.scenario({"s01": "network_error_after_submit"})
        job = self.approved()
        self.crb("run", job, code=7)
        self.assertEqual([j.ref for j in self.remote.list_running()], ["fake-0001"])
        self.crb("run", job, code=7)
        self.assertIn("no job id was stored", self.log)
        [problem] = json.loads(self.crb("kill", job, code=7))["problems"]
        self.assertIn("cannot be identified; use `crb kill --all`", problem)
        self.assertEqual(self.ledger().attempts(job)[0].provider_ref, None)
        self.assertEqual((self.submits, self.remote.state["cancels"]), (1, 0))

    def test_kill_while_running_stops_the_runner(self):
        self.scenario({"s01": "hang"})
        job = self.approved(shots=2)

        def kill_once():
            self.clock.on_sleep = None
            self.crb("kill", job)
        self.clock.on_sleep = kill_once
        self.crb("run", job, code=5)
        self.assertEqual(self.submits, 1)
        self.assertEqual(self.remote.list_running(), [])
        self.assertEqual(self.status(job)["state"], "killed")

    def test_only_one_runner_at_a_time(self):
        job = self.approved()
        with run_lock(self.home):
            self.crb("run", job, code=7)
        self.assertEqual(self.submits, 0)


class Approval(BrokerCase):
    def test_needs_a_terminal(self):
        job = self.plan()
        with mock.patch.dict(os.environ, {"CRB_TEST_APPROVE": ""}), \
                mock.patch.object(sys, "stdin", io.StringIO()):
            self.crb("approve", job, "--cap", 50, code=3)
        self.crb("run", job, code=3)

    def test_bypass_does_not_work_outside_temp(self):
        from broker import cli
        with mock.patch.object(sys, "stdin", io.StringIO()):
            with self.assertRaises(cli.ApprovalRequired):
                cli._human_yes(Path.home() / "crb", "?")

    def test_replanning_the_same_manifest_after_kill_needs_approval(self):
        job = self.approved()
        self.crb("kill", job)
        self.crb("plan", self.write_manifest(), "--job", job)
        self.crb("run", job, code=3)


class ManifestRules(BrokerCase):
    def rejects(self, **changes):
        with self.assertRaises(ManifestError):
            load_manifest(self.write_manifest(**changes))

    def test_client_ref_must_be_opaque(self):
        for bad in ("jo@example.com", "555-010-1234", "+1 (555) 010 1234", "client-5550101234", "Jo Smith", ""):
            with self.subTest(bad):
                self.rejects(client_ref=bad)

    def test_bad_values(self):
        for changes in ({"cap_usd": 0}, {"cap_usd": True}, {"timeout_seconds": 0}, {"gpu_rate_usd_per_hour": -1},
                        {"smoke": "no"}, {"format": "../x"}, {"provider": "other"}, {"extra": 1}, {"shots": 0},
                        {"gpu": "comfyui-" + "a" * 32}, {"shots": 11}):
            with self.subTest(changes):
                self.rejects(**changes)

    def test_missing_file_and_missing_output(self):
        path = self.write_manifest()
        data = json.loads(path.read_text())
        data["shots"][0]["inputs"]["image"] = "gone.png"
        path.write_text(json.dumps(data))
        self.crb("plan", path, code=2)
        data["shots"][0]["inputs"]["image"] = "still.png"
        del data["shots"][0]["output"]["fps"]
        path.write_text(json.dumps(data))
        self.crb("plan", path, code=2)

    def test_workflow_gets_the_shot_values(self):
        manifest = load_manifest(self.write_manifest(shots=2))
        workflow = manifest.render_workflow(manifest.shots[1])
        self.assertEqual(workflow["2"]["inputs"]["seed"], 2)
        self.assertTrue(workflow["1"]["inputs"]["image"].endswith(".png"))
        self.assertIn("KSampler", manifest.required_nodes)


class Qa(BrokerCase):
    def test_wrong_fps_resolution_and_corrupt_file(self):
        good = self.tmp / "v.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=90x160:rate=16:duration=1",
                        "-pix_fmt", "yuv420p", str(good)], check=True)

        def problems(path, fps=16, width=90):
            return set(check_video(path, Shot("s", "w", {}, 1, 1.0, fps, width, 160))["problems"])
        self.assertEqual(problems(good), set())
        self.assertEqual(problems(good, fps=24), {"fps"})
        self.assertEqual(problems(good, width=92), {"resolution"})
        bad = self.tmp / "bad.mp4"
        bad.write_bytes(good.read_bytes()[:500])
        self.assertEqual(problems(bad), {"decode"})

    def test_package_refuses_a_file_changed_after_download(self):
        job = self.approved()
        self.crb("run", job)
        self.crb("package", job, "--final", code=6)  # not reviewed yet
        self.crb("qa", job)
        self.crb("review", job, "s01", "pass")
        Path(self.status(job)["shots"][0]["output"]).write_bytes(b"swapped")
        self.crb("package", job, "--final", code=6)


class EntryPoints(BrokerCase):
    def test_module_and_script(self):
        for command in ([sys.executable, "-m", "broker.cli"], [sys.executable, str(ROOT / "scripts" / "crb")]):
            done = subprocess.run(command + ["run", "x", "--live"], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertIn("live runs only use the default ledger", done.stderr)

    @unittest.skipUnless(importlib.util.find_spec("setuptools"), "building a wheel needs setuptools")
    def test_an_installed_copy_can_plan(self):
        """Builds the wheel from a copy and unpacks it; installs and downloads nothing."""
        source, installed = self.tmp / "source", self.tmp / "installed"
        for folder in ("broker", "formats"):
            shutil.copytree(ROOT / folder, source / folder)
        for file in ("pyproject.toml", "README.md"):
            shutil.copy(ROOT / file, source)
        subprocess.run([sys.executable, "-c", "from setuptools import build_meta; build_meta.build_wheel('dist')"],
                       cwd=source, check=True, capture_output=True)
        [wheel] = (source / "dist").glob("*.whl")
        shutil.unpack_archive(wheel, installed, "zip")
        done = subprocess.run([sys.executable, "-m", "broker.cli", "plan", str(self.write_manifest())], cwd=installed,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_redaction(self):
        for text in ("Authorization: Bearer abc123", "{'X-API-Key': 'abc123'}", "bearer abc123", "comfyui-abc123"):
            self.assertNotIn("abc123", redact(text))


if __name__ == "__main__":
    unittest.main()
