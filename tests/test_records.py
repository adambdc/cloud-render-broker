"""Ledger records and `crb status` stay readable, whatever text or clock they meet."""
import json
import sqlite3
import unittest
from pathlib import Path

from test_kill import LiveCase

from broker.models import redact_json


class ReadableRecords(LiveCase):
    def test_status_json_stays_valid_after_a_bad_key_error(self):
        self.cloud.upload = (401, {"message": "Missing or invalid bearer token"})
        job = self.smoke()
        self.live("run", job, code=5)
        self.assertIn("HTTP 401", self.attempts(job)[0]["error"])  # attempts() parses `status --json`

    def test_a_review_reason_cannot_break_the_job(self):
        job = self.approved()
        self.crb("run", job)
        self.crb("review", job, "s01", "fail", "--reason", 'the ring bearer "looks odd"')
        self.assertEqual(self.status(job)["shots"][0]["status"], "rejected")
        self.crb("run", job)

    def test_redact_json_hides_secrets_at_any_depth(self):
        text = redact_json({"a": ['Authorization: "Bearer abc123"'], "b": {"c": "comfyui-abc123"}, "n": 1,
                            "bearer abc123": None, "path": Path("/x")})
        self.assertNotIn("abc123", text)
        self.assertEqual((json.loads(text)["n"], json.loads(text)["path"]), (1, "/x"))

    def test_one_damaged_job_does_not_hide_the_others(self):
        good, bad = self.approved(), self.approved()
        ledger = self.ledger()
        (ledger.frozen_dir(bad, ledger.job(bad)["manifest_hash"]) / "files.json").unlink()
        listed = json.loads(self.crb("status", "--json", code=2))
        self.assertEqual([s["job"] for s in listed], [good])
        self.assertIn(bad, self.log)

    def rejected(self, change, *values):
        """A job whose only render was rejected, with a change to the ledger afterwards."""
        job = self.approved()
        self.crb("run", job)
        self.crb("review", job, "s01", "fail")
        db = sqlite3.connect(self.home / "ledger.sqlite3")
        db.execute(change, values)
        db.commit()
        db.close()
        return job

    def rejected_then_clock_set_back(self):
        return self.rejected("UPDATE attempts SET created_at = created_at + 86400")  # rendered "tomorrow"

    def test_a_verdict_that_an_earlier_version_stored_as_broken_json(self):
        """What it kept of the reason in test_a_review_reason_cannot_break_the_job."""
        job = self.rejected("UPDATE qa_results SET details = ?",
                            '{"reason": "the ring bearer [REDACTED]"looks odd\\""}')
        self.crb("status")
        self.assertEqual(self.status(job)["shots"][0]["status"], "rejected")
        self.crb("run", job)
        self.assertEqual(self.submits, 2)

    def test_newest_render_counts_even_if_the_clock_was_set_back(self):
        job = self.rejected_then_clock_set_back()
        self.crb("run", job)
        self.assertEqual(self.submits, 2)
        self.assertEqual(self.status(job)["shots"][0]["status"], "rendered")

    def test_last_attempt_decides_the_exit_code_even_if_the_clock_was_set_back(self):
        self.scenario({"s01": ["success", "fail", "fail"]})
        job = self.rejected_then_clock_set_back()
        self.crb("run", job, code=5)  # the provider broke; 6 would mean that people rejected the last one
        self.assertEqual([a["number"] for a in self.attempts(job)], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
