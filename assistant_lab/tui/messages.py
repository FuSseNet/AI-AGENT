"""Transcript cards accept Rich renderables as their content blocks."""
from dataclasses import dataclass

from rich.console import Group
from rich.panel import Panel
from rich.text import Text

from .blocks import MessageBlock


@dataclass(frozen=True)
class AgentMessage:
    blocks: tuple[MessageBlock, ...]

    def __rich__(self):
        return Group(Text("Маяк", style="bold cyan"), *(block.render() for block in self.blocks))


def user_message(content: Text):
    return Panel(content, title="Вы", title_align="right",
                 border_style="magenta", padding=(0, 1))
