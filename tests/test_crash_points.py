"""The broker dies in the middle of a paid attempt: what the ledger says, and what the next run does."""
import subprocess
import sys
import unittest
from unittest import mock

from helpers import ROOT, BrokerCase
from test_kill import LiveCase
from test_live import BASE, STORAGE

from broker.providers import comfy_cloud
from broker.providers.fake import SimulatedCrash

WAIT_S = 60  # only reached when a test is about to fail


class CrashPoints(LiveCase):
    """The broker dies at each step of one paid attempt. It must never pay twice, nor call the money free."""

    def setUp(self):
        super().setUp()
        self.cloud.polls = ("succeeded",)

    def crash_at(self, job, method, path, *, after):
        def transport(m, url, headers, body):
            hit = m == method and url in (path, BASE + path)
            if hit and not after:
                raise SimulatedCrash
            reply = self.cloud(m, url, headers, body)
            if hit:
                raise SimulatedCrash
            return reply
        with self.assertRaises(SimulatedCrash):
            self.crb("run", job, "--live", transport=transport)

    def expect(self, job, state, *, spent="0.000000", held="1.000000", jobs=1):
        status = self.status(job)
        self.assertEqual(([a["state"] for a in status["shots"][0]["attempts"]], status["spent_usd"],
                          status["reservations_usd"], len(self.cloud.jobs)), ([state], spent, held, jobs))

    def test_before_the_submission_leaves(self):
        job = self.smoke()
        self.crash_at(job, "POST", "/api/v2/jobs", after=False)
        self.expect(job, "reserved", jobs=0)
        self.live("run", job, code=7)  # from here it cannot tell, so it does not submit
        self.expect(job, "unknown", jobs=0)

    def test_after_the_submission_before_the_id_is_saved(self):
        job = self.smoke()
        self.crash_at(job, "POST", "/api/v2/jobs", after=True)
        self.expect(job, "reserved")
        self.live("run", job, code=7)
        self.live("run", job, code=7)
        self.expect(job, "unknown")

    def test_during_the_download(self):
        job = self.smoke()
        self.crash_at(job, "GET", STORAGE, after=False)
        self.expect(job, "submitted")
        self.assertIsNone(self.status(job)["shots"][0]["output"])
        self.live("run", job)
        self.expect(job, "succeeded", spent="0.600000", held="0.000000")

    def test_after_the_download_before_the_cost_is_saved(self):
        job = self.smoke()
        with mock.patch.object(comfy_cloud.ComfyCloudProvider, "cost", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.live("run", job)
        self.expect(job, "submitted")
        self.live("run", job)
        self.expect(job, "succeeded", spent="0.600000", held="0.000000")


class SeveralProcesses(BrokerCase):
    def test_runs_started_together_submit_each_shot_once(self):
        job = self.approved(shots=2)
        runs = [subprocess.Popen([sys.executable, str(ROOT / "scripts" / "crb"), "run", job], cwd=ROOT,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        codes = []
        for run in runs:
            errors = run.communicate(timeout=WAIT_S)[1]
            self.assertIn(run.returncode, (0, 7), errors)  # 7: another crb is working here
            codes.append(run.returncode)
        self.assertIn(0, codes)
        self.assertEqual(self.submits, 2)
        self.assertEqual([len(s["attempts"]) for s in self.status(job)["shots"]], [1, 1])


if __name__ == "__main__":
    unittest.main()
