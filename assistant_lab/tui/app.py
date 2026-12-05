import asyncio
from pathlib import Path

from textual import on
from textual.app import App, ComposeResult, SystemCommand
from textual.containers import Horizontal
from textual.widgets import Footer, Input, OptionList

from ..storage import StorageError
from ..skills import SkillRegistry
from ..workflows import validate_project_roots
from .composer import SkillSource
from .sidebar import Sidebar
from .welcome import Beacon
from .chat_pane import ChatPane
from .notifications import TextualNotices
from .mock import mock_loop
from .telegram_panel import TelegramControl, TelegramPanel
from .snapshot_picker import SnapshotPicker
from ..sandbox import SnapshotManager
from ..workspace_cli import DEFAULT_STORE


class ChatApp(App):
    TITLE = "Чаты агента"
    BINDINGS = [("ctrl+n", "new_chat", "Новый чат"), ("ctrl+l", "chats", "Разговоры"),
                ("ctrl+q", "quit", "Выход")]

    def __init__(self, service, owner, *, mock=False, env_file=Path("deploy/assistant.env"), project=None):
        super().__init__()
        self.service = service
        self.owner = owner
        self.mock = mock
        self.project = validate_project_roots([project])[0] if project is not None else None
        self.telegram = TelegramControl(env_file, owner)
        self.skill_source = SkillSource(SkillRegistry())
        self.sidebar = Sidebar(self.project)
        self.chat = ChatPane(self.skill_source)
        self.welcome = Beacon(id="welcome")
        self.notices = TextualNotices(self.notify)
        self.current = None
        self.cursor = 0
        self.drafts = {}
        self.snapshots = {}
        self.snapshot_manager = SnapshotManager(DEFAULT_STORE)
        self.sync_lock = asyncio.Lock()
        self._sync_timer = None
        self._view_stopped = False

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield self.sidebar
            yield self.welcome
            yield self.chat
        yield Footer()

    async def on_mount(self):
        self.sidebar.finish_rename()
        self.chat.display = False
        await self.sync_view()
        if not self._view_available():
            return
        self._sync_timer = self.set_interval(1, self.sync_view)
        if self.mock:
            self.run_worker(mock_loop(self.service, self.owner, self.notices), exit_on_error=False)
        self.sidebar.focus_list()

    def on_unmount(self):
        self._view_stopped = True
        if self._sync_timer is not None:
            self._sync_timer.stop()
            self._sync_timer = None

    def _view_available(self):
        # Textual marks the app stopped before dismantling its child widgets.
        # A to_thread database call may complete during that teardown.
        return (not self._view_stopped and self.is_running
                and self.sidebar.is_attached and self.chat.is_attached)

    def select_chat(self, cid):
        field = self.chat.field
        self.welcome.display = False
        self.chat.display = True
        self.sidebar.finish_rename()
        if cid != self.current:
            if self.current:
                self.drafts[self.current] = field.value
            self.current, self.cursor = cid, 0
            self.chat.open(self.drafts.get(cid, ""))
            self.show_snapshot()
        field.focus()

    async def sync_view(self):
        async with self.sync_lock:
            if not self._view_available():
                return
            await self.load_view()

    async def load_view(self):
        try:
            rows = await asyncio.to_thread(self.service.list_conversations, self.owner)
            if not self._view_available():
                return
            self.sidebar.show_conversations(rows)
            if self.current is None:
                return
            cid = self.current
            row = next((r for r in rows if r["id"] == cid), None)
            if row is None:
                return
            usage = await asyncio.to_thread(self.service.conversation_usage, self.owner, cid)
            if not self._view_available() or self.current != cid:
                return
            self.sidebar.show_usage(usage)
            active = await asyncio.to_thread(self.service.active_chat_tasks, self.owner, cid)
            if not self._view_available() or self.current != cid:
                return
            self.chat.show_status(row, active)
            messages = await asyncio.to_thread(self.service.messages_after, self.owner, cid, self.cursor)
            if self._view_available() and cid == self.current:
                self.chat.append_messages(messages)
                if messages:
                    self.cursor = messages[-1]['sequence']
        except StorageError as error:
            if self._view_available():
                self.notices.error(str(error))

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("Новый чат", "Создать разговор", self.action_new_chat)
        yield SystemCommand("К списку чатов", "Выбрать разговор", self.action_chats)
        yield SystemCommand("Telegram: подключить бота", "Запуск, ссылка привязки, состояние и остановка", self.action_telegram)
        if self.current:
            if not self.mock:
                yield SystemCommand("Выбрать снимок sandbox", "Режим поручений текущего чата", self.action_snapshot)
            yield SystemCommand("Переименовать чат", "Задать название текущему разговору", self.action_rename_chat)

    def action_snapshot(self):
        cid = self.current
        def selected(choice):
            if choice is None:
                return
            sid, profile = choice
            if sid is None:
                self.snapshots.pop(cid, None)
            else:
                self.snapshots[cid] = (sid, *profile)
            if self.current == cid:
                self.show_snapshot()
                self.chat.field.focus()
        self.push_screen(SnapshotPicker(self.snapshot_manager), selected)

    def show_snapshot(self):
        from textual.widgets import Static
        label = self.chat.query_one("#snapshot", Static)
        selected = self.snapshots.get(self.current)
        label.display = bool(selected)
        if selected:
            sid, mode, git = selected
            label.update(f"Sandbox · {sid} · {mode}" + (" · Git" if git else ""))

    def action_telegram(self):
        if not isinstance(self.screen, TelegramPanel):
            self.push_screen(TelegramPanel(self.telegram, self.owner, self.current))

    def action_chats(self):
        if self.current:
            self.drafts[self.current] = self.chat.field.value
        self.sidebar.focus_list(self.current)
        self.current = None
        self.sidebar.finish_rename()
        self.chat.display = False
        self.welcome.display = True
        self.sidebar.reset()

    def action_rename_chat(self):
        self.sidebar.start_rename()

    async def action_new_chat(self):
        try:
            conversation = await asyncio.to_thread(self.service.new_conversation, self.owner)
        except StorageError as error:
            if self._view_available():
                self.notices.error(str(error))
            return
        if not self._view_available():
            return
        self.select_chat(conversation.id)
        await self.sync_view()

    @on(Input.Submitted, "#name")
    async def rename_chat(self, event):
        if not self.current:
            return
        cid = self.current
        if event.value.strip():
            try:
                await asyncio.to_thread(self.service.rename_conversation, self.owner, cid, event.value.strip())
            except StorageError as error:
                if self._view_available():
                    self.notices.error(str(error))
                return
        if not self._view_available() or self.current != cid:
            return
        self.sidebar.finish_rename()
        self.chat.field.focus()
        await self.sync_view()

    @on(OptionList.OptionSelected, "#chats")
    async def open_chat(self, event):
        self.select_chat(event.option.id)
        await self.sync_view()

    @on(Input.Submitted, "#message")
    async def send_message(self, event):
        goal = event.value.strip()
        if not goal or not self.current:
            return
        cid = self.current
        metadata = {"kind":"chat", "source":"tui"}
        if cid in self.snapshots:
            if goal.startswith("/"):
                self.notices.info("Для навыков выберите «Обычный чат» в списке снимков.")
                return
            metadata.update(kind="sandbox", snapshot_id=self.snapshots[cid][0])
        elif goal.startswith("/"):
            command = goal.split(maxsplit=1)[0][1:].casefold()
            skill = self.skill_source.skills.get(command)
            if skill is None:
                self.notices.info("Навык не найден. Введите / для списка навыков.")
                return
            if self.project is None:
                self.notices.info("Проект не выбран. Запустите TUI с --project ПУТЬ, чтобы разрешить навыкам чтение проекта.")
                return
            metadata = {"kind":"skill", "skill":skill.name, "project":str(self.project), "source":"tui"}
        try:
            await asyncio.to_thread(self.service.submit, self.owner, cid, goal, metadata)
        except StorageError as error:
            if self._view_available():
                self.notices.error(str(error))
            return
        if not self._view_available() or self.current != cid:
            return
        event.input.value = ""
        self.chat.show_queued()
