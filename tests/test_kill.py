"""Stopping paid work: `crb kill`, the timeout cancel, and a kill that meets a running `crb run`."""
import json
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from test_live import LISTING, STORAGE, FakeCloud, MockCloudCase

from broker.ledger import Ledger
from broker.providers import comfy_cloud
from broker.providers.comfy_cloud import Response
from broker.providers.fake import SimulatedCrash
from broker.runner import Runner, run_lock

WAIT_S = 30  # only reached when a test is about to fail


class LiveCase(MockCloudCase):
    def left_running(self, **changes):
        """A live job whose broker died while its remote job was running."""
        job = self.smoke(**changes)
        with mock.patch("broker.runner.Runner._watch", side_effect=KeyboardInterrupt):
            self.live("run", job, code=7)
        return job

    def left_submitting(self):
        """A live job whose broker died during the submission: an open attempt without a job id."""
        job = self.smoke()
        with mock.patch.object(comfy_cloud.ComfyCloudProvider, "submit", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.live("run", job)
        [attempt] = self.ledger().attempts(job)
        return job, attempt

    def attempts(self, job, shot=0):
        return self.status(job)["shots"][shot]["attempts"]


class KillEverything(LiveCase):
    def setUp(self):
        super().setUp()
        self.cloud.polls = ("running",)

    def test_one_unreadable_job_does_not_stop_kill_all(self):
        """r1 cannot be read any more. r2 was started by hand in the web UI and is still being billed."""
        job = self.left_running()
        self.cloud.jobs["r2"] = ["running"]

        def transport(method, url, headers, body):
            if "/api/v2/jobs/r1" in url:
                return Response(500, b"{}")
            return self.cloud(method, url, headers, body)
        self.crb("kill", "--all", "--live", code=7, transport=transport)
        self.assertEqual(self.cloud.jobs["r2"], ["canceled"])
        self.assertEqual(self.attempts(job)[0]["state"], "unknown")
        self.assertEqual(self.status(job)["reservations_usd"], "1.000000")

    def test_kill_all_tries_each_unconfirmed_job_once(self):
        self.cloud.jobs["r9"] = ["running"]
        cancels = []

        def transport(method, url, headers, body):
            if url.endswith("/cancel"):
                cancels.append(url)
                return Response(200, b"{}")  # accepted, but the job keeps running
            return self.cloud(method, url, headers, body)
        out = json.loads(self.crb("kill", "--all", "--live", code=7, transport=transport))
        self.assertEqual(len(cancels), 1)
        self.assertIn("still running: r9", out["problems"])

    def test_a_job_the_provider_forgot_does_not_stop_kill_all(self):
        self.scenario({"s01": "hang"})
        jobs = []
        for _ in range(2):
            jobs.append(self.approved())
            with mock.patch("broker.runner.Runner._watch", side_effect=KeyboardInterrupt):
                self.crb("run", jobs[-1], code=7)
        state = self.home / "fake_provider" / "state.json"
        data = json.loads(state.read_text())
        del data["jobs"]["fake-0001"]
        state.write_text(json.dumps(data))
        self.crb("kill", "--all", code=7)
        self.assertEqual(self.remote.list_running(), [])
        self.assertEqual([self.attempts(job)[0]["state"] for job in jobs], ["unknown", "killed"])

    def test_an_unusable_listing_does_not_stop_kill_all(self):
        self.left_submitting()  # comes first, and can only be looked up in the listing
        self.left_running()

        def transport(method, url, headers, body):
            if url.endswith(LISTING):
                return Response(302, b"", {"Location": "http://login.example/"})
            return self.cloud(method, url, headers, body)
        self.crb("kill", "--all", "--live", code=7, transport=transport)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})


class CancelRetry(LiveCase):
    def failing_cancels(self, failures):
        left = [failures]

        def transport(method, url, headers, body):
            if url.endswith("/cancel") and left[0]:
                left[0] -= 1
                raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        return transport

    def test_timed_out_shot_is_cancelled_despite_one_dropped_request(self):
        self.cloud.polls = ("running",)
        job = self.smoke()
        self.crb("run", job, "--live", code=5, transport=self.failing_cancels(1))
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]}, "a timed-out paid job was left running")
        self.assertEqual(self.status(job)["reason"], "timed_out")
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")

    def test_a_cancel_that_never_gets_through_is_unknown(self):
        self.cloud.polls = ("running",)
        job = self.smoke()
        self.crb("run", job, "--live", code=7, transport=self.failing_cancels(1000))
        status = self.status(job)
        self.assertEqual((status["reason"], status["reservations_usd"]), ("unknown_remote_state", "1.000000"))
        self.live("kill", job)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})


