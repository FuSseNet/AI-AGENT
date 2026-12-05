from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_lab.sandbox import SnapshotManager


@unittest.skipUnless(find_spec("textual"), "Requires TUI extra")
class ReviewChangesTests(unittest.IsolatedAsyncioTestCase):
    def test_counts_before_preview_truncation_and_colors(self):
        from assistant_lab.tui.snapshot_changes import render_patch
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "project"
            source.mkdir()
            (source / "test.txt").write_text("old")
            manager = SnapshotManager(root / "snapshots")
            snapshot = manager.create(source, mode="edit")
            (snapshot.work / "test.txt").write_text("new\n" * 18000)
            change, = manager.diff(snapshot.task_id)["changes"]
            self.assertEqual((change["added_lines"], change["removed_lines"]), (18000, 1))
            styled = render_patch("", change["diff"])
            self.assertTrue(any(s.style == "red" and styled.plain[s.start:s.end] == "-old\n" for s in styled.spans))
            self.assertTrue(any(s.style == "green" and styled.plain[s.start:s.end] == "+new\n" for s in styled.spans))

    async def test_reconfirm_changed_work_and_block_changed_original(self):
        from textual.app import App
        from textual.widgets import Button, Checkbox
        from assistant_lab.tui.snapshot_changes import SnapshotChanges

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            original = project / "file.txt"
            original.write_text("before")
            manager = SnapshotManager(root / "snapshots")
            snapshot = manager.create(project, mode="edit")
            work = snapshot.work / original.name
            work.write_text("first")
            app = App()
            async with app.run_test(size=(110, 32)) as pilot:
                screen = SnapshotChanges(manager, snapshot.task_id)
                app.push_screen(screen)
                await pilot.pause()
                self.assertIn("+first", str(screen.query_one("#patch").content))
                work.write_text("second")
                (snapshot.work / "new.txt").write_text("new")
                await pilot.click("#apply")
                await pilot.pause()
                self.assertIn("ещё раз", str(screen.query_one("#diff-status").content))
                self.assertIn("+second", str(screen.query_one("#patch").content))
                self.assertEqual(original.read_text(), "before")
                self.assertTrue(screen.query_one("#apply", Button).disabled)
                await pilot.click("#allow-new")
                original.write_text("owner edit")
                await pilot.click("#apply")
                await pilot.pause()
                self.assertIn("Конфликт", str(screen.query_one("#diff-status").content))
                self.assertTrue(screen.query_one("#apply", Button).disabled)
                self.assertFalse(screen.query_one("#allow-new", Checkbox).value)
                self.assertEqual(original.read_text(), "owner edit")
                self.assertFalse((project / "new.txt").exists())
                original.write_text("before")
                await pilot.click("#refresh")
                await pilot.click("#allow-new")
                await pilot.click("#apply")
                await pilot.pause()
                self.assertEqual(original.read_text(), "second")
                self.assertEqual((project / "new.txt").read_text(), "new")
