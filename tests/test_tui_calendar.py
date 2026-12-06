"""Headless calendar controls: no Google, model, database or browser calls."""
import asyncio
import importlib.util
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


class FakeCalendarControl:
    def __init__(self, *, configured=True):
        self.configured = configured
        self.connected = False
        self.is_connecting = False
        self.started, self.release, self.finished = Event(), Event(), Event()
        self.cancel_event = None
        self.connect_calls = self.disconnect_calls = 0

    def status(self):
        return {"configured": self.configured, "connected": self.connected,
                "calendar_id": "primary", "client_file": "PRIVATE/client.json",
                "error": None if self.configured else "calendar_not_configured"}

    def connect(self, *, cancel_event, timeout_seconds):
        self.connect_calls += 1
        self.cancel_event = cancel_event
        self.is_connecting = True
        self.started.set()
        try:
            while not self.release.wait(0.01):
                if cancel_event.is_set():
                    return {"error": "calendar_auth_canceled"}
            self.connected = not cancel_event.is_set()
            return self.status()
        finally:
            self.is_connecting = False
            self.finished.set()

    def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False
        return {"disconnected": True, "revoked": True}


@unittest.skipUnless(importlib.util.find_spec("textual"), "Requires TUI extra")
class GoogleCalendarPanelTests(unittest.IsolatedAsyncioTestCase):
    async def press_button(self, pilot, screen, selector):
        screen.query_one(selector).focus()
        await pilot.press("enter")
        await pilot.pause()

    async def test_global_palette_opens_without_chat_and_shows_setup_without_token_field(self):
        from assistant_lab.tui.app import ChatApp
        from assistant_lab.tui.google_calendar_panel import GoogleCalendarPanel
        from textual.widgets import Input, Static

        service = SimpleNamespace(store=Mock(), list_conversations=Mock(return_value=[]))
        app = ChatApp(service, "fixture-owner")
        app.google_calendar = FakeCalendarControl(configured=False)
        async with app.run_test(size=(100, 50)) as pilot:
            self.assertIsNone(app.current)
            await pilot.press("ctrl+p", *"Google")
            await pilot.pause(0.25)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, GoogleCalendarPanel)
            self.assertEqual(len(app.screen.query(Input)), 0)
            setup = str(app.screen.query_one("#google-calendar-setup", Static).content)
            self.assertIn("PRIVATE/client.json", setup)
            self.assertIn("configure_google_calendar.py", setup)
            self.assertTrue(app.screen.query_one("#google-calendar-connect").disabled)

    async def test_connect_runs_in_background_and_success_updates_panel(self):
        from assistant_lab.tui.google_calendar_panel import GoogleCalendarPanel
        from textual.app import App
        from textual.widgets import Static

        control = FakeCalendarControl()
        app = App()
        async with app.run_test(size=(100, 50)) as pilot:
            panel = GoogleCalendarPanel(control)
            app.push_screen(panel)
            await pilot.pause()
            await self.press_button(pilot, panel, "#google-calendar-connect")
            self.assertTrue(await asyncio.to_thread(control.started.wait, 1))
            self.assertTrue(panel.query_one("#google-calendar-connect").disabled)
            self.assertFalse(panel.query_one("#google-calendar-cancel").disabled)
            self.assertIn("браузере", str(panel.query_one("#google-calendar-status", Static).content))
            control.release.set()
            self.assertTrue(await asyncio.to_thread(control.finished.wait, 1))
            await pilot.pause()
            self.assertIn("подключён", str(panel.query_one("#google-calendar-status", Static).content))
            self.assertEqual(control.connect_calls, 1)

    async def test_close_cancels_pending_connect_and_late_result_does_not_update_unmounted_widgets(self):
        from assistant_lab.tui.google_calendar_panel import GoogleCalendarPanel
        from textual.app import App

        control = FakeCalendarControl()
        app = App()
        async with app.run_test(size=(100, 50)) as pilot:
            panel = GoogleCalendarPanel(control)
            app.push_screen(panel)
            await pilot.pause()
            await self.press_button(pilot, panel, "#google-calendar-connect")
            self.assertTrue(await asyncio.to_thread(control.started.wait, 1))
            await pilot.press("escape")
            self.assertTrue(await asyncio.to_thread(control.finished.wait, 1))
            await pilot.pause()
            self.assertTrue(control.cancel_event.is_set())
            self.assertFalse(control.connected)
            self.assertFalse(panel.is_attached)

    async def test_disconnect_requires_explicit_checkbox(self):
        from assistant_lab.tui.google_calendar_panel import GoogleCalendarPanel
        from textual.app import App
        from textual.widgets import Checkbox, Static

        control = FakeCalendarControl()
        control.connected = True
        app = App()
        async with app.run_test(size=(100, 50)) as pilot:
            panel = GoogleCalendarPanel(control)
            app.push_screen(panel)
            await pilot.pause()
            self.assertTrue(panel.query_one("#google-calendar-disconnect").disabled)
            self.assertEqual(control.disconnect_calls, 0)
            panel.query_one("#google-calendar-confirm", Checkbox).value = True
            await pilot.pause()
            self.assertFalse(panel.query_one("#google-calendar-disconnect").disabled)
            await self.press_button(pilot, panel, "#google-calendar-disconnect")
            self.assertEqual(control.disconnect_calls, 1)
            self.assertFalse(control.connected)
            self.assertIn("отозвано", str(panel.query_one("#google-calendar-status", Static).content))


if __name__ == "__main__":
    unittest.main()
