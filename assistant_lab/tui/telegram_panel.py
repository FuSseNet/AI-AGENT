"""Telegram administration UI. The adapter lives in a separate optional process."""
import asyncio
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Link, Static


class TelegramControl:
    def __init__(self, env_file, owner):
        self.command = [sys.executable, "-m", "assistant_lab.channels.telegram",
                        "--env-file", str(Path(env_file).resolve()), "--owner", owner]
        self.env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    async def request(self, action, conversation):
        args = [action]
        if conversation:
            args.extend(["--conversation", conversation])
        def call():
            hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            result = subprocess.run(self.command + args, env=self.env, capture_output=True,
                                    encoding="utf-8", timeout=90, check=False, **hidden)
            if result.returncode:
                raise ValueError(result.stderr.strip() or "Telegram недоступен.")
            return json.loads(result.stdout)
        state = await asyncio.to_thread(call)
        if action == "connect" and not state["running"]:
            await asyncio.to_thread(self.start_poller)
            state["running"] = True
        return state

    def start_poller(self, *, timeout=15):
        detached = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
                    if os.name == "nt" else {"start_new_session": True})
        process = subprocess.Popen(self.command + ["poll"], env=self.env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", **detached)
        ready = Queue(maxsize=1)

        def read_output():
            # Pipe reads block on Windows too: keep them outside the waiting thread.
            # Continue draining a successful poller without retaining its output.
            with process.stdout as output:
                try:
                    ready.put(output.readline(4097).strip())
                    while output.read(4096):
                        pass
                except (OSError, ValueError):
                    if ready.empty():
                        ready.put("")

        reader = Thread(target=read_output, daemon=True, name="telegram-poller-output")
        reader.start()
        try:
            # The CLI flushes this line only after Telegram accepts setMyCommands.
            line = ready.get(timeout=timeout)
        except Empty:
            line = None
        if line is None or not line.startswith(("Polling запущен.", "Polling уже запущен.")):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            reader.join(timeout=1)
            if line is None:
                raise ValueError("Telegram не подтвердил запуск polling за отведённое время. Процесс остановлен.") from None
            raise ValueError(line if line.startswith("Telegram:") else "Не удалось запустить polling.")


class TelegramPanel(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Закрыть")]
    DEFAULT_CSS = """
    TelegramPanel { align: center middle; }
    #tg-panel { width: 68; max-width: 95%; height: auto; max-height: 95%;
                padding: 1 2; border: round $accent; background: $surface; overflow-y: auto; }
    #tg-panel Button { width: 100%; }
    #tg-status { height: auto; margin-bottom: 1; }
    """

    def __init__(self, control, owner, conversation):
        super().__init__()
        self.control = control
        self.owner = owner
        self.conversation = conversation
        self.pair_url = None
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="tg-panel"):
            yield Static(f"Telegram · {self.owner}", markup=False)
            yield Static("После привязки все новые задачи этого владельца из CLI, TUI и Telegram, "
                         "их тексты и ответы ассистента будут зеркалироваться в Telegram.",
                         id="tg-disclosure", markup=False)
            yield Static("Проверяю состояние…", id="tg-status", markup=False)
            yield Link("Открыть Telegram", id="tg-link")
            yield Link("Открыть текущий разговор", id="tg-topic")
            yield Button("Запустить / получить ссылку", id="connect")
            yield Button("Обновить состояние", id="panel")
            yield Button("Остановить polling", id="halt-poll")
            yield Button("Закрыть", id="close")

    def on_mount(self):
        self.query_one("#tg-link").display = self.query_one("#tg-topic").display = False
        self.refresh_state("panel")

    @on(Button.Pressed)
    def button(self, event):
        if event.button.id == "close":
            self.dismiss()
        elif not self.busy:
            self.refresh_state(event.button.id)

    @work
    async def refresh_state(self, action):
        self.busy = True
        status = self.query_one("#tg-status", Static)
        status.update("Проверяю состояние…" if action == "panel" else "Выполняю команду…")
        try:
            state = await self.control.request(action, self.conversation)
            self.pair_url = None if state["linked"] else state.get("pair_url", self.pair_url)
            running = "Останавливается" if state["stopping"] else "Запущен" if state["running"] else "Остановлен"
            hint = "Владелец привязан." if state["linked"] else "Откройте ссылку и нажмите Start. Ссылка действует 10 минут."
            status.update(f"{running}. {hint}" if state["linked"] or self.pair_url else
                          f"{running}. Нажмите «Запустить / получить ссылку», чтобы привязать владельца.")
            link = self.query_one("#tg-link", Link)
            link.url = self.pair_url or state["url"]
            link.text = link.url
            link.display = bool(self.pair_url or state["linked"])
            topic = self.query_one("#tg-topic", Link)
            topic.display = bool(state["topic"])
            if state["topic"]:
                topic.url = state["topic"]
            self.query_one("#halt-poll", Button).disabled = not state["running"] or state["stopping"]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            status.update(str(error))
        finally:
            self.busy = False
