import asyncio

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Label, OptionList, Static
from textual.widgets.option_list import Option

from ..sandbox import SandboxError


def render_patch(details, patch):
    result = Text()
    result.append(details, style="dim")
    for index, line in enumerate(patch.splitlines(keepends=True)):
        if index < 2 and line.startswith(("--- ", "+++ ")):
            style = "bold"
        elif line.startswith("@@"):
            style = "bold cyan"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        else:
            style = ""
        result.append(line, style=style)
    return result


class SnapshotChanges(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Закрыть")]
    DEFAULT_CSS = """
    SnapshotChanges { align: center middle; }
    SnapshotChanges > Vertical { width: 95%; height: 90%; background: $surface; padding: 1; }
    #diff-content { height: 1fr; }
    #diff-files { width: 2fr; }
    #diff-detail { width: 3fr; }
    #diff-actions { height: auto; }
    """

    def __init__(self, manager, sid):
        super().__init__()
        self.manager, self.sid = manager, sid
        self.review = None

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"Изменения снимка · {self.sid}", markup=False)
            with Horizontal(id="diff-content"):
                yield OptionList(id="diff-files")
                with VerticalScroll(id="diff-detail"):
                    yield Static("", id="patch", markup=False)
            yield Checkbox("Разрешить создание файлов", id="allow-new")
            yield Checkbox("Разрешить удаление файлов", id="allow-delete")
            yield Label("", id="diff-status", markup=False)
            with Horizontal(id="diff-actions"):
                yield Button("Обновить", id="refresh")
                yield Button("Применить всё", id="apply", disabled=True)

    async def on_mount(self):
        await self.load_review()

    async def load_review(self, notice=""):
        self.review = None
        self.query_one("#apply", Button).disabled = True
        options = self.query_one(OptionList)
        options.clear_options()
        self.query_one("#patch", Static).update("")
        status = self.query_one("#diff-status", Label)
        try:
            self.review = await asyncio.to_thread(self.manager.diff, self.sid)
        except (OSError, SandboxError) as error:
            status.update(str(error))
            return
        changes = self.review["changes"]
        names = {"modified": "Изменён", "deleted": "Удалён", "added": "Добавлен"}
        for change in changes:
            kind = "Конфликт" if change["conflict"] else names[change["kind"]]
            options.add_option(Option(Text(f"{kind} · {change['path']}")))
        for selector, kind in (("#allow-new", "added"), ("#allow-delete", "deleted")):
            box = self.query_one(selector, Checkbox)
            box.value = False
            box.display = any(c["kind"] == kind for c in changes)
        if not changes:
            notice += " Изменений нет."
        elif any(c["conflict"] for c in changes):
            notice += " Конфликт с оригиналом. Разрешите конфликт и обновите список."
        elif self.review["mode"] == "read":
            notice += " Снимок доступен только для чтения."
        status.update(notice.strip())
        if changes:
            options.highlighted = 0
            self.show_change(0)
        self.enable_apply()

    def show_change(self, index):
        if self.review and 0 <= index < len(self.review["changes"]):
            change = self.review["changes"][index]
            details = (f"{change['path']}\nИсходный SHA-256: {change.get('source_sha256') or change['before_sha256'] or '—'}"
                       f"\nРабочий SHA-256: {change['after_sha256'] or '—'} · {change['bytes'] or 0} Б\n\n")
            self.query_one("#patch", Static).update(render_patch(details, change["diff"]))

    def on_option_list_option_highlighted(self, event):
        self.show_change(event.option_index)

    def enable_apply(self):
        boxes = self.query(Checkbox)
        enabled = (self.review and self.review["mode"] == "edit" and self.review["changes"]
                   and not any(c["conflict"] for c in self.review["changes"])
                   and all(not box.display or box.value for box in boxes))
        self.query_one("#apply", Button).disabled = not enabled

    def on_checkbox_changed(self, event):
        self.enable_apply()

    async def on_button_pressed(self, event):
        if event.button.id == "refresh":
            await self.load_review()
            return
        if not self.review or event.button.disabled:
            return
        event.button.disabled = True
        try:
            result = await asyncio.to_thread(self.manager.apply, self.sid, confirm=True,
                allow_new=self.query_one("#allow-new", Checkbox).value,
                allow_delete=self.query_one("#allow-delete", Checkbox).value,
                expected_revision=self.review["revision"])
        except (OSError, SandboxError) as error:
            await self.load_review(str(error))
            return
        if result.get("stale"):
            await self.load_review("Diff изменился. Проверьте изменения и подтвердите применение ещё раз.")
        elif result["ok"]:
            self.review = None
            self.query_one("#diff-status", Label).update(
                f"Применено файлов: {len(result['applied'])}. Копия исходных файлов: {result['backup']}. "
                "Для следующего цикла создайте новый снимок.")
        else:
            await self.load_review(f"Записано: {', '.join(result['applied']) or '—'}. "
                                   f"Ошибка: {result['failed_path']}. Резервная копия: {result['backup']}.")
