"""Desktop OAuth controls; credentials never pass through the chat composer."""
from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event, Lock

from textual import on, work
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Static

from ..config import load_env


_MESSAGES = {
    "calendar_disabled": "Подключение пока выключено в профиле приложения.",
    "calendar_not_configured": "Сначала подготовьте OAuth-клиент Google Calendar.",
    "calendar_dependencies_missing": "Установите зависимости Google Calendar по инструкции настройки.",
    "calendar_connection_required": "Google Calendar ещё не подключён или требует повторного входа.",
    "calendar_auth_unavailable": "Google сейчас недоступен. Попробуйте подключиться позднее.",
    "calendar_connection_changed": "Состояние подключения изменилось. Обновите панель перед повтором.",
    "calendar_auth_canceled": "Подключение отменено.",
    "calendar_auth_timeout": "Время ожидания входа истекло. Можно начать подключение заново.",
    "calendar_auth_declined": "Доступ к календарю не предоставлен.",
    "calendar_browser_unavailable": "Не удалось открыть браузер на этом компьютере.",
    "calendar_auth_invalid_response": "Не удалось подтвердить ответ Google. Начните подключение заново.",
    "calendar_connection_busy": "Предыдущее подключение ещё завершается. Подождите и обновите состояние.",
}


def _failure(error: object) -> dict:
    code = getattr(error, "code", "calendar_auth_unavailable")
    return {"configured": False, "connected": False,
            "error": code if code in _MESSAGES else "calendar_auth_unavailable"}


class GoogleCalendarControl:
    """One desktop connection attempt per TUI, including across closed panels."""

    def __init__(self, store, owner, env_file):
        self.store, self.owner = store, owner
        self.env_file = Path(env_file).absolute()
        self.root = (self.env_file.parent.parent if self.env_file.parent.name == "deploy"
                     else Path(__file__).resolve().parents[2])
        self._lock = Lock()
        self._active_event: Event | None = None

    @property
    def is_connecting(self) -> bool:
        with self._lock:
            return self._active_event is not None

    def _connection(self):
        # Optional OAuth dependencies remain lazy, so ordinary TUI works without them.
        from ..google_calendar_auth import GoogleCalendarConfig, GoogleCalendarConnection
        config = GoogleCalendarConfig.from_values(self.root, load_env(self.env_file))
        return GoogleCalendarConnection(self.store, self.owner, config), config

    def status(self) -> dict:
        try:
            connection, config = self._connection()
            result = connection.status()
            return {**result, "client_file": str(config.client_file)}
        except ModuleNotFoundError:
            return {"configured": False, "connected": False, "error": "calendar_dependencies_missing"}
        except Exception as error:
            return _failure(error)

    def connect(self, *, cancel_event: Event, timeout_seconds: int = 180) -> dict:
        with self._lock:
            if self._active_event is not None:
                return {"configured": True, "connected": False, "error": "calendar_connection_busy"}
            self._active_event = cancel_event
        try:
            if cancel_event.is_set():
                return {"configured": True, "connected": False, "error": "calendar_auth_canceled"}
            connection, _ = self._connection()
            return connection.connect(cancel_event=cancel_event, timeout_seconds=timeout_seconds)
        except ModuleNotFoundError:
            return {"configured": False, "connected": False, "error": "calendar_dependencies_missing"}
        except Exception as error:
            return _failure(error)
        finally:
            with self._lock:
                self._active_event = None

    def disconnect(self) -> dict:
        try:
            connection, _ = self._connection()
            return connection.disconnect()
        except ModuleNotFoundError:
            return {"error": "calendar_dependencies_missing"}
        except Exception as error:
            return _failure(error)


