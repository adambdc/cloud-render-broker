"""Live runs: still upload, auth per API version, key loading, live limits. All offline, against a mock transport."""
import email.parser
import email.policy
import json
import os
import socket
import sqlite3
import subprocess
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from helpers import ROOT, BrokerCase

from broker import guard
from broker.ledger import Ledger
from broker.manifest import file_sha256, load_manifest
from broker.models import ProviderFailure, ProviderNetworkError, ProviderRejected, redact
from broker.providers import comfy_cloud
from broker.providers.comfy_cloud import ComfyCloudProvider, Response

KEY = "live-test-key-0123456789"  # no known prefix: only register_secret can redact it
BASE = "https://cloud.comfy.org"
STORAGE = "https://storage.example/signed.mp4?sig=abc"
SMOKE = ROOT / "examples" / "smoke-wan22-i2v" / "manifest.json"
LISTING = "/api/jobs?status=pending,in_progress"


def parts(request):
    """The multipart body as [(name, filename, content type, bytes)], in wire order."""
    _, _, headers, body = request
    raw = b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(raw)
    return [(p.get_param("name", header="content-disposition"), p.get_filename(), p.get_content_type(),
             p.get_payload(decode=True)) for p in message.iter_parts()]


class FakeCloud:
    """A tiny Comfy Cloud. `polls` is the list of statuses a job goes through; the last one repeats."""

    def __init__(self, polls=("running", "succeeded"), upload=(201, None), execution_ms=60_000):
        self.polls, self.upload, self.execution_ms = polls, upload, execution_ms
        self.requests, self.jobs = [], {}

    def sent(self, method, path):
        return [r for r in self.requests if r[0] == method and r[1] == BASE + path]

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        status, data, extra = self.answer(method, url.removeprefix(BASE), body)
        return Response(status, data if isinstance(data, bytes) else json.dumps(data).encode(), extra)

    def answer(self, method, path, body):
        if path == "/api/object_info":
            manifest = load_manifest(SMOKE)
            files = manifest.required_models + manifest.required_loras
            return 200, {name: {"input": {"required": {"file": [files]}}}
                         for name in manifest.required_nodes + ["LoadImage", "KSampler"]}, {}
        if path == "/api/v2/assets":
            status, data = self.upload
            if isinstance(data, Exception):
                raise data
            return status, data or {"id": f"asset-{len(self.sent('POST', path))}", "hash": None,
                                    "file_path": "x.png"}, {}
        if path == "/api/v2/jobs":
            ref = f"r{len(self.jobs) + 1}"
            self.jobs[ref] = list(self.polls)
            return 201, {"id": ref, "status": "queued"}, {}
        if path.startswith("/api/v2/jobs/"):
            ref, _, action = path.removeprefix("/api/v2/jobs/").partition("/")
            if action == "cancel":
                self.jobs[ref] = ["canceled"]
            polls = self.jobs[ref]
            word = polls.pop(0) if len(polls) > 1 else polls[0]
            return 200, {"id": ref, "status": word, "metrics": {"execution_ms": self.execution_ms},
                         "outputs": [{"id": "out-1", "type": "video", "url": "/api/v2/assets/out-1/content"}]}, {}
        if path == "/api/v2/assets/out-1/content":
            return 302, b"", {"Location": STORAGE}
        if path == STORAGE:
            return 200, b"video", {}
        if path == LISTING:
            return 200, {"jobs": [{"id": r, "status": "in_progress"} for r, polls in self.jobs.items()
                                  if polls[0] in ("queued", "running")]}, {}
        raise AssertionError(f"unexpected request {method} {path}")


