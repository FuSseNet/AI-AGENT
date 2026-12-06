"""Keyboard integration test for the optional Textual frontend."""
import importlib.util
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore


@unittest.skipUnless(importlib.util.find_spec("textual"), "Requires the TUI extra")
class ReminderInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_keyboard_and_paste_reject_impossible_dates(self):
        from textual.app import App
        from assistant_lab.tui.reminder_panel import ReminderDateInput

        app = App()
        async with app.run_test() as pilot:
            field = ReminderDateInput()
            await app.screen.mount(field)
            field.focus()
            await pilot.press("1", "2")
            before = field.value, field.cursor_position
            await pilot.press("3")
            self.assertEqual((field.value, field.cursor_position), before)
            self.assertIn("12-MM-YY HH:MM", field.render_line(0).text)
            for invalid in ("31-04-26 12:00", "29-02-27 12:00", "01-01-26 24:00", "01-01-26 23:60"):
                field.replace(invalid, 0, len(field.mask))
                self.assertEqual((field.value, field.cursor_position), before)
            field.replace("2902282359", 0, len(field.mask))
            self.assertEqual(field.value, "29-02-28 23:59")
            await pilot.press("backspace", "8")
            self.assertEqual(field.value, "29-02-28 23:58")


@unittest.skipUnless(importlib.util.find_spec("textual"), "Requires the TUI extra")
class ChatRenderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_file_and_card_selection(self):
        from textual.app import App
        from rich.color import Color
        from assistant_lab.skills import SkillRegistry
        from assistant_lab.tui.chat_pane import ChatPane, Transcript
        from assistant_lab.tui.composer import SkillSource, Suggestion

        pane = ChatPane(SkillSource(SkillRegistry()))
        app = App()
        async with app.run_test() as pilot:
            await app.screen.mount(pane)
            path = "/work/spec file.md"
            pane.files.files = [Suggestion(path, "Проект")]
            pane.field.focus()
            await pilot.press("@", "s", "tab")
            self.assertEqual(pane.field.value, "@" + path + " ")

            def green_text(strip):
                return "".join(s.text for s in strip if s.style and s.style.color == Color.parse("bright_green"))

            self.assertEqual(green_text(pane.field.render_line(0)), "@" + path)
            await pilot.press("o", "k")
            self.assertEqual(green_text(pane.field.render_line(0)), "@" + path)
            pane.append_messages([
                {"role": "user", "content": "See @" + path},
                {"role": "assistant", "content": "```python\nprint(123)\n```"},
            ])
            await pilot.pause()
            log = pane.query_one(Transcript)
            for token in ("@" + path, "print"):
                row = next(i for i, line in enumerate(log.lines) if token in line.text)
                x = log.lines[row].text.index(token)
                before = log.render_line(row).crop(x, x + len(token))
                if token.startswith("@"):
                    self.assertEqual(green_text(before), token)
                await pilot.mouse_down(log, offset=(x, row))
                await pilot.hover(log, offset=(x + len(token), row))
                await pilot.mouse_up(log, offset=(x + len(token), row))
                self.assertEqual(app.screen.get_selected_text(), token)
                after = log.render_line(row).crop(x, x + len(token))
                self.assertNotEqual(list(before)[0].style.bgcolor, list(after)[0].style.bgcolor)
                await pilot.press("ctrl+c")
                self.assertEqual(app.clipboard, token)


@unittest.skipUnless(importlib.util.find_spec("textual"), "Requires the TUI extra")
class MessageParserTests(unittest.TestCase):
    def test_attachment_with_spaces_is_highlighted_in_full(self):
        from assistant_lab.tui.composer import CommandHighlight, FileSource, Suggestion
        from assistant_lab.skills import SkillRegistry
        from assistant_lab.tui.composer import SkillSource
        files = FileSource()
        files.files = [Suggestion("/work/Тест файл.md", "Проект")]
        text = CommandHighlight(SkillSource(SkillRegistry()), files=files)("Прочитай @/work/Тест файл.md сейчас")
        self.assertEqual([text.plain[s.start:s.end] for s in text.spans], ["@/work/Тест файл.md"])

    def test_fences_keep_order_language_and_literal_content(self):
        from assistant_lab.tui.blocks import CodeBlock, MarkdownBlock
        from assistant_lab.tui.parser import parse_message

        source = "До\n\n````python\ns = '```'\n````\n\nПосле\n\n~~~diff\n-old\n+new"
        blocks = parse_message(source)
        self.assertEqual([type(b) for b in blocks], [MarkdownBlock, CodeBlock, MarkdownBlock, CodeBlock])
        self.assertEqual(blocks[1], CodeBlock("s = '```'\n", "python"))
        self.assertEqual(blocks[3].language, "diff")
        self.assertIn("+new", blocks[3].source)

    def test_nested_fence_stays_inside_quote(self):
        from assistant_lab.tui.blocks import MarkdownBlock
        from assistant_lab.tui.parser import parse_message

        blocks = parse_message("> ```python\n> x = 1\n> ```")
        self.assertEqual(len(blocks), 1)
        self.assertIsInstance(blocks[0], MarkdownBlock)


@unittest.skipUnless(importlib.util.find_spec("textual") and os.getenv("ASSISTANT_TEST_DATABASE_URL"),
                     "Requires TUI extra and disposable PostgreSQL")
class ChatInterfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_choose_snapshot_submit_and_detach(self):
        from assistant_lab.sandbox import SnapshotManager
        from assistant_lab.tui.app import ChatApp

        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = "tui-test-" + str(uuid4())
        self.addCleanup(self.clean, store, owner)
        service = AssistantService(store)
        app = ChatApp(service, owner)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "project").mkdir()
            app.snapshot_manager = SnapshotManager(root / "snapshots")
            app.snapshot_manager.create(root / "project", task_id="demo", mode="edit")
            async with app.run_test() as pilot:
                await pilot.press("ctrl+n", "ctrl+p", *"sandbox")
                await pilot.pause(0.4)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("down", "enter")
                await pilot.pause()
                self.assertIn("demo · edit", str(app.query_one("#snapshot").content))
                await pilot.press("h", "i", "enter")
                task = service.list_tasks(owner)[0]
                self.assertEqual(task.metadata["kind"], "sandbox")
                self.assertEqual(task.metadata["snapshot_id"], "demo")
                app.action_snapshot()
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertFalse(app.query_one("#snapshot").display)

    async def test_send_switch_and_preserve_draft(self):
        from assistant_lab.tui.composer import ChatInput
        from textual.widgets import Input, RichLog
        from assistant_lab.tui.app import ChatApp

        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = "tui-test-" + str(uuid4())
        self.addCleanup(self.clean, store, owner)
        project_dir = TemporaryDirectory(prefix="tui-approved-project-")
        self.addCleanup(project_dir.cleanup)
        project = Path(project_dir.name)
        (project / "README.md").write_text("Approved synthetic project\n", encoding="utf-8")
        service = AssistantService(store)
        app = ChatApp(service, owner, project=project)
        async with app.run_test() as pilot:
            self.assertTrue(app.query_one("#welcome").display)
            app.telegram.request = AsyncMock(return_value={"linked": False, "running": False,
                "stopping": False, "url": "https://t.me/demo_bot", "topic": None})
            await pilot.press("ctrl+p", *"Telegram")
            await pilot.pause(0.4)
            await pilot.press("enter")
            await pilot.pause()
            app.telegram.request.assert_awaited_with("panel", None)
            app.telegram.request.return_value.update(running=True, pair_url="https://t.me/demo_bot?start=demo")
            await pilot.click("#connect")
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#tg-link").url, app.telegram.request.return_value["pair_url"])
            await pilot.press("escape")
            self.assertEqual(app.sidebar.region.width, 16)
            self.assertEqual(app.welcome.region.width, 64)
            await pilot.press("ctrl+n")
            self.assertEqual(app.sidebar.region.width, 16)
            self.assertEqual(app.chat.region.width, 64)
            first = app.current
            self.assertIsNotNone(first)
            self.assertEqual(app.sidebar.labels[first], first)
            await pilot.press("slash")
            suggestions = app.query_one("#suggestions")
            self.assertTrue(suggestions.display)
            self.assertEqual(suggestions.option_count, 3)
            await pilot.press("r")
            self.assertEqual(suggestions.option_count, 1)
            await pilot.press("tab")
            self.assertEqual(app.query_one("#message", ChatInput).value, "/review ")
            await pilot.press("h", "i", "enter")
            submitted = service.list_tasks(owner)[0]
            self.assertEqual(submitted.goal, "/review hi")
            self.assertEqual(submitted.metadata["skill"], "project-review")
            self.assertEqual(submitted.metadata["project"], str(project))
            await app.sync_view()
            self.assertIn("В очереди", str(app.query_one("#status").content))
            task = store.claim_task(owner)
            await app.sync_view()
            self.assertIn("Маяк готовит ответ", str(app.query_one("#status").content))
            store.append_message(owner, first, "user", task.goal)
            store.finish_task(owner, task.id, "completed", {"text":"ok"}, assistant_text="ok")
            await app.sync_view()
            self.assertEqual(app.cursor, 2)
            self.assertEqual(app.sidebar.labels[first], "/review hi")
            self.assertGreaterEqual(len(app.query_one(RichLog).lines), 2)
            for width, sidebar_width in ((120, 24), (60, 14), (80, 16)):
                await pilot.resize_terminal(width, 24)
                await pilot.pause()
                self.assertEqual(app.sidebar.region.width, sidebar_width)
                self.assertEqual(app.chat.region.width, width - sidebar_width)
                self.assertEqual(app.query_one(RichLog).max_scroll_x, 0)
            await pilot.press("ctrl+p", *"переименовать")
            await pilot.pause(0.4)
            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(app.query_one("#name").has_focus)
            await pilot.press("a", "enter")
            self.assertEqual(app.sidebar.labels[first], "a")
            await pilot.press("d", "ctrl+n")
            self.assertNotEqual(app.current, first)
            await pilot.press("ctrl+l")
            self.assertTrue(app.query_one("#welcome").display)
            await pilot.press("end", "enter")
            self.assertEqual(app.current, first)
            self.assertEqual(app.query_one("#message", ChatInput).value, "d")

        async with ChatApp(service, owner, mock=True).run_test() as pilot:
            await pilot.press("ctrl+n", "h", "i", "shift+enter", "2", "ctrl+j", "3")
            self.assertEqual(pilot.app.chat.field.value, "hi\n2\n3")
            await pilot.press("enter")
            cid = pilot.app.current
            async with asyncio.timeout(10):
                while len(service.history(owner, cid)) < 2:
                    await asyncio.sleep(0.2)
            self.assertIn("без LLM", service.history(owner, cid)[1]["content"])
            await pilot.app.sync_view()
            lines = pilot.app.query_one(RichLog).lines
            rendered = "\n".join(line.text for line in lines)
            self.assertIn("def flash(count: int)", rendered)
            self.assertNotIn("```", rendered)
            definition = next(line for line in lines if "def flash" in line.text)
            self.assertGreater(len({s.style.color for s in definition if s.style and s.style.color}), 1)

    @staticmethod
    def clean(store, owner):
        with store.connection() as conn:
            for table in ("messages", "runs", "tasks", "conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (owner,))