class GoogleCalendarPanel(ModalScreen):
    BINDINGS = [("escape", "close_panel", "Закрыть")]
    DEFAULT_CSS = """
    GoogleCalendarPanel { align: center middle; }
    #google-calendar-panel { width: 76; max-width: 95%; height: auto; max-height: 95%;
                             padding: 1 2; border: round $accent; background: $surface; }
    #google-calendar-panel Button { width: 100%; }
    #google-calendar-status, #google-calendar-setup { height: auto; margin: 1 0; }
    #google-calendar-confirm { height: auto; }
    """

    def __init__(self, control):
        super().__init__()
        self.control = control
        self.busy = False
        self.state = {"configured": False, "connected": False}
        self._cancel_event: Event | None = None
        self._closed = False

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="google-calendar-panel"):
            yield Static("Google Calendar · основной календарь", markup=False)
            yield Static("Вход откроется в обычном браузере на этом компьютере. "
                         "Подтвердите доступ на странице Google и вернитесь в TUI. "
                         "Копировать токены в чат не нужно.", markup=False)
            yield Static("Проверяю состояние…", id="google-calendar-status", markup=False)
            yield Static("", id="google-calendar-setup", markup=False)
            yield Button("Подключить Google Calendar", id="google-calendar-connect", disabled=True)
            yield Button("Отменить ожидание входа", id="google-calendar-cancel", disabled=True)
            yield Button("Обновить состояние", id="google-calendar-refresh")
            yield Checkbox("Подтверждаю отключение доступа Google Calendar для этого владельца",
                           id="google-calendar-confirm")
            yield Button("Отключить Google Calendar", id="google-calendar-disconnect", disabled=True)
            yield Button("Закрыть", id="google-calendar-close")

    def on_mount(self):
        self.operation("status")

    def on_unmount(self):
        self._closed = True
        if self._cancel_event is not None:
            self._cancel_event.set()

    def action_close_panel(self):
        if self._cancel_event is not None:
            self._cancel_event.set()
        self.dismiss()

    def _available(self):
        return not self._closed and self.is_attached

    def _buttons(self):
        if not self._available():
            return
        pending = self.control.is_connecting
        self.query_one("#google-calendar-connect", Button).disabled = (
            self.busy or pending or not self.state.get("configured"))
        self.query_one("#google-calendar-cancel", Button).disabled = not (
            self._cancel_event is not None and not self._cancel_event.is_set() and (self.busy or pending))
        self.query_one("#google-calendar-refresh", Button).disabled = self.busy
        confirmed = self.query_one("#google-calendar-confirm", Checkbox).value
        self.query_one("#google-calendar-confirm", Checkbox).disabled = self.busy or pending
        self.query_one("#google-calendar-disconnect", Button).disabled = (
            self.busy or pending or not self.state.get("connected") or not confirmed)
        self.query_one("#google-calendar-connect", Button).label = (
            "Переподключить Google Calendar" if self.state.get("connected") else "Подключить Google Calendar")

    def _show(self, state: dict, notice: str = ""):
        self.state = state
        if not self._available():
            return
        code = state.get("error")
        text = ("Основной календарь подключён. Можно работать с событиями через обычный чат."
                if state.get("connected") else _MESSAGES.get(code, "Google Calendar не подключён."))
        if self.control.is_connecting:
            text = "Предыдущее подключение ещё завершается. Подождите и обновите состояние."
        self.query_one("#google-calendar-status", Static).update(notice or text)
        setup = self.query_one("#google-calendar-setup", Static)
        setup.display = not state.get("configured", False)
        path = state.get("client_file", "deploy/google-calendar.client.json")
        setup.update("Сначала выполните настройку OAuth Desktop app по docs/GOOGLE_CALENDAR.md.\n"
                     "Команда: python scripts/configure_google_calendar.py --client-file ПУТЬ_К_JSON\n"
                     "Файл клиента: " + path + "\nПосле настройки нажмите «Обновить состояние».")
        self._buttons()

    @on(Checkbox.Changed, "#google-calendar-confirm")
    def confirmation_changed(self):
        self._buttons()

    @on(Button.Pressed)
    def button(self, event):
        action = event.button.id
        if action == "google-calendar-close":
            self.action_close_panel()
        elif action == "google-calendar-cancel":
            if self._cancel_event is not None:
                self._cancel_event.set()
                self.query_one("#google-calendar-status", Static).update("Останавливаю ожидание входа…")
                self._buttons()
        elif not self.busy:
            if action == "google-calendar-connect":
                self._cancel_event = Event()
                self.operation("connect")
            elif action == "google-calendar-refresh":
                self.operation("status")
            elif action == "google-calendar-disconnect" and self.query_one("#google-calendar-confirm", Checkbox).value:
                self.operation("disconnect")

    @work
    async def operation(self, action: str):
        if self.busy:
            return
        self.busy = True
        self._buttons()
        if self._available():
            self.query_one("#google-calendar-status", Static).update(
                "Завершите вход в браузере на этом компьютере. Ожидание — до трёх минут."
                if action == "connect" else "Проверяю состояние…")
        try:
            if action == "connect":
                result = await asyncio.to_thread(self.control.connect, cancel_event=self._cancel_event,
                                                 timeout_seconds=180)
                if self._available():
                    # Preserve configured state after a canceled or failed attempt.
                    latest = await asyncio.to_thread(self.control.status)
                    if self._available():
                        code = result.get("error")
                        self._show(latest, _MESSAGES.get(code, "") if code else "")
            elif action == "disconnect":
                result = await asyncio.to_thread(self.control.disconnect)
                if self._available():
                    latest = await asyncio.to_thread(self.control.status)
                    if self._available():
                        self.query_one("#google-calendar-confirm", Checkbox).value = False
                        if result.get("disconnected"):
                            notice = ("Доступ отключён. Разрешение Google отозвано."
                                      if result.get("revoked") else
                                      "Локальный доступ отключён. Отзыв разрешения Google не подтверждён; "
                                      "его можно отозвать в настройках аккаунта Google.")
                        else:
                            notice = _MESSAGES.get(result.get("error"), "Не удалось отключить календарь.")
                        self._show(latest, notice)
            else:
                state = await asyncio.to_thread(self.control.status)
                if self._available():
                    self._show(state)
        except Exception:
            if self._available():
                self.query_one("#google-calendar-status", Static).update("Не удалось получить состояние календаря.")
        finally:
            self.busy = False
            self._buttons()
