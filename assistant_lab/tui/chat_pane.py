from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import OptionList, RichLog, Static

from .composer import ChatInput, CommandHighlight, FileSource
from .messages import AgentMessage, user_message
from .parser import MessageParser, parse_message


class Transcript(RichLog):
    """RichLog stores rendered lines; keep the cards to rewrap on width changes."""

    def __init__(self):
        super().__init__(id="log", wrap=True, min_width=1)
        self.cards = []

    def reset(self):
        self.cards.clear()
        self.clear()

    def append_card(self, card, follow):
        self.cards.append(card)
        self.write(card, expand=True, scroll_end=follow)

    def on_resize(self, event):
        if self.cards and event.size.width != getattr(self, "_card_width", None):
            follow = self.is_vertical_scroll_end
            offset = self.scroll_y
            self.clear()
            for card in self.cards:
                self.write(card, expand=True, scroll_end=False)
            if follow:
                self.scroll_end(animate=False)
            else:
                self.scroll_to(y=offset, animate=False)
        self._card_width = event.size.width


class ChatPane(Vertical):
    DEFAULT_CSS = """
    ChatPane { width: 1fr; padding-left: 1; }
    #title { text-style: bold; color: $accent; }
    #log { height: 1fr; background: transparent; background-tint: transparent; }
    #status { height: auto; color: $text-muted; }
    #message, #suggestions { background: transparent; background-tint: transparent; }
    #suggestions { border: none; padding: 0; height: auto; max-height: 8; display: none; }
    """

    def __init__(self, skills, parser: MessageParser = parse_message):
        super().__init__(id="main")
        self.skills = skills
        self.files = FileSource()
        self.parser = parser
        self.highlight = CommandHighlight(skills)

    def compose(self) -> ComposeResult:
        yield Static("", id="title", markup=False)
        yield Transcript()
        yield Static("", id="status", markup=False)
        yield Static("", id="snapshot", markup=False)
        yield OptionList(id="suggestions")
        yield ChatInput([self.skills, self.files], highlighter=CommandHighlight(self.skills, partial=True),
                        placeholder="Сообщение · / навыки", id="message")

    @property
    def field(self):
        return self.query_one(ChatInput)

    def open(self, draft):
        self.query_one(Transcript).reset()
        self.field.value = draft
        self.field.focus()

    def show_status(self, row, active):
        self.query_one("#title", Static).update(row["custom_title"] or row["id"])
        statuses = {"queued":"В очереди", "running":"В работе", "completed":"Завершено",
                    "failed":"Ошибка", "waiting_input":"Ожидает ввода", "waiting_approval":"Ожидает подтверждения",
                    "canceled":"Отменено", "interrupted":"Прервано"}
        status = statuses.get(row["status"], "")
        if active:
            lines = []
            for task in active:
                label = "Маяк готовит ответ" if task["status"] == "running" else "В очереди"
                lines.append(f"{label} · {task['goal']}")
            if active[0]["total"] > len(active):
                lines.append(f"Ещё в очереди: {active[0]['total'] - len(active)}")
            status = "\n".join(lines)
        elif row["error_code"]:
            status += " · " + row["error_code"]
        self.query_one("#status", Static).update(status)

    def append_messages(self, messages):
        log = self.query_one(Transcript)
        follow = log.is_vertical_scroll_end
        for message in messages:
            if message["content"] and message["role"] in ("user", "assistant"):
                content = message["content"]
                block = (user_message(self.highlight(content)) if message["role"] == "user"
                         else AgentMessage(self.parser(content)))
                log.append_card(block, follow)

    def show_queued(self):
        self.query_one("#status", Static).update("В очереди")
