"""The real HTTP transport and the live adapter over it, against servers on 127.0.0.1. Nothing leaves this Mac."""
import json
import socket
import threading
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from helpers import BrokerCase
from test_live import BASE, KEY

from broker.models import ProviderDropped, ProviderNetworkError
from broker.providers import comfy_cloud
from broker.providers.comfy_cloud import ComfyCloudProvider, urllib_transport


class Server:
    """Answers from `routes`: {"METHOD /path": (status, headers, body)} and records what it was sent."""

    def __init__(self, case, routes):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append((self.command, self.path, dict(self.headers), body))
                status, headers, reply = routes[f"{self.command} {self.path}"]
                self.send_response(status)
                for name, value in {"Content-Length": str(len(reply)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(reply)
            do_GET = do_POST = answer

            def log_message(self, *args):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        thread = threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        case.addCleanup(thread.join)
        case.addCleanup(self.httpd.server_close)
        case.addCleanup(self.httpd.shutdown)


class LoopbackCase(BrokerCase):
    def setUp(self):
        super().setUp()
        real = socket.getaddrinfo

        def loopback_only(host, *args, **kwargs):
            self.assertIn(host, ("127.0.0.1", b"127.0.0.1"), "a test tried to leave this Mac")
            return real(host, *args, **kwargs)
        for patcher in (mock.patch.object(socket, "getaddrinfo", loopback_only),
                        mock.patch.dict("os.environ", {"no_proxy": "*"})):
            patcher.start()
            self.addCleanup(patcher.stop)


class RealTransport(LoopbackCase):
    def test_redirect_is_returned_and_the_key_goes_nowhere_else(self):
        other = Server(self, {"GET /x": (200, {}, b"stolen")})
        server = Server(self, {"GET /a": (302, {"Location": other.url + "/x"}, b"")})
        reply = urllib_transport("GET", server.url + "/a", {"Authorization": f"Bearer {KEY}"}, None)
        self.assertEqual((reply.status, reply.headers["Location"]), (302, other.url + "/x"))
        self.assertEqual(server.requests[0][2]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(other.requests, [])

    def test_error_replies_come_back_as_responses(self):
        server = Server(self, {"POST /a": (422, {}, b'{"error": "no"}')})
        reply = urllib_transport("POST", server.url + "/a", {"Content-Type": "application/json"}, b"{}")
        self.assertEqual((reply.status, reply.json()), (422, {"error": "no"}))
        self.assertEqual(server.requests[0][3], b"{}")

    def test_a_silent_server_times_out(self):
        listener = socket.create_server(("127.0.0.1", 0))  # accepts, never answers
        self.addCleanup(listener.close)
        with self.assertRaises(OSError):
            urllib_transport("GET", f"http://127.0.0.1:{listener.getsockname()[1]}/", {}, None, timeout=0.2)


class AdapterOverHttp(LoopbackCase):
    """The adapter insists on https, so its requests are mapped to loopback servers just before they are sent."""

    def adapter(self, cloud, storage=None):
        hosts = {urlsplit(BASE).netloc: cloud, "storage.example": storage}

        def transport(method, url, headers, body):
            parts = urlsplit(url)
            self.assertEqual(parts.scheme, "https")
            local = hosts[parts.netloc].url + url.split(parts.netloc, 1)[1]
            return urllib_transport(method, local, headers, body)
        return ComfyCloudProvider(KEY, Decimal("3.6"), transport)

    def cloud(self, job):
        return Server(self, {
            "GET /api/v2/jobs/r1": (200, {}, json.dumps({"id": "r1", "status": "succeeded", **job}).encode()),
            "GET /api/v2/assets/a1/content": (302, {"Location": "https://storage.example/a.mp4?sig=abc"}, b"")})

    def test_download_follows_the_redirect_without_the_key(self):
        cloud = self.cloud({"outputs": [{"id": "a1", "type": "video", "name": "../../evil.mp4"}]})
        storage = Server(self, {"GET /a.mp4?sig=abc": (200, {}, b"video")})
        self.adapter(cloud, storage).fetch("r1", self.tmp / "out.mp4")
        self.assertEqual((self.tmp / "out.mp4").read_bytes(), b"video")
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["out.mp4"])  # the provider's file name is not used
        self.assertIn(KEY, str(cloud.requests))
        self.assertNotIn(KEY, str(storage.requests))

    def test_a_download_that_stops_early_is_not_accepted(self):
        cloud = self.cloud({"outputs": [{"id": "a1", "type": "video"}]})
        storage = Server(self, {"GET /a.mp4?sig=abc": (200, {"Content-Length": "1000"}, b"half a video")})
        with self.assertRaises(ProviderNetworkError):
            self.adapter(cloud, storage).fetch("r1", self.tmp / "out.mp4")
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_status_reply_that_stops_early_may_be_asked_again(self):
        path = "GET /api/v2/jobs/r1"
        for reply in ((200, {"Content-Length": "1000"}, b'{"status": "runn'), (503, {}, b"busy")):
            with self.subTest(reply), self.assertRaises(ProviderDropped):
                self.adapter(Server(self, {path: reply})).poll("r1")
        with self.assertRaises(ProviderDropped):
            self.adapter(Server(self, {path: (302, {"Location": "/api/v2/jobs/r1"}, b"")})).poll("r1")
        with self.assertRaises(ProviderNetworkError) as caught:
            self.adapter(Server(self, {path: (404, {}, b"{}")})).poll("r1")
        self.assertNotIsInstance(caught.exception, ProviderDropped)

    def test_error_text_does_not_carry_the_key_or_the_signed_url(self):
        cloud = self.cloud({"outputs": [{"id": "a1", "type": "video"}]})
        storage = Server(self, {"GET /a.mp4?sig=abc": (403, {}, b"sig=abc expired")})
        with self.assertRaises(ProviderNetworkError) as caught:
            self.adapter(cloud, storage).fetch("r1", self.tmp / "out.mp4")
        self.assertNotIn("sig=abc", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_connection_refused_on_submit_is_unknown_and_sent_once(self):
        calls = []

        def transport(method, url, headers, body):
            calls.append(url)
            return urllib_transport(method, "http://127.0.0.1:1/", headers, body, timeout=5)
        attempt = mock.Mock(id="a1", workflow={}, files={}, provider_ref=None)
        with self.assertRaises(ProviderNetworkError):
            ComfyCloudProvider(KEY, Decimal("3.6"), transport).submit(attempt)
        self.assertEqual(len(calls), 1)

    def test_keychain_command_never_carries_the_key(self):
        done = mock.Mock(returncode=0, stdout=f"{KEY}\n")
        with mock.patch.object(comfy_cloud.subprocess, "run", return_value=done) as run:
            self.assertEqual(comfy_cloud.read_keychain_key(), KEY)
        self.assertNotIn(KEY, str(run.call_args))


if __name__ == "__main__":
    unittest.main()