class TimeLimit(LiveCase):
    def test_setting_the_clock_back_does_not_extend_it(self):
        self.cloud.polls = ("running",)
        job = self.smoke()  # may take 100 s
        waited, real = [], self.clock.sleep

        def sleep(seconds):
            waited.append(seconds)
            real(seconds)
            if len(waited) == 3:
                self.clock.time -= 3600
        with mock.patch.object(self.clock, "sleep", sleep):
            self.live("run", job, code=5)
        self.assertEqual(sum(waited), 100)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})


class KillMeetsRunner(LiveCase):
    def test_kill_keeps_a_render_the_runner_just_saved(self):
        """The clip finishes as the operator kills the job. It is paid for and on disk, so it must not be lost."""
        self.cloud.polls = ("succeeded",)
        job = self.smoke()
        downloading, may_finish = threading.Event(), threading.Event()
        errors = []

        def slow_download(method, url, headers, body):
            if url == STORAGE:
                downloading.set()
                self.assertTrue(may_finish.wait(WAIT_S))
            return self.cloud(method, url, headers, body)

        def runner():
            ledger = Ledger(self.home)
            try:
                Runner(ledger, self.adapter(slow_download), self.clock, live=True).run(job)
            except Exception as exc:
                errors.append(exc)
            finally:
                ledger.close()
        thread = threading.Thread(target=runner)
        thread.start()
        self.assertTrue(downloading.wait(WAIT_S))
        reads = []

        def kill_transport(method, url, headers, body):
            if method == "GET" and url.endswith("/api/v2/jobs/r1"):
                reads.append(url)
                if len(reads) == 2:  # the cost lookup, the last thing kill does before it writes
                    may_finish.set()
                    thread.join(WAIT_S)
            return self.cloud(method, url, headers, body)
        self.crb("kill", job, "--live", transport=kill_transport)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.attempts(job)[0]["state"], "succeeded")
        self.assertEqual(self.status(job)["state"], "killed")
        self.crb("approve", job, "--cap", 5)
        self.live("run", job)
        self.assertEqual(len(self.cloud.jobs), 1, "the same clip was paid for twice")

    def test_kill_does_not_hold_money_for_a_submission_that_was_refused_meanwhile(self):
        job, attempt = self.left_submitting()
        listings = []

        def transport(method, url, headers, body):
            if url.endswith(LISTING):
                listings.append(url)
                if len(listings) == 1:  # after kill read the attempt: the runner hears "no" and gives up
                    self.ledger().close_attempt(attempt, "failed", Decimal(0), error="submission rejected: HTTP 402")
            return self.cloud(method, url, headers, body)
        self.crb("kill", job, "--live", transport=transport)
        self.assertEqual(self.attempts(job)[0]["state"], "failed")
        self.assertEqual(self.status(job)["reservations_usd"], "0.000000")

    def kill_just_after(self, event, *argv, code=0):
        """`event` happens after kill read the ledger and the listing, right before it takes the run lock."""
        def lock(home):
            event()
            return run_lock(home)
        with mock.patch("broker.runner.run_lock", lock):
            self.live("kill", *argv, code=code)

    def test_a_job_accepted_while_kill_was_looking_is_cancelled(self):
        """The runner got the job id, lost the connection and quit. kill still has the attempt without an id."""
        job, attempt = self.left_submitting()

        def accepted():
            self.cloud.jobs["r1"] = ["running"]
            self.ledger().mark_submitted(attempt, "r1", self.clock.now())
        self.kill_just_after(accepted, job)
        self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]}, "kill said ok and left a paid job running")
        self.assertEqual(self.attempts(job)[0]["state"], "killed")
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")

    def test_kill_all_meets_a_job_accepted_while_it_was_looking(self):
        job, attempt = self.left_submitting()

        def transport(method, url, headers, body):
            reply = self.cloud(method, url, headers, body)
            if url.endswith(LISTING) and not self.cloud.jobs:  # the first, empty listing is on its way
                self.cloud.jobs["r1"] = ["running"]
                self.ledger().mark_submitted(attempt, "r1", self.clock.now())
            return reply
        result = json.loads(self.crb("kill", "--all", "--live", transport=transport))
        self.assertEqual((result["cancelled"], result["problems"]), (["r1"], []))
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")

    def test_a_job_accepted_without_a_reply_is_not_called_stopped(self):
        for everything in (False, True):
            with self.subTest(all=everything):
                self.cloud.jobs.clear()
                job, _ = self.left_submitting()
                self.kill_just_after(lambda: self.cloud.jobs.update(r1=["running"]), "--all" if everything else job,
                                     code=7)
                self.assertEqual(self.attempts(job)[0]["state"], "unknown")
                self.live("kill", "--all")
                self.assertEqual(self.cloud.jobs, {"r1": ["canceled"]})
                self.assertEqual(self.attempts(job)[0]["state"], "killed")

    def test_an_unconfirmed_cancel_keeps_a_render_the_runner_just_saved(self):
        job = self.left_running()
        [attempt] = self.ledger().attempts(job)

        def transport(method, url, headers, body):
            if url.endswith("/cancel"):
                self.ledger().close_attempt(attempt, "succeeded", Decimal("0.6"), output_path="a1.mp4")
            elif url.endswith("/api/v2/jobs/r1"):
                return Response(500, b"{}")
            return self.cloud(method, url, headers, body)
        self.crb("kill", job, "--live", code=7, transport=transport)
        self.assertEqual(self.attempts(job)[0]["state"], "succeeded")

    def test_the_runner_does_not_reopen_what_kill_closed(self):
        self.cloud.polls = ("running",)
        job = self.smoke()

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith("/api/v2/jobs/r1"):
                self.live("kill", job)
                raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        self.crb("run", job, "--live", code=7, transport=transport)
        self.assertEqual(self.attempts(job)[0]["state"], "killed")
        self.cloud.polls = ("succeeded",)
        self.crb("approve", job, "--cap", 5)
        self.live("run", job)


