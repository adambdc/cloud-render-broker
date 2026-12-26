"""A status check that gets no answer must not leave a paid job running without its time limit."""
import http.client
import json
import unittest
from pathlib import Path

from test_kill import LiveCase
from test_live import LISTING

from broker.providers.comfy_cloud import Response

JOB = "/api/v2/jobs/r1"


class DroppedChecks(LiveCase):
    """One shot may take 100 s and reserves $1. Its real cost is $0.60."""

    def run_with(self, broken, code=0):
        """A live run. `broken(method, path)` returns the exception or reply that replaces the real answer, or None."""
        job = self.smoke()

        def transport(method, url, headers, body):
            instead = broken(method, url.removeprefix("https://cloud.comfy.org"))
            if isinstance(instead, Exception):
                self.cloud.requests.append((method, url, headers, body))
                raise instead
            return instead or self.cloud(method, url, headers, body)
        self.started = self.clock.time
        self.crb("run", job, "--live", code=code, transport=transport)
        self.assertEqual(len(self.cloud.sent("POST", "/api/v2/jobs")), 1)
        return job

    def take(self, seconds):
        self.clock.time += seconds
        self.clock.passed += seconds

    def first(self, path, answer, method="GET"):
        """Only the first such request goes wrong."""
        left = [answer]
        return lambda m, p: left.pop() if (m, p) == (method, path) and left else None

    def test_one_dropped_check_does_not_end_the_run(self):
        self.cloud.execution_ms = 10_000  # $0.10 each: all live jobs together may cost $5
        for answer in (ConnectionResetError("reset"), TimeoutError("timed out"), http.client.IncompleteRead(b""),
                       Response(500, b"{}"), Response(502, b"<html>bad gateway</html>"), Response(429, b"{}"),
                       Response(408, b""), Response(200, b"<html>sign in to the wifi</html>"),
                       Response(302, b"", {"Location": "http://wifi.example/sign-in"})):
            with self.subTest(answer=answer):
                self.cloud.jobs.clear()
                self.cloud.requests.clear()
                job = self.run_with(self.first(JOB, answer))
                status = self.status(job)
                self.assertEqual((status["state"], status["spent_usd"]), ("rendered", "0.100000"))
                self.assertEqual(Path(status["shots"][0]["output"]).read_bytes(), b"video")
                self.assertEqual(self.cloud.sent("POST", JOB + "/cancel"), [])

    def test_the_time_limit_holds_while_no_check_gets_through(self):
        self.cloud.polls = ("running",)
        job = self.run_with(lambda method, path: ConnectionResetError("reset") if (method, path) == ("GET", JOB)
                            and not self.cloud.sent("POST", JOB + "/cancel") else None, code=5)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]}, "a paid job was left running")
        self.assertEqual(self.clock.time - self.started, 100)
        status = self.status(job)
        self.assertEqual((status["reason"], status["spent_usd"]), ("timed_out", "0.600000"))

    def test_without_any_network_it_ends_with_7_soon_after_the_time_limit(self):
        self.cloud.polls = ("running",)
        job = self.run_with(lambda method, path: ConnectionResetError("reset") if path.startswith(JOB) else None, code=7)
        self.assertEqual(len(self.cloud.sent("POST", JOB + "/cancel")), 3)
        self.assertLessEqual(self.clock.time - self.started, 130)
        status = self.status(job)
        self.assertEqual((status["reason"], status["reservations_usd"]), ("unknown_remote_state", "1.000000"))
        self.cloud.jobs["r1"] = ["succeeded"]
        self.live("run", job)  # the network is back: the clip is collected, not rendered again
        self.assertEqual([a["state"] for a in self.attempts(job)], ["succeeded"])
        self.assertEqual(list(self.cloud.jobs), ["r1"])

    def test_a_check_that_hangs_past_the_limit_is_followed_by_the_cancel(self):
        self.cloud.polls = ("running",)

        def broken(method, path):
            if (method, path) == ("GET", JOB) and self.clock.time - self.started >= 95 \
                    and not self.cloud.sent("POST", JOB + "/cancel"):
                self.take(60)
                return TimeoutError("timed out")
            return None
        self.run_with(broken, code=5)
        self.assertEqual(self.clock.time - self.started, 155)

    def test_slow_drops_count_even_if_the_clock_is_set_back(self):
        self.cloud.polls = ("running",)
        passed = []

        def broken(method, path):
            if (method, path) == ("GET", JOB) and not self.cloud.sent("POST", JOB + "/cancel"):
                passed.append(60)
                self.take(60)  # the request took a minute to time out
                return TimeoutError("timed out")
            return None

        def set_back():
            if len(passed) == 1:
                self.clock.time -= 3600
                self.clock.on_sleep = None
        self.clock.on_sleep = set_back
        self.run_with(broken, code=5)
        self.assertEqual(len(passed), 2)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})

    def test_a_clock_that_is_set_ahead_for_a_moment_does_not_cancel_a_healthy_job(self):
        self.cloud.polls = ("running",) * 12 + ("succeeded",)
        steps = [80, -80]

        def set_clock():
            if steps:
                self.clock.time += steps.pop(0)
        self.clock.on_sleep = set_clock
        job = self.run_with(lambda method, path: None)
        self.assertEqual(self.attempts(job)[0]["state"], "succeeded")
        self.assertEqual(self.cloud.sent("POST", JOB + "/cancel"), [])

    def test_a_refused_check_still_ends_the_run_at_once(self):
        """Asking again would get the same answer: the job is not known there, or the key is not accepted."""
        self.cloud.polls = ("running",)
        for status in (401, 403, 404):
            with self.subTest(status):
                self.cloud.jobs.clear()
                self.cloud.requests.clear()
                job = self.run_with(lambda method, path: Response(status, b"{}") if (method, path) == ("GET", JOB)
                                    else None, code=7)
                self.assertEqual(self.clock.time, self.started)
                self.assertEqual(self.attempts(job)[0]["state"], "unknown")
                self.assertEqual(self.status(job)["reservations_usd"], "1.000000")

    def test_a_kill_is_seen_while_no_check_gets_through(self):
        self.cloud.polls = ("running",)
        killed = []

        def broken(method, path):
            if (method, path) == ("GET", JOB) and not self.cloud.sent("POST", JOB + "/cancel"):
                if not killed:
                    [job] = [s["job"] for s in json.loads(self.crb("status", "--json"))]
                    killed.append(self.crb("kill", job, code=7))  # without --live, so the run has to cancel
                return ConnectionResetError("reset")
            return None
        job = self.run_with(broken, code=5)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
        self.assertEqual(self.attempts(job)[0]["state"], "killed")
        self.assertLess(self.clock.time - self.started, 100)


