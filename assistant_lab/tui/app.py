import asyncio
import pyperclip
from time import monotonic
from rich.text import Text
import sys
from pathlib import Path

from textual import on
from textual.app import App, ComposeResult, SystemCommand
from textual.containers import Horizontal
from textual.widgets import Footer, Input, OptionList

from ..storage import StorageError
from ..attachments import attach, catalog, project_paths
from .composer import FILE_TOKEN, Suggestion, file_tokens
from ..skills import SkillRegistry
from ..workflows import validate_project_roots
from .composer import SkillSource
from .sidebar import Sidebar
from .welcome import Beacon
from .chat_pane import ChatPane
from .notifications import TextualNotices
from .mock import mock_loop
from ..sandbox import SnapshotManager, SandboxError, snapshot_root, snapshot_label
from .snapshot_picker import SnapshotPicker
from .snapshot_changes import SnapshotChanges
from textual.widgets import Static, TextArea
from .telegram_panel import TelegramControl, TelegramPanel
from .reminder_panel import ReminderPanel
from .reminder_list import ReminderList
from .google_calendar_panel import GoogleCalendarControl, GoogleCalendarPanel


class ChatApp(App):
    TITLE = "Чаты агента"
    BINDINGS = [("ctrl+n", "new_chat", "Новый чат"), ("ctrl+l", "chats", "Разговоры"),
                ("ctrl+q", "quit", "Выход")]

    def __init__(self, service, owner, *, mock=False, env_file=Path("deploy/assistant.env"), project=None):
        super().__init__()
        self.system_clipboard = None
        self.service = service
        self.owner = owner
        self.mock = mock
        self.project = validate_project_roots([project])[0] if project is not None else None
        self.telegram = TelegramControl(env_file, owner)
        self.google_calendar = GoogleCalendarControl(service.store, owner, env_file)
        self.skill_source = SkillSource(SkillRegistry())
        self.sidebar = Sidebar(self.project)
        self.chat = ChatPane(self.skill_source)
        self.welcome = Beacon(id="welcome")
        self.notices = TextualNotices(self.notify)
        self.snapshot_manager = SnapshotManager(snapshot_root())
        self.current = None
        self.workspace_revision = None
        self.workspace_id = None
        self._summary_cache = None
        self.draft_revisions = {}
        self.cursor = 0
        self.drafts = {}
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
        if not self.is_headless:
            self.system_clipboard = pyperclip
        self.sidebar.finish_rename()
        self.chat.display = False
        await self.sync_view()
        if not self._view_available():
            return
        self._sync_timer = self.set_interval(1, self.sync_view)
        if self.mock:
            self.run_worker(mock_loop(self.service, self.owner, self.notices), exit_on_error=False)
        self.sidebar.focus_list()

    @property
    def clipboard(self):
        if self.system_clipboard is not None:
            try:
                return self.system_clipboard.paste().replace("\r\n", "\n")
            except (pyperclip.PyperclipException, OSError):
                pass
        return super().clipboard

    def copy_to_clipboard(self, text):
        if self.system_clipboard is not None:
            try:
                self.system_clipboard.copy(text)
            except (pyperclip.PyperclipException, OSError):
                pass
            else:
                self._clipboard = text
                return
        super().copy_to_clipboard(text)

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
            self.workspace_revision = None
            self.workspace_id = None
            self.chat.files.files = []
            self.chat.query_one("#snapshot", Static).update("")
            self.chat.query_one("#snapshot", Static).display = False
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
            sid = row.get("snapshot_id")
            label = await asyncio.to_thread(self.snapshot_summary, sid) if sid else ""
            if not self._view_available() or self.current != cid:
                return
            self.chat.query_one("#snapshot", Static).update(label)
            self.chat.query_one("#snapshot", Static).display = bool(sid)
            self.workspace_revision = row.get("snapshot_revision", 0)
            self.workspace_id = sid
            files = await asyncio.to_thread(catalog, self.service.store, self.owner, cid) if sid else []
            if not self._view_available() or self.current != cid:
                return
            paths = (await asyncio.to_thread(project_paths, self.snapshot_manager, sid)
                     if sid and "@" in self.chat.field.value else [])
            if not self._view_available() or self.current != cid:
                return
            self.chat.files.files = [Suggestion(f"/inputs/{f['id']}/{f['name']}", f"Вложение · {f['digest'][:8]}")
                                     for f in files] + [Suggestion(path, "Проект") for path in paths]
            self.chat.field.refresh_menu()
            self.sidebar.show_usage(usage)
            active = await asyncio.to_thread(self.service.active_chat_tasks, self.owner, cid)
            if not self._view_available() or self.current != cid:
                return
            self.chat.show_status(row, active)
            messages = await asyncio.to_thread(self.service.messages_after, self.owner, cid, self.cursor)
            if sid and not paths and any(m.get("role") == "user" and "@/work/" in (m.get("content") or "")
                                         for m in messages):
                paths = await asyncio.to_thread(project_paths, self.snapshot_manager, sid)
                if not self._view_available() or self.current != cid:
                    return
                self.chat.files.files.extend(Suggestion(path, "Проект") for path in paths)
            if self._view_available() and cid == self.current:
                self.chat.append_messages(messages)
                if messages:
                    self.cursor = messages[-1]['sequence']
        except StorageError as error:
            if self._view_available():
                self.notices.error(str(error))

    def snapshot_summary(self, sid):
        cached = self._summary_cache
        if cached and cached[0] == sid and monotonic() < cached[1]:
            return cached[2]
        label = Text(snapshot_label(self.snapshot_manager, sid))
        try:
            changes = self.snapshot_manager.diff(sid)["changes"]
        except (SandboxError, OSError):
            label.append(" · diff недоступен", style="dim")
        else:
            added = sum(c.get("added_lines", 0) for c in changes)
            removed = sum(c.get("removed_lines", 0) for c in changes)
            label.append(f"  +{added}", style="green")
            label.append(f" −{removed}", style="red")
            unknown = sum("added_lines" not in c for c in changes)
            if unknown:
                label.append(f" · без подсчёта: {unknown}", style="dim")
        self._summary_cache = (sid, monotonic() + 3, label)
        return label

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("Новый чат", "Создать разговор", self.action_new_chat)
        yield SystemCommand("К списку чатов", "Выбрать разговор", self.action_chats)
        yield SystemCommand("Telegram: подключить бота", "Запуск, ссылка привязки, состояние и остановка", self.action_telegram)
        yield SystemCommand("Google Calendar", "Подключение календаря через браузер на этом компьютере",
                            self.action_google_calendar)
        if self.current:
            if self.workspace_id:
                yield SystemCommand("Изменения снимка", "Посмотреть diff и применить изменения",
                                    self.action_snapshot_changes)
            yield SystemCommand("Выбрать снимок sandbox", "Рабочая область этого разговора", self.action_snapshot)
            yield SystemCommand("Активные напоминания", "Посмотреть и отменить напоминания этого чата",
                                self.action_reminder_list)
            yield SystemCommand("Создать напоминание", "Доставить в Telegram-тему текущего разговора",
                                self.action_reminder)
            yield SystemCommand("Переименовать чат", "Задать название текущему разговору", self.action_rename_chat)

    def action_snapshot_changes(self):
        if self.current and self.workspace_id:
            self.push_screen(SnapshotChanges(self.snapshot_manager, self.workspace_id))

    def action_snapshot(self):
        cid = self.current

        async def selected(choice):
            if choice is None:
                return
            try:
                await asyncio.to_thread(self.service.bind_snapshot, self.owner, cid, choice[0], self.snapshot_manager)
            except (StorageError, SandboxError, OSError) as error:
                self.notices.error(str(error))
                return
            await self.sync_view()

        self.push_screen(SnapshotPicker(self.snapshot_manager), selected)

    def action_reminder(self):
        if self.current and not isinstance(self.screen, ReminderPanel):
            self.push_screen(ReminderPanel(self.service.store, self.owner, self.current))

    def action_reminder_list(self):
        if self.current and not isinstance(self.screen, ReminderList):
            self.push_screen(ReminderList(self.service.store, self.owner, self.current))

    def action_telegram(self):
        if not isinstance(self.screen, TelegramPanel):
            self.push_screen(TelegramPanel(self.telegram, self.owner, self.current))

    def action_google_calendar(self):
        if not isinstance(self.screen, GoogleCalendarPanel):
            self.push_screen(GoogleCalendarPanel(self.google_calendar))

    def action_attach_file(self):
        if not self.workspace_id:
            self.notices.info("Выберите снимок sandbox через Ctrl+P.")
            return
        self.run_worker(self.pick_attachment(), group="file-picker", exclusive=True)

    @on(TextArea.Changed, "#message")
    def remember_file_revision(self, event):
        if FILE_TOKEN.search(event.text_area.text):
            if self.workspace_revision is not None:
                self.draft_revisions.setdefault(self.current, self.workspace_revision)
        else:
            self.draft_revisions.pop(self.current, None)

    async def pick_attachment(self):
        if not self._view_available():
            return
        cid = self.current
        field = self.chat.field
        span = field.file_span
        draft = field.value
        # The native dialog owns its GUI event loop; Textual keeps its own.
        script = ("import tkinter as tk; from tkinter.filedialog import askopenfilename; "
                  "root=tk.Tk(); root.withdraw(); print(askopenfilename(parent=root)); root.destroy()")
        try:
            proc = await asyncio.create_subprocess_exec(sys.executable, "-X", "utf8", "-c", script,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            output, _ = await proc.communicate()
            if not self._view_available():
                return
            if proc.returncode:
                self.notices.error("Не удалось открыть диалог выбора файла. Требуется Tk и графический сеанс.")
                return
            path = output.decode("utf8").rstrip("\r\n")
            if not path or self.current != cid:
                return
            row = await asyncio.to_thread(attach, self.service.store, self.owner, cid, path)
            if not self._view_available():
                return
            if self.current == cid and field.value == draft and span:
                field.replace_file(f"/inputs/{row['id']}/{row['name']}", span)
            await self.sync_view()
        except (OSError, StorageError, SandboxError) as error:
            if self._view_available():
                self.notices.error(str(error))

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
        known = {item.value for item in self.chat.files.files}
        pattern = file_tokens(goal, known)
        references = list(pattern.finditer(goal))
        if references:
            ids = []
            for ref in references:
                path = ref.group()[1:].strip('"')
                if path not in known:
                    self.notices.info("Выберите снимок и версию файла в меню @.")
                    return
                if path.startswith("/inputs/"):
                    ids.append(path.split("/")[2])
            if not pattern.sub("", goal).strip():
                self.notices.info("Добавьте поручение для выбранного файла.")
                return
            revision = self.draft_revisions.get(cid, self.workspace_revision)
            if revision != self.workspace_revision:
                self.draft_revisions[cid] = self.workspace_revision
                self.notices.info("Снимок изменился. Проверьте рабочую область и повторите отправку.")
                return
            metadata["snapshot_revision"] = revision
            if ids:
                metadata["attachment_ids"] = list(dict.fromkeys(ids))
        if goal.startswith("/"):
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
