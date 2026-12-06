"""Frontend permission and process tests without PostgreSQL or Telegram calls."""
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


HAS_TUI = bool(importlib.util.find_spec("textual"))


@unittest.skipUnless(HAS_TUI, "Requires the TUI extra")
class ProjectAccessTests(unittest.IsolatedAsyncioTestCase):
    def app(self, project=None):
        from assistant_lab.tui.app import ChatApp
        service = Mock()
        app = ChatApp(service, "test-owner", project=project)
        app.current = "test-chat"
        app.notices = Mock()
        app.chat.show_queued = Mock()
        return app, service

    async def test_no_project_allows_chat_but_rejects_skill_without_cwd_grant(self):
        app, service = self.app()
        event = SimpleNamespace(value="/review explain", input=SimpleNamespace(value="/review explain"))
        await app.send_message(event)
        service.submit.assert_not_called()
        self.assertIn("--project", app.notices.info.call_args.args[0])
        self.assertEqual(event.input.value, "/review explain")
        self.assertIsNone(app.project)

        event = SimpleNamespace(value="hello", input=SimpleNamespace(value="hello"))
        await app.send_message(event)
        service.submit.assert_called_once_with("test-owner", "test-chat", "hello",
                                                {"kind": "chat", "source": "tui"})
        # This isolated instance is not mounted: submitting must not render widgets.
        self.assertEqual(event.input.value, "hello")

    async def test_composer_copies_and_pastes_system_text(self):
        app, service = self.app()
        app.current = None
        service.list_conversations.return_value = []
        async with app.run_test() as pilot:
            app.system_clipboard = Mock()
            app.select_chat("test-chat")
            field = app.chat.field
            field.value = "текст"
            await pilot.press("shift+home", "ctrl+c")
            app.system_clipboard.copy.assert_called_once_with("текст")
            self.assertEqual(field.selected_text, "текст")
            app.system_clipboard.paste.return_value = ""
            await pilot.press("ctrl+v")
            self.assertEqual(field.selected_text, "текст")
            app.system_clipboard.paste.return_value = "из браузера\r\nвторая строка"
            await pilot.press("ctrl+v")
            self.assertEqual(field.value, "из браузера\nвторая строка")
            service.submit.assert_not_called()

    async def test_explicit_project_is_validated_and_submitted(self):
        with TemporaryDirectory(prefix="tui-approved-") as temporary:
            project = Path(temporary)
            app, service = self.app(project)
            event = SimpleNamespace(value="/review explain", input=SimpleNamespace(value="/review explain"))
            await app.send_message(event)
            service.submit.assert_called_once_with("test-owner", "test-chat", "/review explain",
                {"kind": "skill", "skill": "project-review", "project": str(project), "source": "tui"})
            self.assertEqual(app.sidebar.project, project)

    async def test_nonexistent_project_rejected_before_ui_or_database(self):
        from assistant_lab.tui.__main__ import main
        from assistant_lab.workflows import WorkflowError
        with TemporaryDirectory(prefix="tui-root-") as temporary:
            missing = Path(temporary) / "missing"
            with self.assertRaises(WorkflowError):
                self.app(missing)
            with patch("assistant_lab.tui.__main__.PostgresStore") as store, patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main(["--project", str(missing)]), 2)
                store.assert_not_called()

    async def test_sidebar_displays_project_scope_without_current_directory(self):
        from assistant_lab.tui.sidebar import SidebarInfo
        self.assertIn("не выбран", SidebarInfo().project_info())
        self.assertNotIn(str(Path.cwd()), SidebarInfo().project_info())
        with TemporaryDirectory(prefix="tui-visible-") as temporary:
            info = SidebarInfo(Path(temporary))
            self.assertIn(temporary, info.project_info())
            info.show_chat({"tokens": 42, "unknown": 0})
            self.assertIn(temporary, str(info.content))

    async def test_panel_discloses_owner_wide_mirroring_before_connect(self):
        from assistant_lab.tui.telegram_panel import TelegramPanel
        app, service = self.app()
        app.current = None
        service.list_conversations.return_value = []
        control = Mock()
        control.request = AsyncMock(return_value={"linked": False, "running": False,
            "stopping": False, "url": "https://t.me/demo_bot", "topic": None})
        async with app.run_test() as pilot:
            self.assertIn("не выбран", str(app.query_one("#info").content))
            app.push_screen(TelegramPanel(control, "test-owner", None))
            await pilot.pause()
            disclosure = str(app.screen.query_one("#tg-disclosure").content)
            for text in ("все новые задачи этого владельца", "CLI", "TUI", "ответы ассистента", "Telegram"):
                self.assertIn(text, disclosure)
            control.request.assert_awaited_once_with("panel", None)

    async def test_database_refresh_completing_after_shutdown_does_not_render(self):
        import asyncio
        app, service = self.app()
        app.current = None
        service.list_conversations.return_value = []
        started, release = Event(), Event()
        pending = None
        def delayed_rows(owner):
            started.set()
            release.wait(5)
            return []
        try:
            async with app.run_test():
                service.list_conversations.side_effect = delayed_rows
                app.sidebar.show_conversations = Mock()
                pending = asyncio.create_task(app.sync_view())
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
            # The DB response arrives after the sidebar has been unmounted.
            release.set()
            await asyncio.wait_for(pending, 2)
            app.sidebar.show_conversations.assert_not_called()
            self.assertIsNone(app._sync_timer)
        finally:
            release.set()
            if pending is not None:
                await asyncio.wait_for(pending, 2)


