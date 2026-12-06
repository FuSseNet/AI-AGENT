"""Completion sources share a trigger, a search method and plain-text replacements."""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
import re

from rich.highlighter import Highlighter
from rich.text import Text
from textual import events
from textual.widgets import Input, OptionList, TextArea
from textual.widgets.option_list import Option
from ..skills import SkillRegistry


@dataclass(frozen=True)
class Suggestion:
    value: str
    description: str
    action: bool = False


FILE_TOKEN = re.compile(r'(?<!\S)@(?:"([^"]*)("|$)|([^\s"]*))')


def file_tokens(text, paths):
    # A space may belong to the selected filename. Prefer the longest catalog
    # match; keep the quoted form readable in existing drafts and queued tasks.
    if "@" not in text:
        return FILE_TOKEN
    known = sorted((path for path in paths if path in text), key=len, reverse=True)
    if not known:
        return FILE_TOKEN
    alternatives = "|".join(map(re.escape, known))
    return re.compile(r'(?<!\S)@(?:"([^"]*)("|$)|(' + alternatives + r')(?=\s|$)|([^\s"]*))')


class FileSource:
    trigger = "@"

    def __init__(self):
        self.files = []

    def search(self, query):
        matches = [item for item in self.files if query.casefold() in item.value.casefold()]
        return matches[:30] + [Suggestion("Прикрепить с компьютера…", "", action=True)]


class CompletionSource(Protocol):
    trigger: str
    def search(self, query: str) -> Sequence[Suggestion]: ...


class SkillSource:
    trigger = "/"

    def __init__(self, registry: SkillRegistry):
        self.skills = {skill.command or skill.name: skill for skill in registry.report_skills()}

    def search(self, query):
        return [Suggestion(name, skill.description) for name, skill in self.skills.items()
                if name.startswith(query.casefold())]


COMMAND_STYLE = "bold bright_cyan"
FILE_STYLE = "bold bright_green"


class CommandHighlight(Highlighter):
    def __init__(self, source: SkillSource, *, files=None, partial=False):
        self.source = source
        self.partial = partial
        self.files = files

    def highlight(self, text: Text) -> None:
        paths = (item.value for item in self.files.files) if self.files else ()
        for ref in file_tokens(text.plain, paths).finditer(text.plain):
            text.stylize(FILE_STYLE, *ref.span())
        value = text.plain.lstrip()
        if not value.startswith("/"):
            return
        token = value.split(maxsplit=1)[0]
        name = token[1:].casefold()
        if name in self.source.skills or (self.partial and token == value and self.source.search(name)):
            start = len(text.plain) - len(value)
            text.stylize(COMMAND_STYLE, start, start + len(token))


class ChatInput(TextArea):
    def __init__(self, sources: Sequence[CompletionSource], **kwargs):
        self.highlighter = kwargs.pop("highlighter")
        super().__init__(show_line_numbers=False, highlight_cursor_line=False, tab_behavior="focus", **kwargs)
        self.sources = {source.trigger: source for source in sources}
        self.matches = []

    def on_mount(self):
        self.watch(self, "selection", lambda: self.refresh_menu())

    @property
    def value(self):
        return self.text

    @value.setter
    def value(self, value):
        self.load_text(value)
        self.cursor_position = len(value)

    @property
    def cursor_position(self):
        return self.document.get_index_from_location(self.cursor_location)

    @cursor_position.setter
    def cursor_position(self, index):
        self.move_cursor(self.document.get_location_from_index(index))

    def get_line(self, line_index):
        return self.highlighter(super().get_line(line_index))

    def action_paste(self):
        text = self.app.clipboard
        if text and not self.read_only:
            result = self.replace(text, *sorted(self.selection))
            self.move_cursor(result.end_location)

    def on_text_area_changed(self):
        self.refresh_menu()

    def replace_span(self, value, start, end):
        self.replace(value, self.document.get_location_from_index(start), self.document.get_location_from_index(end))
        self.cursor_position = start + len(value)

    @property
    def menu(self):
        return self.parent.query_one("#suggestions", OptionList)

    def refresh_menu(self):
        if not self.is_mounted:
            return
        pos = self.cursor_position
        prefix = self.value[:pos]
        token = prefix.split()[-1] if prefix and not prefix[-1].isspace() else ""
        source = self.sources.get(token[:1])
        start = pos - len(token)
        self.file_span = None
        files = self.sources.get("@")
        pattern = file_tokens(self.value, (item.value for item in files.files)) if isinstance(files, FileSource) else FILE_TOKEN
        for match in pattern.finditer(self.value):
            if match.start() < pos <= match.end() and "@" in self.sources:
                self.file_span = match.span()
                token = "@" + self.value[match.start()+1:pos].strip('"')
                source = self.sources["@"]
                break
        if token.startswith("/") and start:
            source = None
        found = list(source.search(token[1:])) if source and self.has_focus else []
        if found != self.matches:
            self.matches = found
            self.menu.clear_options().add_options([
                Option(Text.assemble((source.trigger + item.value, FILE_STYLE if source.trigger == '@' else COMMAND_STYLE), "   ", item.description))
                for item in found
            ])
            if found:
                self.menu.highlighted = 0
        self.menu.display = bool(found)

    def on_focus(self):
        self.refresh_menu()

    def on_blur(self):
        if self.is_mounted:
            self.menu.display = False

    def accept(self, index):
        pos = self.cursor_position
        if self.file_span:
            item = self.matches[index]
            if item.action:
                self.app.action_attach_file()
            else:
                self.replace_file(item.value, self.file_span)
            return
        token = self.value[:pos].split()[-1]
        end = pos
        while end < len(self.value) and not self.value[end].isspace():
            end += 1
        replacement = token[0] + self.matches[index].value
        if end == len(self.value):
            replacement += " "
        self.replace_span(replacement, pos - len(token), end)
        self.menu.display = False

    def replace_file(self, path, span):
        start, end = span
        self.replace_span("@" + path + (" " if end == len(self.value) else ""), start, end)
        self.menu.display = False

    def on_key(self, event: events.Key):
        if event.key in ("enter", "shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            if event.key == "enter":
                self.post_message(Input.Submitted(self, self.value))
            else:
                self.replace("\n", *sorted(self.selection))
            return
        if not self.menu.display or not self.matches or event.key not in ("up", "down", "tab", "escape"):
            return
        event.stop()
        event.prevent_default()
        index = self.menu.highlighted or 0
        if event.key == "tab":
            self.accept(index)
        elif event.key == "escape":
            self.menu.display = False
        else:
            self.menu.highlighted = (index + (1 if event.key == "down" else -1)) % len(self.matches)
