from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option


class SidebarInfo(Static):
    def show_chat(self, usage):
        measured = f"{usage['tokens']:,}".replace(",", " ")
        if usage["unknown"]:
            measured += f" (+{usage['unknown']} без учёта)"
        self.update(f"Рабочая папка\n{Path.cwd()}\n\nТокены чата · {measured}")


class Sidebar(Vertical):
    DEFAULT_CSS = """
    Sidebar { width: 20%; max-width: 24; min-width: 14; border-right: solid $border-blurred; }
    #info { height: auto; color: $accent; }
    Input { width: 100%; background: transparent; background-tint: transparent; }
    #chats { height: 1fr; text-wrap: nowrap; text-overflow: ellipsis;
             border: none; padding: 0; background: transparent; background-tint: transparent; }
    """

    def __init__(self):
        super().__init__(id="sidebar")
        self.labels = {}

    def compose(self) -> ComposeResult:
        yield SidebarInfo("МАЯК", id="info", markup=False)
        yield Input(placeholder="Название чата", id="name", max_length=64)
        yield OptionList(id="chats")

    def show_conversations(self, rows):
        labels = {row["id"]: row["title"] for row in rows}
        menu = self.query_one("#chats", OptionList)
        if list(labels.items()) != list(self.labels.items()):
            selected = menu.get_option_at_index(menu.highlighted).id if menu.highlighted is not None else None
            menu.clear_options().add_options([
                Option(Text(" ".join(title.splitlines())), id=cid) for cid, title in labels.items()
            ])
            if selected in labels:
                menu.highlighted = list(labels).index(selected)
            self.labels = labels

    def focus_list(self, current=None):
        menu = self.query_one(OptionList)
        if current in self.labels:
            menu.highlighted = list(self.labels).index(current)
        menu.focus()

    def show_usage(self, usage):
        self.query_one(SidebarInfo).show_chat(usage)

    def reset(self):
        self.query_one(SidebarInfo).update("МАЯК")
        self.query_one(Input).display = False

    def start_rename(self):
        name = self.query_one(Input)
        name.value = ""
        name.display = True
        name.focus()

    def finish_rename(self):
        self.query_one(Input).display = False
