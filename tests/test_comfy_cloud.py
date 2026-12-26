"""Comfy Cloud adapter contract, against a mock transport. Real sockets are blocked for every test."""
import json
import socket
import unittest
from decimal import Decimal
from unittest import mock

from helpers import BrokerCase

from broker.manifest import load_manifest
from broker.models import ProviderFailure, ProviderNetworkError, ProviderRejected
from broker.providers.comfy_cloud import ComfyCloudProvider, Response

KEY = "comfyui-" + "f" * 40
BASE = "https://cloud.comfy.org"


class MockTransport:
    def __init__(self, routes):
        self.routes, self.requests = routes, []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        reply = self.routes[f"{method} {url.removeprefix(BASE)}"]
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, data = reply
        return Response(status, data if isinstance(data, bytes) else json.dumps(data).encode())


class ComfyCloudContract(BrokerCase):
    def setUp(self):
        super().setUp()
        self.sockets = []

        def record(*args, **kwargs):
            self.sockets.append(args)
            raise AssertionError("real network call")
        for name in ("socket", "create_connection", "getaddrinfo"):
            patcher = mock.patch.object(socket, name, record)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.assertEqual(self.sockets, [], "the adapter touched the real network")

    def adapter(self, routes):
        self.http = MockTransport(routes)
        return ComfyCloudProvider(KEY, Decimal("3.6"), self.http)

    def attempt(self, ref=None):
        return mock.Mock(id="job-1-s01-a1", workflow={"1": {}}, provider_ref=ref, files={})

    def test_check_finds_missing_nodes_models_and_loras(self):
        info = {"LoadImage": {"input": {"required": {}}},
                "KSampler": {"input": {"required": {}}},
                "LoraLoader": {"input": {"required": {"lora_name": [["here.safetensors"], {}]}}},
                "UNETLoader": {"input": {"required": {"unet_name": ["COMBO", {"options": ["m.safetensors"]}]}}}}
        adapter = self.adapter({"GET /api/object_info": (200, info)})
        self.assertEqual(adapter.check(load_manifest(self.write_manifest(
            loras=["here.safetensors"], models=["m.safetensors"]))), [])
        self.assertEqual(adapter.check(load_manifest(self.write_manifest(
            nodes=["Gone"], loras=["gone.safetensors"], models=["gone_m.safetensors"]))),
            ["missing node: Gone", "missing model: gone_m.safetensors", "missing LoRA: gone.safetensors"])

    def test_submit_sends_auth_and_idempotency_key(self):
        adapter = self.adapter({"POST /api/v2/jobs": (201, {"id": "r1", "status": "queued"})})
        self.assertEqual(adapter.submit(self.attempt()), "r1")
        method, url, headers, body = self.http.requests[0]
        self.assertEqual((method, url), ("POST", BASE + "/api/v2/jobs"))
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(headers["Idempotency-Key"], "job-1-s01-a1")
        self.assertEqual(json.loads(body), {"workflow": {"1": {}}})

    def test_submit_reused_key_never_resubmits(self):
        reply = (422, {"error": "Idempotency-Key was already used"})
        self.assertEqual(self.adapter({"POST /api/v2/jobs": reply}).submit(self.attempt(ref="r1")), "r1")
        with self.assertRaises(ProviderNetworkError):
            self.adapter({"POST /api/v2/jobs": reply}).submit(self.attempt())
        self.assertEqual(len(self.http.requests), 1)

    def test_submit_errors_are_rejected_or_unknown(self):
        for reply, error in (((400, {}), ProviderRejected), ((422, {"error": "bad workflow"}), ProviderRejected),
                             ((500, {}), ProviderNetworkError), ((200, b"<html>"), ProviderNetworkError),
                             (TimeoutError("timed out"), ProviderNetworkError)):
            with self.subTest(reply), self.assertRaises(error):
                self.adapter({"POST /api/v2/jobs": reply}).submit(self.attempt())

    def test_poll_maps_states(self):
        for word, state in (("queued", "queued"), ("in_progress", "running"), ("completed", "succeeded"),
                            ("failed", "failed"), ("cancelled", "cancelled"), ("surprise", "unknown")):
            adapter = self.adapter({"GET /api/v2/jobs/r1": (200, {"id": "r1", "status": word})})
            self.assertEqual(adapter.poll("r1").state, state)
        with self.assertRaises(ProviderNetworkError):
            self.adapter({"GET /api/v2/jobs/r1": (404, {})}).poll("r1")

    def test_cancel(self):
        adapter = self.adapter({"POST /api/v2/jobs/r1/cancel": [(200, {}), (404, {}), (503, {})]})
        adapter.cancel("r1")
        with self.assertRaises(ProviderFailure):
            adapter.cancel("r1")
        with self.assertRaises(ProviderNetworkError):
            adapter.cancel("r1")

    def test_fetch_downloads_with_auth(self):
        job = {"id": "r1", "status": "succeeded", "outputs": [{"url": BASE + "/files/a.png"},
                                                              {"url": BASE + "/files/a.mp4"}]}
        adapter = self.adapter({"GET /api/v2/jobs/r1": (200, job), "GET /files/a.mp4": (200, b"video")})
        adapter.fetch("r1", self.tmp / "a.mp4")
        self.assertEqual((self.tmp / "a.mp4").read_bytes(), b"video")
        self.assertEqual(self.http.requests[-1][2]["Authorization"], f"Bearer {KEY}")

    def test_fetch_never_sends_the_key_to_another_host(self):
        job = {"id": "r1", "outputs": [{"url": "https://storage.example/a.mp4"}]}
        adapter = self.adapter({"GET /api/v2/jobs/r1": (200, job), "GET https://storage.example/a.mp4": (200, b"v")})
        adapter.fetch("r1", self.tmp / "a.mp4")
        self.assertNotIn("Authorization", self.http.requests[-1][2])

    def test_cost(self):
        def cost(data):
            return self.adapter({"GET /api/v2/jobs/r1": (200, data)}).cost("r1")
        self.assertEqual(cost({"metrics": {"execution_ms": 60000}}), Decimal("0.06"))
        self.assertIsNone(cost({"metrics": {}}))
        self.assertIsNone(cost({}))

    def test_list_running(self):
        path = "GET /api/jobs?status=pending,in_progress"
        jobs = self.adapter({path: (200, {"jobs": [{"id": "r1", "status": "in_progress"}]})}).list_running()
        self.assertEqual([(j.ref, j.state) for j in jobs], [("r1", "running")])
        self.assertEqual(self.adapter({path: (200, {"jobs": []})}).list_running(), [])
        with self.assertRaises(ProviderNetworkError):  # never mistake an error for "nothing running"
            self.adapter({path: (500, {})}).list_running()

    def test_full_run_through_the_broker(self):
        class Adapter(ComfyCloudProvider):
            def check(self, manifest):
                return []
        done = {"id": "r1", "status": "completed", "metrics": {"execution_ms": 50000},
                "outputs": [{"url": BASE + "/files/a.mp4"}]}
        http = MockTransport({
            "POST /api/v2/assets": (201, {"id": "a1"}),
            "POST /api/v2/jobs": (201, {"id": "r1"}),
            "GET /api/v2/jobs/r1": [(200, {"id": "r1", "status": "running"}), (200, done), (200, done), (200, done)],
            "GET /files/a.mp4": (200, b"video")})
        job = self.approved()
        self.crb("run", job, provider=Adapter(KEY, Decimal("3.6"), http))
        self.assertEqual(self.status(job)["spent_usd"], "0.050000")


if __name__ == "__main__":
    unittest.main()