class LateLook(LiveCase):
    """The first look at a job long after its time limit. It finished meanwhile, and a cancel would lose the clip."""

    def dropping(self, times):
        left = [times]

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith(JOB) and left[0] and self.clock.now() > self.limit:
                left[0] -= 1
                raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        return transport

    def assert_collected(self, job):
        self.assertEqual(self.cloud.sent("POST", JOB + "/cancel"), [], "a finished clip was cancelled")
        self.assertEqual([a["state"] for a in self.attempts(job)], ["succeeded"])
        self.assertEqual(list(self.cloud.jobs), ["r1"], "the same clip was paid for twice")

    def test_after_a_crash(self):
        job = self.left_running()
        self.cloud.jobs["r1"] = ["succeeded"]
        self.limit = self.clock.time + 100
        self.clock.time += 3600
        self.crb("run", job, "--live", transport=self.dropping(2))
        self.assert_collected(job)

    def test_after_the_mac_slept(self):
        """A check was already lost when the lid closed. Those do not count: the job was still running then."""
        self.cloud.polls = ("running",)
        self.limit = self.clock.time + 100
        job, lost = self.smoke(), []

        def fall_asleep():
            if len(lost) == 3:
                self.clock.on_sleep = None
                self.clock.time += 3600
                self.cloud.jobs["r1"] = ["succeeded"]
        self.clock.on_sleep = fall_asleep
        after = self.dropping(2)

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith(JOB) and len(lost) < 3:
                lost.append(url)
                raise ConnectionResetError("connection reset")
            return after(method, url, headers, body)
        self.crb("run", job, "--live", transport=transport)
        self.assert_collected(job)

    def test_after_the_mac_slept_during_a_check(self):
        self.cloud.polls = ("running",)
        job, looks = self.smoke(), []

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith(JOB):
                looks.append(url)
                if len(looks) == 3:
                    self.clock.time += 3600
                    self.cloud.jobs["r1"] = ["succeeded"]
                    raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        self.crb("run", job, "--live", transport=transport)
        self.assert_collected(job)

    def test_a_job_that_cannot_be_seen_is_cancelled_after_three_looks(self):
        self.cloud.polls = ("running",)
        job = self.left_running()
        self.limit = self.clock.time + 100
        self.clock.time += 3600
        started = self.clock.passed
        self.crb("run", job, "--live", code=5, transport=self.dropping(3))
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
        self.assertEqual(self.clock.passed - started, 10)


