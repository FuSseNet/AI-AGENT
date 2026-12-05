"""Split standalone code from surrounding Markdown without breaking nested lists or links."""
from copy import copy
from typing import Protocol

from rich.markdown import Markdown

from .blocks import CodeBlock, MarkdownBlock, MessageBlock


class MessageParser(Protocol):
    def __call__(self, source: str) -> tuple[MessageBlock, ...]: ...


def parse_message(source: str) -> tuple[MessageBlock, ...]:
    document = Markdown(source)
    tokens = document.parsed
    blocks: list[MessageBlock] = []
    start = 0

    def append_markdown(end: int):
        if start < end:
            # Use the original tokens: reference definitions can occur after a fence.
            section = copy(document)
            section.parsed = tokens[start:end]
            blocks.append(MarkdownBlock(section))

    for index, token in enumerate(tokens):
        if token.level == 0 and token.type in {"fence", "code_block"}:
            append_markdown(index)
            language = token.info.split()
            blocks.append(CodeBlock(token.content, language[0] if language else "text"))
            start = index + 1
    append_markdown(len(tokens))
    return tuple(blocks)
