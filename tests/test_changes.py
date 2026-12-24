"""A job's changed files never carry one of the worker's own secrets to Sazed."""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sazed_worker import scrub
from sazed_worker.agent_process import JobFailed
from sazed_worker.changes import changed_files, without_secrets

SECRETS = {"WORKER_KEY": "worker-key-0123456789", "CLAUDE_TOKEN": "claude-token-0123456789"}
CLONE_TOKEN = "clone-token-0123456789"


class ChangedFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.before, self.after = Path(tmp.name, "before"), Path(tmp.name, "after")
        self.before.mkdir()
        self.after.mkdir()
        for name, value in SECRETS.items():
            patch = mock.patch.object(scrub, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        scrub.extra_secrets.add(CLONE_TOKEN)
        self.addCleanup(scrub.extra_secrets.clear)

    def test_a_file_holding_any_known_secret_stops_the_job_and_names_only_the_file(self):
        for secret in (*SECRETS.values(), CLONE_TOKEN):
            with self.subTest(secret):
                (self.after / "notes.bin").write_bytes(b"\xff\x00key=" + secret.encode() + b"\n")
                with self.assertRaises(JobFailed) as caught:
                    without_secrets(changed_files(self.before, self.after))
                self.assertIn("notes.bin", str(caught.exception))
                self.assertNotIn(secret, str(caught.exception))

    def test_a_file_the_job_did_not_change_is_not_checked(self):
        for root in (self.before, self.after):
            (root / "old.txt").write_text(CLONE_TOKEN)
        self.assertEqual(without_secrets(changed_files(self.before, self.after)), {})

    def test_other_changes_still_go_out(self):
        (self.before / "gone.txt").write_text("x")
        (self.after / "new.txt").write_text("hello\n")
        self.assertEqual(
            without_secrets(changed_files(self.before, self.after)),
            {"gone.txt": None, "new.txt": base64.b64encode(b"hello\n").decode()},
        )

    def test_an_unset_or_short_secret_matches_nothing(self):
        (self.after / "new.txt").write_text("hello short\n")
        with mock.patch.object(scrub, "WORKER_KEY", ""), mock.patch.object(
            scrub, "CLAUDE_TOKEN", "short"
        ):
            changes = without_secrets(changed_files(self.before, self.after))
        self.assertEqual(list(changes), ["new.txt"])
