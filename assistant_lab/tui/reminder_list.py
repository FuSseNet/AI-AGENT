import asyncio
from zoneinfo import ZoneInfo

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList
from textual.widgets.option_list import Option

from ..reminders import active_reminders, cancel_reminder
from ..storage import StorageError


class ReminderList(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Закрыть")]
    DEFAULT_CSS = """
    ReminderList { align: center middle; }
    ReminderList > Vertical { width: 90%; max-width: 74; height: 85%; padding: 1 2; background: $surface; }
    ReminderList OptionList { height: 1fr; }
    """

    def __init__(self, store, owner, conversation):
        super().__init__()
        self.store, self.owner, self.conversation = store, owner, conversation
        self.repeats = {}

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Активные напоминания чата · время по Томску")
            yield OptionList()
            yield Label("", id="feedback", markup=False)
            yield Button("Отменить напоминание", disabled=True)

    async def on_mount(self):
        await self.reload_list()

    async def reload_list(self):
        options = self.query_one(OptionList)
        button = self.query_one(Button)
        button.disabled = True
        options.clear_options()
        feedback = self.query_one("#feedback", Label)
        try:
            rows = await asyncio.to_thread(active_reminders, self.store, self.owner, self.conversation)
        except StorageError as error:
            if not self.is_attached:
                return
            feedback.update(str(error))
            return
        if not self.is_attached:
            return
        labels = {"once": "Однократно", "hourly": "Каждый час", "daily": "Каждый день", "weekly": "Каждую неделю"}
        self.repeats = {str(row["id"]): row["recurrence"] for row in rows}
        for row in rows:
            due = row["due_at"].astimezone(ZoneInfo("Asia/Tomsk"))
            options.add_option(Option(Text(f"{due:%d-%m-%y %H:%M} · {labels[row['recurrence']]}\n{row['body']}"),
                                      id=str(row["id"])))
        feedback.update("" if rows else "В этом чате нет активных напоминаний.")
        if rows:
            options.highlighted = 0
            options.focus()
            button.disabled = False

    def on_option_list_option_highlighted(self, event):
        series = self.repeats.get(event.option.id) != "once"
        self.query_one(Button).label = "Отменить всю серию" if series else "Отменить напоминание"

    def on_option_list_option_selected(self, event):
        self.query_one(Button).focus()

    async def on_button_pressed(self, event):
        option = self.query_one(OptionList).highlighted_option
        if option is None or event.button.disabled:
            return
        event.button.disabled = True
        try:
            canceled = await asyncio.to_thread(cancel_reminder, self.store, self.owner, self.conversation, option.id)
        except StorageError as error:
            if not self.is_attached:
                return
            self.query_one("#feedback", Label).update(str(error))
            event.button.disabled = False
            return
        if not self.is_attached:
            return
        self.notify("Напоминание отменено." if canceled else "Напоминание уже не активно.")
        await self.reload_list()
