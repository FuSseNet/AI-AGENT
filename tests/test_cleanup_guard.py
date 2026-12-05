"""A failed Docker cleanup must keep the work copy reserved."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assistant_lab.sandbox import (CommandResult, DockerSandbox, SandboxCleanupUnconfirmed,
                                   SandboxError, SnapshotManager)


class CleanupGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "project"
        source.mkdir()
        (source / "README.md").write_text("Fixture.\n", encoding="utf-8")
        self.manager = SnapshotManager(root / "snapshots")
        self.snapshot = self.manager.create(source, mode="edit")

    def test_unconfirmed_cleanup_keeps_lease_and_rejects_next_executor(self):
        name = None
        def process(argv, **kwargs):
            nonlocal name
            if argv[1:3] == ["image", "inspect"]:
                return CommandResult(0, "sha256:" + "a" * 64 + " linux\n", "")
            if argv[1] == "create":
                name = argv[argv.index("--name") + 1]
            if argv[1] == "rm":
                return CommandResult(1, "", "")
            if argv[1] == "ps":
                return CommandResult(0, name + "\n", "")
            return CommandResult(0, "", "")
        with patch("assistant_lab.sandbox._process", side_effect=process):
            with self.assertRaises(SandboxCleanupUnconfirmed):
                with self.manager.lease(self.snapshot.task_id):
                    DockerSandbox(self.manager, self.snapshot.task_id).shell("pwd")
        self.assertTrue((self.snapshot.directory / "executor.lease.json").exists())
        with self.assertRaises(SandboxError):
            with self.manager.lease(self.snapshot.task_id):
                self.fail("A second executor must not enter this copy")

    def test_failed_create_with_confirmed_absence_releases_lease(self):
        def process(argv, **kwargs):
            if argv[1:3] == ["image", "inspect"]:
                return CommandResult(0, "sha256:" + "a" * 64 + " linux\n", "")
            return CommandResult(0 if argv[1] == "ps" else 1, "", "")
        with patch("assistant_lab.sandbox._process", side_effect=process):
            with self.assertRaises(SandboxError):
                with self.manager.lease(self.snapshot.task_id):
                    DockerSandbox(self.manager, self.snapshot.task_id).shell("pwd")
        self.assertFalse((self.snapshot.directory / "executor.lease.json").exists())


if __name__ == "__main__":
    unittest.main()
