from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from assistant_lab.sandbox import SandboxError, SnapshotLimits, SnapshotManager, safe_relative
from assistant_lab.workspace_cli import main


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "project"
        self.source.mkdir()
        self.store = self.root / "snapshots"
        self.manager = SnapshotManager(self.store)

    def write(self, name, data=b"source\n"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def create(self, **kwargs):
        return self.manager.create(self.source, task_id="test-project", **kwargs)

    def test_preview_includes_resources_lockfiles_but_excludes_runtime_and_secrets(self):
        self.write("README.md")
        self.write("assets/icon.png", b"\x89PNG\r\n\x1a\n\x00data")
        self.write("package-lock.json", b'{"lockfileVersion":3}')
        self.write(".github/workflows/check.yml")
        for name in (".env", ".env.example", ".env.local", "secret.pem.bak", "credentials.json",
                     "deploy/google-calendar.client.json", "deploy/google-calendar.key",
                     "keys/private.bin", ".git/config", "node_modules/lib/index.js", "build/output.bin",
                     "__pycache__/hello.pyc"):
            self.write(name)
        preview = self.manager.preview(self.source)
        self.assertEqual(set(preview["files"]), {"README.md", "assets/icon.png", "package-lock.json",
                                               ".github/workflows/check.yml"})
        self.assertFalse(self.store.exists(), "Preview must not create output")
        self.assertEqual(preview["count"], 4)

    def test_create_copies_exact_bytes_and_keeps_authority_outside_work(self):
        original = b"\x89PNG\x00\xffresource"
        self.write("image.png", original)
        self.write("README.md", b"project\n")
        snapshot = self.create(mode="edit")
        self.assertEqual((snapshot.work / "image.png").read_bytes(), original)
        self.assertFalse((snapshot.directory / "baseline").exists(), "Only one full copy is retained")
        self.assertEqual(snapshot.baseline["image.png"]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertFalse((snapshot.work / "profile.json").exists())
        self.assertTrue((snapshot.directory / "profile.json").exists())
        (snapshot.work / "README.md").write_bytes(b"new in isolated copy")
        self.assertEqual((self.source / "README.md").read_bytes(), b"project\n")

    def test_source_store_overlap_and_runtime_sources_are_rejected(self):
        for store, source in ((self.source / "snapshots", self.source),
                              (self.root, self.source), (self.source, self.source)):
            with self.subTest(store=store), self.assertRaises(SandboxError):
                SnapshotManager(store).preview(source)
        runtime = self.root / "runs" / "project"
        runtime.mkdir(parents=True)
        with self.assertRaises(SandboxError):
            self.manager.preview(runtime)

    def test_file_count_bytes_depth_and_scan_quotas_stop_incomplete_snapshots(self):
        self.write("a.txt", b"abc")
        self.write("b.txt", b"def")
        self.write("nested/deeper/file.txt")
        limits = [SnapshotLimits(max_files=1), SnapshotLimits(max_file_bytes=2),
                  SnapshotLimits(max_total_bytes=4), SnapshotLimits(max_entries=1),
                  SnapshotLimits(max_depth=1)]
        for bounds in limits:
            with self.subTest(bounds=bounds), self.assertRaises(SandboxError):
                self.manager.preview(self.source, bounds)
        self.assertFalse(self.store.exists())

    def test_invalid_profiles_task_ids_and_paths(self):
        self.write("ok.py")
        for task_id in ("../escape", "..", "CON", "con", "x/y", "", "UPPER", "a" * 64):
            with self.subTest(task_id=task_id), self.assertRaises(SandboxError):
                self.manager.create(self.source, task_id=task_id)
        for value in ("/etc/passwd", "../file", "a/../file", "C:/a", "a\\b", "x:stream", "a~1",
                      "a/.env", "a/.env.backup", "keys/file", "a.pem.bak", "con.txt", "foo."):
            with self.subTest(path=value), self.assertRaises(SandboxError):
                safe_relative(value)
        with self.assertRaises(SandboxError):
            self.create(mode="admin")

    def test_hardlink_rejected_instead_of_silently_followed(self):
        source = self.write("a.txt")
        try:
            os.link(source, self.source / "b.txt")
        except OSError:
            self.skipTest("Host cannot create hardlinks")
        with self.assertRaises(SandboxError):
            self.manager.preview(self.source)

    def test_symlink_rejected_even_when_name_would_be_excluded(self):
        outside = self.root / "outside"
        outside.write_text("private")
        try:
            (self.source / ".env").symlink_to(outside)
        except OSError:
            self.skipTest("Host cannot create symlinks")
        with self.assertRaises(SandboxError):
            self.manager.preview(self.source)

    def test_original_change_reports_unavailable_diff_and_invalid_profile_is_rejected(self):
        self.write("README.md", b"old\n")
        snapshot = self.create(mode="edit")
        (snapshot.work / "README.md").write_bytes(b"new\n")
        (self.source / "README.md").write_bytes(b"owner update")
        change = self.manager.diff(snapshot.task_id)["changes"][0]
        self.assertTrue(change["conflict"])
        self.assertIn("unavailable", change["diff"])
        self.assertNotIn("owner update", change["diff"])
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True)
        profile_path = snapshot.directory / "profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["baseline"]["../../outside"] = {"sha256": "0" * 64, "bytes": 1}
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaises(SandboxError):
            self.manager.load(snapshot.task_id)

    def test_diff_is_against_snapshot_baseline_and_does_not_apply(self):
        self.write("README.md", b"old\n")
        self.write("binary.png", b"\x00old")
        snapshot = self.create(mode="edit")
        (snapshot.work / "README.md").write_bytes(b"new\n")
        (snapshot.work / "binary.png").write_bytes(b"\x00new")
        changes = {x["path"]: x for x in self.manager.diff(snapshot.task_id)["changes"]}
        self.assertIn("-old", changes["README.md"]["diff"])
        self.assertIn("+new", changes["README.md"]["diff"])
        self.assertIn("Binary", changes["binary.png"]["diff"])
        self.assertEqual((self.source / "README.md").read_bytes(), b"old\n")

    def test_apply_requires_owner_confirmation_and_edit_profile(self):
        self.write("file.txt", b"old")
        snapshot = self.create()
        (snapshot.work / "file.txt").write_bytes(b"new")
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id)
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True)
        self.assertEqual((self.source / "file.txt").read_bytes(), b"old")

    def test_conflict_preflights_every_source_before_first_write(self):
        self.write("a.txt", b"old a")
        self.write("b.txt", b"old b")
        snapshot = self.create(mode="edit")
        (snapshot.work / "a.txt").write_bytes(b"new a")
        (snapshot.work / "b.txt").write_bytes(b"new b")
        (self.source / "b.txt").write_bytes(b"owner changed b")
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True)
        self.assertEqual((self.source / "a.txt").read_bytes(), b"old a")
        self.assertEqual((self.source / "b.txt").read_bytes(), b"owner changed b")

    def test_apply_modifications_new_files_and_deletions_are_separately_controlled(self):
        self.write("old.txt", b"delete me")
        self.write("same.txt", b"old")
        snapshot = self.create(mode="edit")
        (snapshot.work / "old.txt").unlink()
        (snapshot.work / "same.txt").write_bytes(b"changed")
        (snapshot.work / "new.txt").write_bytes(b"new")
        for flags in ({}, {"allow_new": True}, {"allow_delete": True}):
            with self.subTest(flags=flags), self.assertRaises(SandboxError):
                self.manager.apply(snapshot.task_id, confirm=True, **flags)
            self.assertEqual((self.source / "same.txt").read_bytes(), b"old")
        result = self.manager.apply(snapshot.task_id, confirm=True, allow_new=True, allow_delete=True)
        self.assertTrue(result["ok"])
        self.assertEqual((self.source / "new.txt").read_bytes(), b"new")
        self.assertEqual((self.source / "same.txt").read_bytes(), b"changed")
        self.assertFalse((self.source / "old.txt").exists())
        self.assertEqual((Path(result["backup"]) / "old.txt").read_bytes(), b"delete me")

    def test_new_secret_and_build_outputs_are_never_applied(self):
        self.write("app.py")
        snapshot = self.create(mode="edit")
        (snapshot.work / ".env").write_bytes(b"fake secret test")
        (snapshot.work / "node_modules").mkdir()
        (snapshot.work / "node_modules/library.js").write_bytes(b"generated")
        result = self.manager.apply(snapshot.task_id, confirm=True, allow_new=True)
        self.assertTrue(result["ok"])
        self.assertIn(".env", result["excluded_work_paths"])
        self.assertFalse((self.source / ".env").exists())
        self.assertFalse((self.source / "node_modules").exists())

    def test_changed_new_file_cannot_overwrite_existing_original(self):
        self.write("app.py")
        snapshot = self.create(mode="edit")
        (snapshot.work / "new.txt").write_bytes(b"agent")
        (self.source / "new.txt").write_bytes(b"owner")
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True, allow_new=True)
        self.assertEqual((self.source / "new.txt").read_bytes(), b"owner")

    def test_working_copy_link_prevents_diff_and_apply(self):
        self.write("app.py")
        snapshot = self.create(mode="edit")
        try:
            (snapshot.work / "outside.txt").symlink_to(self.source / "app.py")
        except OSError:
            self.skipTest("Host cannot create symlinks")
        with self.assertRaises(SandboxError):
            self.manager.diff(snapshot.task_id)
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True, allow_new=True)

    def test_work_quota_is_rechecked_before_apply(self):
        self.write("app.py", b"ok")
        snapshot = self.create(mode="edit", limits=SnapshotLimits(max_file_bytes=4))
        (snapshot.work / "app.py").write_bytes(b"too large")
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True)
        self.assertEqual((self.source / "app.py").read_bytes(), b"ok")

    def test_cli_preview_create_diff_and_apply_keep_old_cli_independent(self):
        import contextlib
        import io
        self.write("README.md", b"old")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--store", str(self.store), "preview", str(self.source)]), 0)
            self.assertEqual(main(["--store", str(self.store), "create", str(self.source),
                                   "--mode", "edit", "--task-id", "cli-test"]), 0)
        self.assertIn("рабочая копия", output.getvalue())
        snapshot = self.manager.load("cli-test")
        (snapshot.work / "README.md").write_bytes(b"new")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--store", str(self.store), "diff", "cli-test"]), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--store", str(self.store), "apply", "cli-test"]), 1)
        self.assertEqual((self.source / "README.md").read_bytes(), b"old")

    def test_owner_globs_only_narrow_policy_and_persist_outside_work(self):
        self.write("src/main.py")
        self.write("src/skip.py")
        self.write("README.md")
        self.write(".env", b"fake")
        self.write("assets/image.png")
        preview = self.manager.preview(self.source, include=["src/*", ".env"], exclude=["*/skip.py"])
        self.assertEqual(set(preview["files"]), {"src/main.py"})
        self.assertIn("policy", preview["exclusion_reasons"][".env"])
        self.assertIn("profile", preview["exclusion_reasons"]["src/skip.py"])
        snapshot = self.create(mode="edit", include=["src/*", ".env"], exclude=["*/skip.py"])
        self.assertEqual(snapshot.includes, ("src/*", ".env"))
        self.assertEqual(snapshot.excludes, ("*/skip.py",))
        self.assertFalse((snapshot.work / ".env").exists())
        self.assertFalse((snapshot.work / "README.md").exists())
        (snapshot.work / "README.md").write_bytes(b"cannot widen apply")
        result = self.manager.apply(snapshot.task_id, confirm=True, allow_new=True)
        self.assertTrue(result["ok"])
        self.assertIn("README.md", result["excluded_work_paths"])
        self.assertEqual((self.source / "README.md").read_bytes(), b"source\n")

    def test_globs_reject_invalid_values_and_selected_limits_apply_after_filter(self):
        self.write("small.py", b"x")
        self.write("large.bin", b"x" * 100)
        self.assertEqual(self.manager.preview(self.source, SnapshotLimits(max_file_bytes=1),
                                              include=["*.py"])["count"], 1)
        for value in ("../*", "/etc/*", "C:/*", "a\\*", "a//b", "", "x\x00"):
            with self.subTest(value=value), self.assertRaises(SandboxError):
                self.manager.preview(self.source, include=[value])

    def test_missing_original_keeps_hash_diff_but_cannot_apply(self):
        self.write("README.md", b"old")
        snapshot = self.create(mode="edit")
        (snapshot.work / "README.md").write_bytes(b"new")
        (self.source / "README.md").unlink()
        change = self.manager.diff(snapshot.task_id)["changes"][0]
        self.assertTrue(change["conflict"])
        self.assertEqual(change["before_sha256"], hashlib.sha256(b"old").hexdigest())
        with self.assertRaises(SandboxError):
            self.manager.apply(snapshot.task_id, confirm=True)

    def test_executor_lease_is_exclusive_outside_work_and_blocks_apply(self):
        self.write("README.md")
        snapshot = self.create(mode="edit")
        other_manager = SnapshotManager(self.store)
        with self.manager.lease(snapshot.task_id):
            self.assertTrue((snapshot.directory / "executor.lease.json").exists())
            self.assertFalse((snapshot.work / "executor.lease.json").exists())
            with self.assertRaises(SandboxError):
                with other_manager.lease(snapshot.task_id):
                    self.fail("Second executor must not enter")
            with self.assertRaises(SandboxError):
                other_manager.apply(snapshot.task_id, confirm=True)
            self.assertEqual(self.manager.diff(snapshot.task_id)["changes"], [])
        self.assertFalse((snapshot.directory / "executor.lease.json").exists())
        with other_manager.lease(snapshot.task_id):
            pass

    def test_executor_lease_releases_on_exception_but_stale_marker_needs_owner(self):
        self.write("README.md")
        snapshot = self.create()
        with self.assertRaisesRegex(RuntimeError, "executor failed"):
            with self.manager.lease(snapshot.task_id):
                raise RuntimeError("executor failed")
        marker = snapshot.directory / "executor.lease.json"
        self.assertFalse(marker.exists())
        marker.write_text('{"token":"stale","pid":999999}', encoding="utf-8")
        with self.assertRaises(SandboxError):
            with self.manager.lease(snapshot.task_id):
                self.fail("No automatic stale recovery")
        self.assertTrue(marker.exists())
        with self.assertRaises(SandboxError):
            self.manager.unlock(snapshot.task_id)
        self.assertTrue(self.manager.unlock(snapshot.task_id, confirm=True)["removed"])
        self.assertFalse(self.manager.unlock(snapshot.task_id, confirm=True)["removed"])


if __name__ == "__main__":
    unittest.main()
