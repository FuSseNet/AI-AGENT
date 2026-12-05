import asyncio
from calendar import isleap, monthrange
from datetime import datetime

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, MaskedInput, Select

from ..reminders import schedule
from ..storage import StorageError


class ReminderDateInput(MaskedInput):
    mask = "DD-MM-YY HH:MM"

    def __init__(self):
        super().__init__("99-99-99 99:99", placeholder=self.mask, id="when")

    @staticmethod
    def possible(value):
        def matches(start, numbers):
            pattern = value[start:start + 2]
            return [n for n in numbers if all(c == " " or c == digit
                    for c, digit in zip(pattern, f"{n:02d}"))]

        days = matches(0, range(1, 32))
        months = matches(3, range(1, 13))
        years = matches(6, range(100))
        if not (days and months and years and matches(9, range(24)) and matches(12, range(60))):
            return False
        year = 2000 if any(isleap(2000 + y) for y in years) else 2001
        return any(days[0] <= monthrange(year, month)[1] for month in months)

    def insert_text_at_cursor(self, text):
        self.replace(text, self.cursor_position, self.cursor_position)

    def replace(self, text, start, end):
        # Keep digits outside the selection in their original mask slots.
        start, end = sorted((start, end))
        value = list(self.value.ljust(len(self.mask)))
        for i, symbol in enumerate(self.mask):
            if not symbol.isalpha():
                value[i] = symbol
            elif start <= i < end:
                value[i] = " "
        pos = start
        for char in text:
            while pos < len(value) and not self.mask[pos].isalpha() and self.mask[pos] != char:
                pos += 1
            if pos >= len(value) or (self.mask[pos].isalpha() and char not in "0123456789"):
                self.restricted()
                return
            value[pos] = char
            pos += 1
        candidate = "".join(value)
        if not self.possible(candidate):
            self.restricted()
            return
        while pos < len(value) and not self.mask[pos].isalpha():
            pos += 1
        self.value = candidate
        self.cursor_position = pos


class ReminderPanel(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Закрыть")]
    DEFAULT_CSS = """
    ReminderPanel { align: center middle; }
    ReminderPanel > Vertical { width: 90%; max-width: 60; height: auto; padding: 1 2; background: $surface; }
    """

    def __init__(self, store, owner, conversation):
        super().__init__()
        self.store, self.owner, self.conversation = store, owner, conversation

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Напоминание в Telegram")
            yield Label("Дата и время по Томску")
            yield ReminderDateInput()
            yield Input(placeholder="Текст напоминания", id="body")
            yield Select([("Без повтора", "once"), ("Каждый час", "hourly"), ("Каждый день", "daily"),
                          ("Каждую неделю", "weekly")], value="once", allow_blank=False, id="repeat")
            yield Label("", id="feedback", markup=False)
            yield Button("Сохранить", variant="primary", disabled=True)

    def on_input_changed(self, event):
        field = self.query_one("#when", MaskedInput)
        complete = field.validate(field.value).is_valid
        self.query_one(Button).disabled = not (complete and self.query_one("#body", Input).value.strip())
        self.query_one("#feedback", Label).update("")

    async def on_button_pressed(self, event):
        field = self.query_one("#when", MaskedInput)
        if not field.validate(field.value).is_valid:
            return
        day, month, year = field.value[:8].split("-")
        try:
            when = datetime.fromisoformat(f"20{year}-{month}-{day}T{field.value[9:]}")
        except ValueError:
            self.query_one("#feedback", Label).update("Проверьте день, месяц, часы и минуты.")
            return
        event.button.disabled = True
        try:
            result = await asyncio.to_thread(schedule, self.store, self.owner, self.conversation,
                                             when.isoformat(timespec="minutes"), self.query_one("#body", Input).value,
                                             self.query_one("#repeat", Select).value)
        except StorageError as error:
            if not self.is_attached:
                return
            self.query_one("#feedback", Label).update(str(error))
            event.button.disabled = False
            return
        if not self.is_attached:
            return
        self.notify("Напоминание сохранено на " + result["due_at"])
        self.dismiss()
