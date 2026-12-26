"""What voids an approval, and that nothing but a new approval brings it back."""
import unittest
from unittest import mock

from helpers import BrokerCase

from broker import cli


class ApprovalStaysVoid(BrokerCase):
    def accepted(self):
        job = self.approved()
        self.crb("run", job)
        self.crb("qa", job)
        self.crb("review", job, "s01", "pass")
        return job

    def no_new_render(self, job):
        self.crb("review", job, "s01", "fail")
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 1)

    def test_packaging_a_killed_job_does_not_bring_its_approval_back(self):
        job = self.accepted()
        self.crb("kill", job)
        self.crb("package", job, "--final")
        self.no_new_render(job)

    def test_packaging_a_replanned_job_does_not_bring_its_approval_back(self):
        job = self.accepted()
        self.crb("plan", self.tmp / "project" / "manifest.json", "--job", job)
        self.crb("package", job, "--final")
        self.no_new_render(job)

    def test_kill_during_the_resume_question_wins(self):
        job = self.approved(shots=5, gpu_rate_usd_per_hour=3600, timeout_seconds=10, startup_seconds=0)
        self.crb("run", job, code=3)

        def kill_then_yes(home, question):
            self.crb("kill", job)
            return "test"
        with mock.patch.object(cli, "_human_yes", kill_then_yes):
            self.crb("resume", job, code=3)
        self.assertEqual(self.status(job)["state"], "killed")
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 3)

    def test_kill_during_the_approve_question_wins(self):
        job = self.plan()

        def kill_then_yes(home, question):
            self.crb("kill", job)
            return "test"
        with mock.patch.object(cli, "_human_yes", kill_then_yes):
            self.crb("approve", job, "--cap", 50, code=3)
        self.crb("run", job, code=3)
        self.crb("approve", job, "--cap", 50)  # asked after the kill, so it counts
        self.crb("run", job)

    def test_a_changed_frozen_copy_voids_approval(self):
        job = self.approved()
        ledger = self.ledger()
        frozen = ledger.frozen_dir(job, ledger.job(job)["manifest_hash"])
        text = (frozen / "manifest.json").read_text()
        (frozen / "manifest.json").write_text(text.replace('"timeout_seconds": 90', '"timeout_seconds": 80'))
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 0)


if __name__ == "__main__":
    unittest.main()
