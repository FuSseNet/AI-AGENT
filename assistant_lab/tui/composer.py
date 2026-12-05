"""Completion sources share a trigger, a search method and plain-text replacements."""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
import re

from rich.highlighter import Highlighter
from rich.text import Text
from textual import events
from textual.widgets import Input, OptionList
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


class CommandHighlight(Highlighter):
    def __init__(self, source: SkillSource, *, partial=False):
        self.source = source
        self.partial = partial

    def highlight(self, text: Text) -> None:
        value = text.plain.lstrip()
        if not value.startswith("/"):
            return
        token = value.split(maxsplit=1)[0]
        name = token[1:].casefold()
        if name in self.source.skills or (self.partial and token == value and self.source.search(name)):
            start = len(text.plain) - len(value)
            text.stylize(COMMAND_STYLE, start, start + len(token))


class ChatInput(Input):
    def __init__(self, sources: Sequence[CompletionSource], **kwargs):
        super().__init__(**kwargs)
        self.sources = {source.trigger: source for source in sources}
        self.matches = []

    def on_mount(self):
        self.watch(self, "selection", lambda: self.refresh_menu())
        self.watch(self, "value", lambda: self.refresh_menu())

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
                Option(Text.assemble((source.trigger + item.value, COMMAND_STYLE), "   ", item.description))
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
        self.replace(replacement, pos - len(token), end)
        self.menu.display = False

    def replace_file(self, path, span):
        start, end = span
        self.replace("@" + path + (" " if end == len(self.value) else ""), start, end)
        self.menu.display = False

    def on_key(self, event: events.Key):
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
