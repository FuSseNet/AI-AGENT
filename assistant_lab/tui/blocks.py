"""Rendering contract for one part of an assistant reply."""
from dataclasses import dataclass
from typing import Protocol

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.syntax import Syntax


class MessageBlock(Protocol):
    def render(self) -> RenderableType: ...


@dataclass(frozen=True)
class MarkdownBlock:
    document: Markdown

    def render(self) -> Markdown:
        return self.document


@dataclass(frozen=True)
class CodeBlock:
    source: str
    language: str

    def render(self) -> Syntax:
        return Syntax(self.source.removesuffix("\n"), self.language, theme="monokai",
                      word_wrap=True, padding=1)
