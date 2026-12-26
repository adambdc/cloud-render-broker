"""QA tools that fail, and the delivery folder."""
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from helpers import BrokerCase

from broker import package, qa


class Tools(BrokerCase):
    """A broken ffmpeg must not look like a broken video: a rejected shot is rendered, and paid for, again."""

    def script(self, body):
        path = self.tmp / "tool"
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return str(path)

    def test_broken_ffprobe_rejects_nothing(self):
        job = self.approved()
        self.crb("run", job)
        broken = self.script('echo "dyld: Library not loaded: libavutil.dylib" >&2; kill -ABRT $$')
        for name in ("FFPROBE", "FFMPEG"):
            for tool in (broken, str(self.tmp / "not-installed")):
                with self.subTest(name=name, tool=tool), mock.patch.object(qa, name, tool):
                    self.crb("qa", job, code=6)
                    self.assertEqual(self.status(job)["shots"][0]["status"], "rendered")
        self.crb("run", job)
        self.assertEqual(self.submits, 1)
        self.crb("qa", job)

    def test_a_tool_that_hangs_is_stopped_and_judges_nothing(self):
        job = self.approved()
        self.crb("run", job)
        hangs = self.script('[ "$1" = -version ] && exit 0; exec sleep 600')
        with mock.patch.object(qa, "FFPROBE", hangs), mock.patch.object(qa, "TOOL_TIMEOUT_S", 0.5):
            self.crb("qa", job, code=6)
        self.assertEqual(self.status(job)["shots"][0]["status"], "rendered")

    def test_a_tool_that_fails_on_a_clip_for_its_own_reasons_judges_nothing(self):
        job = self.approved()
        self.crb("run", job)
        for name, ending in (("FFPROBE", "kill -KILL $$"), ("FFMPEG", "kill -KILL $$"),
                             ("FFMPEG", 'echo "Exiting normally, received signal 15." >&2; exit 255'),
                             ("FFMPEG", "echo \"No such filter: 'freezedetect'\" >&2; exit 8")):
            tool = self.script(f'[ "$1" = -version ] && exit 0\n{ending}')
            with self.subTest(name=name, ending=ending), mock.patch.object(qa, name, tool):
                self.crb("qa", job, code=6)
                self.assertEqual(self.status(job)["shots"][0]["status"], "rendered")


class Packaging(BrokerCase):
    def reviewed(self, shots=1, passed=("s01",)):
        job = self.approved(shots=shots)
        self.crb("run", job)
        self.crb("qa", job)
        for shot in passed:
            self.crb("review", job, shot, "pass")
        return job

    def test_a_failed_package_keeps_the_previous_delivery(self):
        job = self.reviewed()
        folder = Path(self.crb("package", job, "--final").strip())
        before = {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        with mock.patch.object(package, "contact_sheet", return_value=False):
            self.crb("package", job, "--final", code=6)
        self.assertEqual({p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()}, before)
        self.crb("package", job, "--final")
        self.assertEqual(sorted(p.name for p in folder.parent.iterdir()),
                         ["contact_sheet.png", "delivery", "manifests", "renders"])

    @unittest.skipUnless(hasattr(os, "chflags"), "files can be locked on macOS only")
    def test_locked_files_in_the_previous_delivery(self):
        """Locked in Finder: such a file can be moved along with its folder, but not deleted."""
        job = self.reviewed()
        folder = Path(self.crb("package", job, "--final").strip())
        names = sorted(p.name for p in folder.rglob("*"))
        (folder / "notes.txt").write_text("from the client")
        for locked in (folder / "notes.txt", folder / "shots" / "s01.mp4"):
            os.chflags(locked, stat.UF_IMMUTABLE)
        self.crb("package", job, "--final")
        self.assertEqual(sorted(p.name for p in folder.rglob("*")), names)
        self.assertEqual([p.read_text() for p in folder.parent.rglob("notes.txt")], ["from the client"])
        os.chflags(folder, stat.UF_IMMUTABLE)  # now the folder itself cannot be replaced
        self.crb("package", job, "--final", code=1)
        self.assertEqual(sorted(p.name for p in folder.rglob("*")), names)

    def test_draft_holds_only_accepted_shots(self):
        job = self.reviewed(shots=2)
        self.crb("package", job, "--final", code=6)
        folder = Path(self.crb("package", job).strip())
        self.assertEqual(folder.name, "delivery-draft")
        self.assertEqual([p.name for p in (folder / "shots").iterdir()], ["s01.mp4"])
        self.assertEqual(self.status(job)["state"], "rendered")

    def test_a_rerendered_shot_reopens_a_packaged_job(self):
        job = self.reviewed()
        self.crb("package", job, "--final")
        self.crb("run", job)  # nothing to do
        self.assertEqual(self.status(job)["state"], "packaged")
        self.crb("review", job, "s01", "fail")
        self.crb("run", job)
        self.assertEqual(self.submits, 2)
        self.assertEqual(self.status(job)["state"], "rendered")  # the delivery holds the rejected clip

    def test_a_recovered_render_reopens_a_packaged_job(self):
        """The run dies during the second attempt, the first is accepted after all and packaged. Then it is collected."""
        for ending, state in (("success", "rendered"), ("fail", "packaged")):
            with self.subTest(ending):
                job = self.reviewed()
                self.crb("review", job, "s01", "fail")
                with mock.patch("broker.runner.Runner._watch", side_effect=KeyboardInterrupt):
                    self.crb("run", job, code=7)
                self.crb("review", job, "s01", "pass")
                self.crb("package", job, "--final")
                remote = self.remote
                remote.state["jobs"][f"fake-{self.submits:04d}"]["behavior"] = ending
                remote._save()
                self.crb("run", job)
                self.assertEqual(self.status(job)["state"], state)


if __name__ == "__main__":
    unittest.main()