class FinishedBeforeTheKill(LiveCase):
    """kill finds the clip already rendered. It is paid for, so the next approved run has to collect it."""

    class Cloud(FakeCloud):
        def answer(self, method, path, body):
            ref = path.removeprefix("/api/v2/jobs/").removesuffix("/cancel")
            if path.endswith("/cancel") and self.jobs[ref] == ["succeeded"]:
                return 409, {"error": "already finished"}, {}
            return super().answer(method, path, body)

    def setUp(self):
        super().setUp()
        self.cloud = self.Cloud(polls=("running",))

    def finished(self):
        """The clip was finished after the run had stopped watching it."""
        job = self.left_running()
        self.cloud.jobs["r1"] = ["succeeded"]
        return job

    def money(self, job):
        status = self.status(job)
        return status["spent_usd"], status["reservations_usd"]

    def assert_collected(self, job):
        self.cloud.polls = ("succeeded",)  # what a second submission would get
        self.crb("approve", job, "--cap", 5)
        self.live("run", job)
        self.assertEqual(list(self.cloud.jobs), ["r1"], "the same clip was paid for twice")
        self.assertEqual([a["state"] for a in self.attempts(job)], ["succeeded"])
        self.assertEqual(Path(self.status(job)["shots"][0]["output"]).read_bytes(), b"video")

    def test_after_the_run_has_stopped(self):
        for target in ("JOB", "--all"):
            with self.subTest(target):
                self.cloud.jobs.clear()
                job = self.finished()
                result = json.loads(self.live("kill", job if target == "JOB" else target))
                self.assertEqual(self.status(job)["state"], "killed")
                self.assertEqual(self.money(job), ("0.600000", "0.000000"))
                self.live("run", job, code=3)  # still needs a fresh approval
                self.assert_collected(job)
                self.assertEqual(self.money(job), ("0.600000", "0.000000"))
                self.assertEqual((result["cancelled"], result["problems"]), ([], []))  # it had nothing to cancel

    def test_while_a_running_run_loses_its_next_request(self):
        for lost in ("/api/v2/jobs/r1", STORAGE):
            with self.subTest(lost):
                self.cloud.jobs.clear()
                job, killed = self.smoke(), []

                def transport(method, url, headers, body):
                    if method == "GET" and url.endswith(lost) and not killed:
                        self.cloud.jobs["r1"] = ["succeeded"]
                        killed.append(self.live("kill", job))
                        raise ConnectionResetError("connection reset")
                    if self.cloud.jobs.get("r1") == ["running"] and lost == STORAGE:
                        self.cloud.jobs["r1"] = ["succeeded"]
                    return self.cloud(method, url, headers, body)
                # A lost status check is asked again, so that run collects the clip itself. A lost download is not.
                self.crb("run", job, "--live", code=7 if lost == STORAGE else 0, transport=transport)
                self.assertEqual(len(killed), 1)
                self.assertEqual(self.status(job)["state"], "killed")
                self.assertEqual(self.attempts(job)[0]["state"], "unknown" if lost == STORAGE else "succeeded")
                self.assertEqual(self.money(job), ("0.600000", "0.000000"))
                self.assert_collected(job)

    def test_the_recorded_cost_never_goes_down(self):
        """Nobody watched the job, so it ran past its limit: $2 for a reservation of $1."""
        def transport(method, url, headers, body):
            if url == STORAGE:
                raise ConnectionResetError("connection reset")
            return self.cloud(method, url, headers, body)
        for later in (None, 0):  # what the provider says once the clip is collected
            with self.subTest(later):
                self.cloud.jobs.clear()
                self.cloud.polls, self.cloud.execution_ms = ("running",), 200_000
                job = self.finished()
                self.live("kill", job)
                self.assertEqual(self.money(job), ("2.000000", "0.000000"))
                self.crb("approve", job, "--cap", 5)
                self.crb("run", job, "--live", code=7, transport=transport)
                self.assertEqual(self.money(job), ("2.000000", "0.000000"))
                self.cloud.execution_ms = later
                self.assert_collected(job)
                self.assertEqual(self.money(job), ("2.000000", "0.000000"))

    def test_later_kills_have_nothing_to_stop(self):
        job = self.finished()
        self.live("kill", job)
        self.crb("approve", job, "--cap", 5)
        self.crb("kill", "--all")  # the simulated work only
        self.live("kill", "--all")
        self.assertEqual(self.status(job)["state"], "approved")
        self.live("kill", job)
        self.assert_collected(job)