@unittest.skipUnless(HAS_TUI, "Requires the TUI extra")
class PollerStartupTests(unittest.TestCase):
    def control(self):
        from assistant_lab.tui.telegram_panel import TelegramControl
        return TelegramControl("unused.env", "test-owner")

    def test_stalled_pipe_times_out_and_terminates_process(self):
        class Output:
            def __init__(self):
                self.stopped = Event()
                self.closed = False
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.closed = True
            def readline(self, limit):
                self.stopped.wait(5)
                return ""
            def read(self, limit):
                return ""

        output = Output()
        process = Mock(stdout=output)
        process.poll.return_value = None
        process.terminate.side_effect = lambda: output.stopped.set()
        with patch("assistant_lab.tui.telegram_panel.subprocess.Popen", return_value=process) as popen:
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, "отведённое время"):
                self.control().start_poller(timeout=0.05)
            self.assertLess(time.monotonic() - started, 2)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=3)
        self.assertTrue(output.closed)
        if os.name == "nt":
            self.assertTrue(popen.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
        else:
            self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_real_blocked_child_is_stopped_without_telegram(self):
        control = self.control()
        control.command = [sys.executable, "-c", "import time; time.sleep(60)"]
        processes = []
        original_popen = subprocess.Popen
        def capture(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            processes.append(process)
            return process
        with patch("assistant_lab.tui.telegram_panel.subprocess.Popen", side_effect=capture):
            with self.assertRaisesRegex(ValueError, "Процесс остановлен"):
                control.start_poller(timeout=0.1)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())

    def test_failed_start_kills_child_if_terminate_does_not_finish(self):
        stopped = Event()
        class Output:
            closed = False
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.closed = True
            def readline(self, limit):
                stopped.wait(5)
                return ""
            def read(self, limit):
                return ""
        output = Output()
        process = Mock(stdout=output)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("fake-poller", 3), 0]
        process.kill.side_effect = stopped.set
        with patch("assistant_lab.tui.telegram_panel.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(ValueError, "Процесс остановлен"):
                self.control().start_poller(timeout=0.05)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_count, 2)
        self.assertTrue(output.closed)

    def test_startup_error_also_cleans_up_own_child(self):
        process = Mock(stdout=io.StringIO("Telegram: Тестовый отказ.\n"))
        process.poll.return_value = None
        with patch("assistant_lab.tui.telegram_panel.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(ValueError, "Тестовый отказ"):
                self.control().start_poller(timeout=1)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=3)

    def test_ready_child_stays_running_and_output_pipe_is_drained(self):
        control = self.control()
        control.command = [sys.executable, "-c",
            "import time; print('Polling запущен.', flush=True); time.sleep(60)"]
        processes = []
        original_popen = subprocess.Popen
        def capture(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            processes.append(process)
            return process
        try:
            with patch("assistant_lab.tui.telegram_panel.subprocess.Popen", side_effect=capture):
                control.start_poller(timeout=5)
            self.assertIsNone(processes[0].poll())
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=3)

if __name__ == "__main__":
    unittest.main()
