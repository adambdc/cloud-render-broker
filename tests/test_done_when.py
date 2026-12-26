"""One test (or a few) per numbered done-when check in SPEC.md."""
import json
import socket
import subprocess
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from helpers import EXAMPLE, BrokerCase

from broker.providers import comfy_cloud
from broker.providers.fake import SimulatedCrash


class DoneWhen(BrokerCase):
    def full_flow(self, manifest):
        job = self.plan(manifest)
        self.crb("approve", job, "--cap", 50)
        self.crb("run", job)
        self.crb("qa", job)
        for shot in self.status(job)["shots"]:
            self.crb("review", job, shot["id"], "pass")
        return job, Path(self.crb("package", job, "--final").strip())

    def test_01_fake_ten_shot_job_end_to_end(self):
        job, folder = self.full_flow(EXAMPLE)
        names = sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())
        self.assertEqual(names, sorted(["contact_sheet.png", "manifest.sha256", "receipt.json"]
                                       + [f"shots/s{i:02d}.mp4" for i in range(1, 11)]))
        self.assertTrue((folder / "contact_sheet.png").read_bytes().startswith(b"\x89PNG"))
        status = self.status(job)
        receipt = json.loads((folder / "receipt.json").read_text())
        self.assertEqual(status["state"], "packaged")
        self.assertEqual((folder / "manifest.sha256").read_text().strip(), status["manifest_sha256"])
        self.assertEqual(receipt["spent_usd"], status["spent_usd"])
        self.assertEqual(len(receipt["attempts"]), 10)
        self.assertTrue(receipt["simulated"])

    def test_02_submission_reaching_50_01_is_refused(self):
        job = self.approved(gpu_rate_usd_per_hour=50.01, timeout_seconds=3600, startup_seconds=0)
        self.crb("run", job, code=4)
        self.assertEqual(self.submits, 0)
        self.assertEqual(self.status(job)["shots"][0]["attempts"], [])

    def test_02b_cap_counts_what_is_already_committed(self):
        self.scenario({"s01": "unknown_cost"})  # keeps its full $25.005 reservation
        job = self.approved(shots=2, gpu_rate_usd_per_hour=25.005, timeout_seconds=3600, startup_seconds=0)
        self.crb("run", job, code=4)
        self.assertEqual(self.submits, 1)

    def test_02c_exactly_50_is_within_the_cap(self):
        job = self.approved(gpu_rate_usd_per_hour=50, timeout_seconds=3600, startup_seconds=0)
        self.crb("run", job, code=3)  # the $40 pause, not the cap
        self.crb("resume", job)
        self.crb("run", job)
        self.assertEqual(self.submits, 1)

    def test_03_changing_one_manifest_value_voids_approval(self):
        job = self.approved()
        path = self.write_manifest(timeout_seconds=91)
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 0)
        self.crb("plan", path, "--job", job)
        self.crb("run", job, code=3)
        self.crb("approve", job, "--cap", 50)
        self.crb("run", job)

    def test_03b_changing_a_referenced_file_voids_approval(self):
        job = self.approved()
        (self.tmp / "project" / "still.png").write_bytes(b"another still")
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 0)

    def test_04_crash_after_submission_never_resubmits(self):
        self.scenario({"s01": "crash_after_submit"})
        job = self.approved()
        with self.assertRaises(SimulatedCrash):
            self.crb("run", job)
        attempt = self.status(job)["shots"][0]["attempts"][0]
        self.assertEqual(attempt["state"], "reserved")  # written before the submission
        for _ in range(2):  # the job id was never stored, so it cannot tell what became of the job
            self.crb("run", job, code=7)
            status = self.status(job)
            self.assertEqual((status["state"], status["reason"]), ("halted", "unknown_remote_state"))
            self.assertEqual([a["state"] for a in status["shots"][0]["attempts"]], ["unknown"])
            self.assertEqual(self.submits, 1)

    def test_04b_crash_after_the_ref_was_stored(self):
        job = self.approved()
        with mock.patch("broker.runner.Runner._watch", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.crb("run", job)
        self.crb("run", job)
        self.assertEqual(self.submits, 1)

    def test_05_timeout_triggers_cancel(self):
        self.scenario({"s01": "hang"})
        job = self.approved()
        self.crb("run", job, code=5)
        self.assertEqual(self.remote.state["cancels"], 1)
        self.assertEqual(self.remote.list_running(), [])
        status = self.status(job)
        self.assertEqual((status["state"], status["reason"]), ("halted", "timed_out"))
        self.assertEqual(status["shots"][0]["attempts"][0]["state"], "killed")

    def test_05b_kill_all_leaves_nothing_running(self):
        self.scenario({"s01": "hang"})
        jobs = []
        for _ in range(2):
            job = self.approved()
            with mock.patch("broker.runner.Runner._watch", side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    self.crb("run", job)
            jobs.append(job)
        self.assertEqual(len(self.remote.list_running()), 2)
        self.crb("kill", "--all")
        self.assertEqual(self.remote.list_running(), [])
        for job in jobs:
            self.assertEqual(self.status(job)["state"], "killed")
            self.crb("run", job, code=3)  # a killed job needs a fresh approval

    def test_06_missing_node_and_missing_lora_fail(self):
        self.crb("plan", self.write_manifest(nodes=["NoSuchNode"]), code=2)
        self.crb("plan", self.write_manifest(loras=["no_such.safetensors"]), code=2)
        self.crb("plan", self.write_manifest(models=["no_such_model.safetensors"]), code=2)
        self.assertIn("missing node: NoSuchNode", self.log)
        self.assertIn("missing LoRA: no_such.safetensors", self.log)

    def test_06b_black_frozen_and_wrong_duration_fail_qa(self):
        self.scenario({"s01": "black", "s02": "frozen", "s03": "wrong_duration"})
        job = self.approved(shots=4)
        self.crb("run", job)
        out = self.crb("qa", job, code=6)
        self.assertRegex(out, r"s01: FAIL .*black: ")
        self.assertRegex(out, r"s02: FAIL frozen: ")
        self.assertRegex(out, r"s03: FAIL duration: ")
        self.assertIn("s04: pass", out)
        for shot in ("s01", "s02", "s03", "s04"):
            self.crb("review", job, shot, "pass")
        self.assertEqual([s["status"] for s in self.status(job)["shots"]],
                         ["rejected", "rejected", "rejected", "accepted"])  # a human pass cannot override
        self.crb("package", job, "--final", code=6)

    def test_07_run_without_live_makes_no_network_call(self):
        def refuse(*args, **kwargs):
            raise AssertionError("network call")
        with mock.patch.object(socket, "socket", refuse), mock.patch.object(socket, "create_connection", refuse), \
                mock.patch.object(socket, "getaddrinfo", refuse):
            self.full_flow(self.write_manifest(shots=2))

    def test_08_no_secret_in_logs(self):
        key = "comfyui-" + "0123456789abcdef" * 4
        replies = [
            comfy_cloud.Response(401, f'{{"error": "bad key {key}"}}'.encode()),
            comfy_cloud.Response(500, f"Authorization: Bearer {key}".encode()),
            OSError(f"X-API-Key: {key}"),
        ]

        class Leaky(comfy_cloud.ComfyCloudProvider):
            def check(self, manifest):
                return []

        def transport(method, url, headers, body):
            if url.endswith("/api/v2/assets"):
                return comfy_cloud.Response(201, b'{"id": "a1"}')
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        provider = Leaky(key, Decimal("3.49"), transport)
        self.crb("run", self.approved(), code=5, provider=provider)
        self.crb("run", self.approved(), code=7, provider=provider)
        self.crb("run", self.approved(), code=7, provider=provider)
        self.assertIn("[REDACTED]", self.log)
        self.assertNotIn(key, self.log)
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(key.encode(), path.read_bytes(), path)


class LiveIsLocked(BrokerCase):
    def test_live_refuses_non_smoke_jobs_without_keychain_or_socket(self):
        def refuse(*args, **kwargs):
            raise AssertionError("must not be reached")
        job = self.approved(provider="comfy_cloud")
        with mock.patch.object(socket, "socket", refuse), mock.patch.object(subprocess, "run", refuse), \
                mock.patch.object(comfy_cloud, "load_api_key", refuse):
            self.crb("run", job, "--live", code=5, transport=refuse)
        self.assertIn("live runs are only allowed for smoke jobs capped at $5", self.log)


if __name__ == "__main__":
    unittest.main()
