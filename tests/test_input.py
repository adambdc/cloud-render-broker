"""Malformed manifests and arguments: always a clear refusal, never a crash or a path outside the job."""
import json
import os
import unittest
from unittest import mock

from helpers import BrokerCase

from broker import cli
from broker.manifest import load_manifest
from broker.models import ManifestError


class MalformedInput(BrokerCase):
    def test_out_of_range_numbers_are_invalid_not_a_crash(self):
        for changes in ({"cap_usd": 10 ** 400}, {"gpu_rate_usd_per_hour": 10 ** 400}, {"timeout_seconds": 10 ** 400}):
            with self.subTest(changes=list(changes)):
                self.crb("plan", self.write_manifest(**changes), code=2)
        path = self.write_manifest()
        text = path.read_text()
        for old, new in (('"seed": 1', '"seed": 1' + "0" * 400), ('"image": "still.png"', '"image": "still.png", "x": 1e999'),
                         ('"timeout_seconds": 90', '"timeout_seconds": NaN')):
            with self.subTest(new=new[:30]):
                self.assertIn(old, text)
                path.write_text(text.replace(old, new))
                self.crb("plan", path, code=2)

    def test_workflow_with_an_infinite_number_is_refused(self):
        path = self.write_manifest()
        workflow = path.parent / "workflow_api.json"
        workflow.write_text(workflow.read_text().replace('"{{seed}}"', '"{{seed}}", "cfg": 1e999'))
        self.crb("plan", path, code=2)

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_still(self):
        job = self.approved()
        still = self.tmp / "project" / "still.png"
        still.chmod(0)
        self.addCleanup(still.chmod, 0o644)
        self.crb("plan", still.parent / "manifest.json", code=2)
        self.crb("run", job, code=3)
        self.assertEqual(self.submits, 0)

    def test_shot_ids_cannot_leave_the_job_folder(self):
        path = self.write_manifest()
        data = json.loads(path.read_text())
        for bad in ("../x", "a/b", ".hidden", "-rf", "s01\n", "s 1", "", "é", None, 1):
            data["shots"][0]["id"] = bad
            path.write_text(json.dumps(data))
            with self.subTest(bad), self.assertRaises(ManifestError):
                load_manifest(path)

    def test_job_ids_are_looked_up_never_used_as_paths(self):
        manifest = self.write_manifest()
        for argv in (("status", "../x"), ("approve", "../x", "--cap", 5), ("run", "../x"), ("kill", "../x"),
                     ("qa", "../x"), ("package", "../x"), ("plan", manifest, "--job", "../x")):
            with self.subTest(argv[0]):
                self.crb(*argv, code=2)
        self.assertFalse((self.home / "jobs").exists())

    def test_cap_must_be_a_real_positive_amount(self):
        job = self.plan()
        for bad in ("NaN", "sNaN", "inf", "-1", "five", ""):
            with self.subTest(bad), self.assertRaises(SystemExit) as caught, mock.patch("sys.stderr"):
                cli.main(["approve", job, f"--cap={bad}"])
            self.assertEqual(caught.exception.code, 2)
        self.crb("approve", job, "--cap", 0, code=2)
        self.crb("run", job, code=3)


if __name__ == "__main__":
    unittest.main()
