import asyncio

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option

from ..sandbox import SandboxError


class SnapshotPicker(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Закрыть")]
    DEFAULT_CSS = """
    SnapshotPicker { align: center middle; }
    SnapshotPicker > Vertical { width: 80%; max-width: 72; height: 75%; padding: 1 2; background: $surface; }
    SnapshotPicker OptionList { height: 1fr; }
    """

    def __init__(self, manager):
        super().__init__()
        self.manager = manager
        self.choices = {}

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Рабочий снимок для этого чата")
            yield OptionList(Option("Обычный чат"))

    def load_choices(self):
        choices = {}
        if self.manager.root.exists():
            for path in sorted(self.manager.root.iterdir()):
                try:
                    snapshot = self.manager.load(path.name)
                except (SandboxError, OSError):
                    continue
                choices[path.name] = (snapshot.mode, getattr(snapshot, "git", False))
        return choices

    async def on_mount(self):
        options = self.query_one(OptionList)
        self.choices = await asyncio.to_thread(self.load_choices)
        for sid, (mode, git) in self.choices.items():
            options.add_option(Option(f"{sid} · {mode}" + (" · Git" if git else ""), id=sid))
        options.focus()

    def on_option_list_option_selected(self, event):
        self.dismiss((event.option.id, self.choices.get(event.option.id)))