class DroppedConfirmation(LiveCase):
    """The cancel got through, but the first look at the result did not."""

    def dropping_after_cancel(self, path, times, answer=None):
        self.lost = []

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith(path) and len(self.lost) < times \
                    and self.cloud.sent("POST", JOB + "/cancel"):
                self.lost.append(url)
                if answer:
                    return answer
                raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        return transport

    def test_a_timed_out_shot_is_still_confirmed(self):
        self.cloud.polls = ("running",)
        for path, answer in ((JOB, None), (LISTING, None), (LISTING, Response(503, b"")),
                             (LISTING, Response(200, b"<html>")),
                             (LISTING, Response(302, b"", {"Location": "http://wifi.example/"}))):
            with self.subTest(path, answer=answer):
                self.cloud.jobs.clear()
                self.cloud.requests.clear()
                job = self.smoke()
                self.crb("run", job, "--live", code=5, transport=self.dropping_after_cancel(path, 1, answer))
                self.assertEqual(self.status(job)["reason"], "timed_out")
                self.assertEqual(self.status(job)["reservations_usd"], "0.000000")

    def test_kill_is_still_confirmed(self):
        self.cloud.polls = ("running",)
        job = self.left_running()
        result = json.loads(self.crb("kill", job, "--live", transport=self.dropping_after_cancel(JOB, 2)))
        self.assertEqual((result["cancelled"], result["problems"]), (["r1"], []))
        self.assertEqual(self.attempts(job)[0]["state"], "killed")

    def test_kill_gives_up_after_three_tries(self):
        self.cloud.polls = ("running",)
        job = self.left_running()
        started = self.clock.passed
        self.crb("kill", job, "--live", code=7, transport=self.dropping_after_cancel(JOB, 1000))
        self.assertEqual((len(self.lost), self.clock.passed - started), (3, 10))
        self.assertEqual(self.attempts(job)[0]["state"], "unknown")
        self.assertEqual(self.status(job)["reservations_usd"], "1.000000")

    def test_a_refusal_is_not_asked_again(self):
        self.cloud.polls = ("running",)
        job = self.left_running()
        self.crb("kill", job, "--live", code=7,
                 transport=self.dropping_after_cancel(JOB, 1000, Response(404, b"{}")))
        self.assertEqual(len(self.lost), 1)

    def test_a_bad_connection_does_not_keep_kill_all_from_the_next_job(self):
        """r1 stays 'canceling', and two of three looks at it time out after a minute. r9 is billed meanwhile."""
        self.cloud.jobs.update(r1=["running"], r9=["running"])
        looks, cancelled = [], {}

        def transport(method, url, headers, body):
            if url.endswith("/cancel"):
                cancelled.setdefault(url[-9:-7], self.clock.passed)
            elif url.endswith(JOB):
                looks.append(url)
                if len(looks) % 3:
                    self.clock.sleep(60)
                    raise TimeoutError("timed out")
                return Response(200, b'{"id": "r1", "status": "canceling"}')
            return self.cloud(method, url, headers, body)
        self.crb("kill", "--all", "--live", code=7, transport=transport)
        self.assertEqual(self.cloud.jobs["r9"], ["canceled"])
        self.assertLessEqual(cancelled["r9"] - cancelled["r1"], 200)


if __name__ == "__main__":
    unittest.main()
