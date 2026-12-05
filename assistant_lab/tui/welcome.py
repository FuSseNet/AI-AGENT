from rich.text import Text
from textual.widgets import Static


class Beacon(Static):
    DEFAULT_CSS = """
    Beacon { width: 1fr; height: 1fr; content-align: center middle; }
    """

    def on_mount(self):
        self.phase = 0
        self.draw_beacon()
        self.set_interval(0.7, self.draw_beacon)

    def draw_beacon(self):
        if not self.display:
            return
        rays = ("     ·  ", "  ·  ─  ", "· ─ ──  ", "  ·  ─  ")
        beam = rays[self.phase % len(rays)]
        self.phase += 1
        art = Text("           /\\\n          /__\\\n", style="cyan")
        art.append(beam + "  |**|  " + beam[::-1] + "\n", style="bold yellow")
        art.append("         \\====/\n          |  |\n          |  |\n         /____\\\n    ~~~ ~~~~~~~~ ~~~", style="cyan")
        art.append("\n\nCtrl+N   Новый чат\nCtrl+L   К списку чатов\nCtrl+P   Палитра команд")
        self.update(art)