class MockCloudCase(BrokerCase):
    def setUp(self):
        super().setUp()

        def refuse(*args, **kwargs):
            raise AssertionError("real network call or Keychain read")
        for patcher in (mock.patch.object(socket, "socket", refuse), mock.patch.object(socket, "getaddrinfo", refuse),
                        mock.patch.object(socket, "create_connection", refuse),
                        mock.patch.object(comfy_cloud, "read_keychain_key", refuse),
                        mock.patch.object(comfy_cloud, "ENV_FILE", self.tmp / ".env"),
                        mock.patch.dict(os.environ, {comfy_cloud.KEY_VARIABLE: KEY})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cloud = FakeCloud()

    def smoke(self, **changes):
        """An approved live-capable job. One reservation costs $1, one 60 s render $0.60."""
        settings = {"provider": "comfy_cloud", "smoke": True, "cap_usd": 5, "gpu_rate_usd_per_hour": 36, **changes}
        return self.approved(**settings)

    def live(self, *argv, code=0):
        return self.crb(*argv, "--live", code=code, transport=self.cloud)

    def adapter(self, cloud=None):
        return ComfyCloudProvider(KEY, Decimal("3.6"), cloud or self.cloud)

    def attempt(self, name="abc.png", workflow=None):
        still = self.tmp / "still.png"
        still.write_bytes(b"\x89PNG\r\n--still bytes\r\n")
        return mock.Mock(id="job-1-s01-a1", provider_ref=None, files={name: (still, file_sha256(still))},
                         workflow=workflow or {"1": {"class_type": "LoadImage", "inputs": {"image": name}}})


class Upload(MockCloudCase):
    def test_multipart_order_and_auth(self):
        self.adapter().submit(self.attempt())
        [request] = self.cloud.sent("POST", "/api/v2/assets")
        found = parts(request)
        self.assertEqual([p[0] for p in found], ["content_type", "file_path", "file"])
        self.assertEqual((found[0][3], found[1][3]), (b"image/png", b"abc.png"))
        self.assertEqual(found[2][1:], ("abc.png", "image/png", b"\x89PNG\r\n--still bytes\r\n"))
        self.assertEqual(request[2]["Authorization"], f"Bearer {KEY}")
        self.assertNotIn("X-API-Key", request[2])

    def test_workflow_gets_the_asset_reference(self):
        info = {"id": "9f8a", "hash": "blake3:00", "file_path": "abc.png"}
        cloud = FakeCloud(upload=(200, {**info, "size_bytes": 3}))
        attempt = self.attempt()
        self.adapter(cloud).submit(attempt)
        sent = json.loads(cloud.sent("POST", "/api/v2/jobs")[0][3])["workflow"]
        self.assertEqual(sent["1"]["inputs"]["image"], {"__type": "core/ASSET", "info": info})
        self.assertEqual(attempt.workflow["1"]["inputs"]["image"], "abc.png")  # the original is not changed

    def test_missing_hash_is_left_out(self):
        self.adapter().submit(self.attempt())
        sent = json.loads(self.cloud.sent("POST", "/api/v2/jobs")[0][3])["workflow"]
        self.assertEqual(sent["1"]["inputs"]["image"]["info"], {"id": "asset-1", "file_path": "x.png"})

    def test_same_file_is_uploaded_once_per_run(self):
        adapter = self.adapter()
        adapter.submit(self.attempt())
        adapter.submit(self.attempt())
        self.assertEqual(len(self.cloud.sent("POST", "/api/v2/assets")), 1)
        self.assertEqual(len(self.cloud.sent("POST", "/api/v2/jobs")), 2)

    def test_upload_failure_prevents_submission(self):
        for upload in ((422, {"error": {"code": "invalid_body"}}), (500, {}), (201, {"no": "id"}),
                       (0, TimeoutError("timed out"))):
            with self.subTest(upload):
                cloud = FakeCloud(upload=upload)
                with self.assertRaises(ProviderRejected):
                    self.adapter(cloud).submit(self.attempt())
                self.assertEqual(cloud.sent("POST", "/api/v2/jobs"), [])

    def test_changed_still_or_embedded_name_prevents_submission(self):
        changed = self.attempt()
        (self.tmp / "still.png").write_bytes(b"swapped")
        embedded = self.attempt(workflow={"1": {"inputs": {"image": "abc.png [input]"}}})
        (self.tmp / "still.png").write_bytes(b"swapped")
        for attempt in (changed, embedded):
            with self.assertRaises(ProviderRejected):
                self.adapter().submit(attempt)
        self.assertEqual(self.cloud.requests, [])
        with self.assertRaises(ProviderRejected):
            self.adapter().submit(self.attempt(workflow={"1": {"inputs": {"image": "abc.png [input]"}}}))
        self.assertEqual(self.cloud.sent("POST", "/api/v2/jobs"), [])

    def test_upload_failure_releases_the_reservation(self):
        self.cloud.upload = (0, OSError("connection reset"))
        job = self.smoke()
        self.live("run", job, code=5)
        status = self.status(job)
        self.assertEqual((status["state"], status["spent_usd"], status["reservations_usd"]),
                         ("halted", "0.000000", "0.000000"))
        self.assertEqual([a["state"] for a in status["shots"][0]["attempts"]], ["failed"])
        self.assertEqual(self.cloud.jobs, {})
        self.cloud.upload = (201, None)
        self.live("run", job)  # nothing is stuck
        self.assertEqual(len(self.cloud.jobs), 1)


class Auth(MockCloudCase):
    def test_each_api_version_gets_its_own_header_and_never_both(self):
        adapter = self.adapter()
        for path in ("/api/jobs", "/api/queue", "/api/object_info", "/api/interrupt", "/api/billing/usage/timeseries"):
            self.assertEqual(adapter._auth(BASE + path), {"X-API-Key": KEY})
        for path in ("/api/v2/assets", "/api/v2/jobs", "/api/v2/jobs/r1/cancel"):
            self.assertEqual(adapter._auth(BASE + path), {"Authorization": f"Bearer {KEY}"})

    def test_every_request_of_a_live_run(self):
        self.live("run", self.smoke())
        self.adapter().list_running()
        for _, url, headers, _ in self.cloud.requests:
            keys = {"X-API-Key", "Authorization"} & headers.keys()
            expected = (set() if not url.startswith(BASE + "/") else
                        {"Authorization"} if "/api/v2/" in url else {"X-API-Key"})
            self.assertEqual(keys, expected, url)
        self.assertEqual({url for _, url, _, _ in self.cloud.requests if not url.startswith(BASE + "/")}, {STORAGE})

    def fetch(self, output, replies):
        requests = []

        def transport(method, url, headers, body):
            requests.append((url, headers))
            if url.endswith("/jobs/r1"):
                return Response(200, json.dumps({"id": "r1", "outputs": [output]}).encode())
            return replies.pop(0)
        self.adapter(transport).fetch("r1", self.tmp / "out.mp4")
        return requests

    def test_download_redirect_drops_the_key(self):
        for url in (BASE + "/api/v2/assets/a1/content", "/api/v2/assets/a1/content", "assets/a1/content", None):
            with self.subTest(url):
                requests = self.fetch({"id": "a1", "type": "video", "url": url},
                                      [Response(302, b"", {"location": STORAGE}), Response(200, b"video")])
                self.assertEqual(requests[1][0], BASE + "/api/v2/assets/a1/content")
                self.assertIn("Authorization", requests[1][1])
                self.assertEqual(requests[2][0], STORAGE)
                self.assertNotIn(KEY, str(requests[2]))
                self.assertEqual((self.tmp / "out.mp4").read_bytes(), b"video")

    def test_redirect_to_http_and_endless_redirects_are_refused(self):
        output = {"id": "a1", "type": "video"}
        with self.assertRaises(ProviderFailure):
            self.fetch(output, [Response(302, b"", {"Location": "http://cloud.comfy.org/x"})])
        with self.assertRaises(ProviderNetworkError):
            self.fetch(output, [Response(302, b"", {"Location": STORAGE})] * 10)

    def test_submission_is_never_redirected(self):
        requests = []

        def transport(method, url, headers, body):
            requests.append(url)
            return Response(307, b"", {"Location": BASE + "/api/v2/jobs-new"})
        with self.assertRaises(ProviderNetworkError):  # outcome unknown, so it is not sent again
            self.adapter(transport).submit(mock.Mock(id="a", workflow={}, files={}, provider_ref=None))
        self.assertEqual(len(requests), 1)

    def test_the_real_transport_does_not_follow_redirects(self):
        self.assertIsNone(comfy_cloud._NoRedirect().redirect_request(None, None, 302, "", {}, STORAGE))

    def test_v2_status_words(self):
        for word, state in (("canceling", "running"), ("canceled", "cancelled"), ("expired", "failed"),
                            ("succeeded", "succeeded")):
            self.assertEqual(comfy_cloud._STATES[word], state)


class KeyLoading(MockCloudCase):
    def test_order_env_then_file_then_keychain(self):
        (self.tmp / ".env").write_text(f"# {comfy_cloud.KEY_VARIABLE}=commented\nOTHER=x\n"
                                       f"export {comfy_cloud.KEY_VARIABLE}='from-file-key'  # note\n")
        self.assertEqual(comfy_cloud.load_api_key(), KEY)
        with mock.patch.dict(os.environ, {comfy_cloud.KEY_VARIABLE: ""}):
            self.assertEqual(comfy_cloud.load_api_key(), "from-file-key")
            self.assertEqual(redact("x from-file-key"), "x [REDACTED]")
            (self.tmp / ".env").unlink()
            with mock.patch.object(comfy_cloud, "read_keychain_key", lambda: "from-keychain"):
                self.assertEqual(comfy_cloud.load_api_key(), "from-keychain")

    def test_unusable_key_is_refused_without_showing_it(self):
        with mock.patch.dict(os.environ, {comfy_cloud.KEY_VARIABLE: "two\nlines-secret"}):
            with self.assertRaises(ProviderFailure) as caught:
                comfy_cloud.load_api_key()
        self.assertNotIn("secret", str(caught.exception))

    def test_key_from_env_file_never_reaches_logs_ledger_or_commands(self):
        (self.tmp / ".env").write_text(f"{comfy_cloud.KEY_VARIABLE}={KEY}\n")
        commands, real_run = [], subprocess.run

        def run(command, *args, **kwargs):
            commands.append(command)
            return real_run(command, *args, **kwargs)
        self.cloud.upload = (401, {"error": f"bad key {KEY}"})
        with mock.patch.dict(os.environ, {comfy_cloud.KEY_VARIABLE: ""}), mock.patch.object(subprocess, "run", run):
            job = self.smoke()
            self.live("run", job, code=5)
            self.cloud.upload = (201, None)
            self.live("run", job)
            self.crb("qa", job, code=6)
        self.assertIn("[REDACTED]", self.log)
        self.assertNotIn(KEY, self.log + str(commands))
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(KEY.encode(), path.read_bytes(), path)


class LiveLimits(MockCloudCase):
    def test_live_smoke_job_runs(self):
        job = self.smoke()
        self.live("run", job)
        status = self.status(job)
        self.assertEqual((status["state"], status["spent_usd"]), ("rendered", "0.600000"))
        self.assertTrue(status["shots"][0]["attempts"][0]["live"])
        self.assertEqual(Path(status["shots"][0]["output"]).read_bytes(), b"video")

    def test_non_smoke_job_is_refused_before_the_key_is_read(self):
        job = self.approved(provider="comfy_cloud")
        with mock.patch.object(comfy_cloud, "load_api_key", side_effect=AssertionError("key read")):
            self.live("run", job, code=5)
        self.assertIn("live runs are only allowed for smoke jobs capped at $5", self.log)
        self.crb("run", job, "--live", code=5, provider=self.adapter())  # the runner checks it too
        self.assertEqual(self.cloud.requests, [])
        self.assertEqual(self.status(job)["shots"][0]["attempts"], [])

    def test_unapproved_and_fake_manifests_are_refused(self):
        job = self.plan(provider="comfy_cloud", smoke=True, cap_usd=5)
        self.live("run", job, code=3)
        self.live("run", self.approved(smoke=True, cap_usd=5), code=2)
        self.assertEqual(self.cloud.requests, [])

    def test_total_across_live_jobs_is_5(self):
        self.cloud.execution_ms = None  # unreadable cost: every render keeps its full reservation
        rate = {"gpu_rate_usd_per_hour": 72}  # $2 each
        self.live("run", self.smoke(**rate))
        self.crb("run", self.approved())  # simulated spend does not count
        second = self.smoke(shots=2, **rate)
        self.live("run", second, code=4)  # $2 + $2, then $6 is refused
        self.assertEqual(len(self.cloud.jobs), 2)
        self.assertIn("total for all live jobs", self.log)
        self.assertEqual(self.ledger().live_committed(), Decimal(4))
        self.live("run", self.smoke())  # $1 more is exactly $5
        self.live("run", self.smoke(gpu_rate_usd_per_hour=0.01), code=4)
        self.assertEqual(len(self.cloud.jobs), 3)
        self.assertEqual(guard.LIVE_TOTAL_USD, Decimal(5))

    def test_without_live_nothing_reaches_the_network_or_the_key(self):
        with mock.patch.object(comfy_cloud, "load_api_key", side_effect=AssertionError("key read")):
            job = self.smoke()
            self.crb("run", job, transport=self.cloud)
        self.assertEqual(self.cloud.requests, [])
        self.assertEqual(self.submits, 1)
        self.assertFalse(self.status(job)["shots"][0]["attempts"][0]["live"])

    def test_a_job_is_live_or_simulated_never_both(self):
        simulated, live = self.smoke(), self.smoke()
        self.crb("run", simulated)
        self.live("run", simulated, code=2)
        self.live("run", live)
        self.crb("run", live, code=2)
        self.assertEqual((len(self.cloud.jobs), self.submits), (1, 1))

    def test_real_live_runs_only_use_the_default_ledger(self):
        with mock.patch.object(comfy_cloud, "load_api_key", side_effect=AssertionError("key read")):
            self.crb("run", self.smoke(), "--live", code=2)
        self.assertIn("unset CRB_HOME", self.log)

    def test_unknown_submission_halts_and_never_resubmits(self):
        job = self.smoke()

        def drop(method, url, headers, body):
            reply = self.cloud(method, url, headers, body)
            if url.endswith("/api/v2/jobs"):
                raise TimeoutError("connection lost")
            return reply
        self.crb("run", job, "--live", code=7, transport=drop)
        self.live("run", job, code=7)
        self.assertEqual(len(self.cloud.jobs), 1)
        self.assertEqual(self.status(job)["reservations_usd"], "1.000000")
        self.live("kill", "--all")
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
        self.assertEqual(self.ledger().live_committed(), Decimal(1))  # still held

    def test_an_older_ledger_gains_the_live_column(self):
        self.home.mkdir()
        self.ledger().close()
        db = sqlite3.connect(self.home / "ledger.sqlite3")
        db.execute("ALTER TABLE attempts DROP COLUMN live")
        db.commit()
        db.close()
        job = self.approved()
        self.crb("run", job)
        self.assertFalse(Ledger(self.home).attempts(job)[0].live)


class LiveKill(MockCloudCase):
    def setUp(self):
        super().setUp()
        self.cloud.polls = ("running",)

    def run_and_kill(self, *kill, code):
        """Kill from a "second terminal" while the live run is waiting."""
        job = self.smoke()

        def once():
            self.clock.on_sleep = None
            self.crb("kill", *(kill or (job,)), code=code, transport=self.cloud)
        self.clock.on_sleep = once
        self.live("run", job, code=5)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
        status = self.status(job)
        self.assertEqual((status["state"], status["shots"][0]["attempts"][0]["state"]), ("killed", "killed"))
        self.assertEqual(status["spent_usd"], "0.600000")  # paid until the cancel, at the job's own rate
        self.live("run", job, code=3)  # needs a fresh approval

    def test_intentional_cancel_check(self):
        self.run_and_kill("--all", "--live", code=0)

    def test_kill_without_live_still_stops_a_running_run(self):
        self.run_and_kill(code=7)  # it cannot confirm by itself, but the run sees the kill and cancels
        self.assertIn("--live", self.log)

    def test_kill_job_live_after_the_runner_died(self):
        job = self.smoke()
        with mock.patch("broker.runner.Runner._watch", side_effect=KeyboardInterrupt):
            self.live("run", job, code=7)
        self.live("kill", job)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")


class SmokeExample(MockCloudCase):
    def test_workflow_is_complete_and_matches_the_manifest(self):
        manifest = load_manifest(SMOKE)
        [shot] = manifest.shots
        workflow = manifest.render_workflow(shot)
        self.assertNotIn("{{", json.dumps(workflow))
        for node in workflow.values():
            for value in node["inputs"].values():
                if isinstance(value, list):
                    self.assertIn(value[0], workflow)
        video = next(n["inputs"] for n in workflow.values() if n["class_type"] == "WanImageToVideo")
        self.assertEqual((video["width"], video["height"], video["length"]), (720, 1280, 49))
        self.assertEqual(video["length"] % 4, 1)  # Wan makes 4n+1 frames
        self.assertEqual(video["length"] / shot.fps, shot.duration_s)
        self.assertEqual(sorted(manifest.raw["nodes"]), manifest.required_nodes)
        self.assertEqual((manifest.smoke, manifest.timeout_seconds), (True, 600))
        self.assertLess(manifest.reservation_usd * 3, 5)

    def test_simulated_and_live_flow(self):
        job = self.plan(SMOKE)
        self.crb("approve", job, "--cap", 5)
        self.crb("run", job)
        self.crb("qa", job)
        job = self.plan(SMOKE)
        self.crb("approve", job, "--cap", 5)
        self.live("run", job)
        sent = json.loads(self.cloud.sent("POST", "/api/v2/jobs")[0][3])["workflow"]
        self.assertEqual(sent["97"]["inputs"]["image"]["__type"], "core/ASSET")


if __name__ == "__main__":
    unittest.main()