class Cost(LiveCase):
    """60 s of GPU time, always at the hourly rate that the attempt was reserved at."""

    def while_the_key_is_read(self, event):
        """Reading the key can wait on a Keychain prompt."""
        real, calls = comfy_cloud.load_api_key, []

        def load_api_key():
            calls.append(1)
            if len(calls) == 1:
                event()
            return real()
        return mock.patch.object(comfy_cloud, "load_api_key", load_api_key)

    def replan(self, job, rate):
        path = self.tmp / "project" / "manifest.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "gpu_rate_usd_per_hour": rate}))
        self.crb("plan", path, "--job", job)
        self.crb("approve", job, "--cap", 5)

    def test_cost_is_never_zero_for_an_attempt_that_starts_while_the_key_is_read(self):
        job = self.smoke()

        def start():
            with mock.patch("broker.runner.Runner._watch", side_effect=KeyboardInterrupt):
                self.live("run", job, code=7)
        with self.while_the_key_is_read(start):
            self.live("kill", job)
        self.assertEqual(self.attempts(job)[0]["state"], "killed")
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")

    def test_kill_all_with_jobs_at_different_rates(self):
        jobs = [self.left_running(gpu_rate_usd_per_hour=rate) for rate in (3.6, 36)]
        self.live("kill", "--all")
        self.assertEqual([self.status(job)["spent_usd"] for job in jobs], ["0.060000", "0.600000"])

    def test_a_higher_rate_approved_while_the_key_is_read(self):
        job = self.smoke(gpu_rate_usd_per_hour=0.36)
        with self.while_the_key_is_read(lambda: self.replan(job, 36)):
            self.live("run", job)
        self.assertEqual(self.status(job)["spent_usd"], "0.600000")

    def test_a_rate_changed_between_two_shots(self):
        job = self.left_running(shots=2)
        self.replan(job, 3.6)
        self.live("run", job)
        self.assertEqual([self.attempts(job, shot)[0]["actual_usd"] for shot in (0, 1)], ["0.600000", "0.060000"])


if __name__ == "__main__":
    unittest.main()
