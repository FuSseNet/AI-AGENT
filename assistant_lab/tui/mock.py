import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time

from ..attachments import task_inputs
from ..sandbox import DockerSandbox, SnapshotManager, snapshot_root
from ..sandbox_tools import SandboxToolSet
from ..service import ExecutionOutcome
from .composer import file_tokens
from ..agent import AgentRunner
from ..events import EventLog
from ..gateway import TaskBudget
from ..reminders import ReminderTools
from ..runtime import JournaledTools
from ..tool_registry import ToolRegistry
from ..storage import StorageError
from .notifications import NoticeSink


def mock_sandbox(task, store):
    if len(task.metadata.get("attachment_ids", [])) != 1:
        return ExecutionOutcome("failed", "Для демо выберите один файл через @ и допишите «Обнови README».")
    sid = task.metadata["snapshot_id"]
    manager = SnapshotManager(snapshot_root())
    with manager.lease(sid), task_inputs(store, task) as inputs:
        tools = SandboxToolSet(DockerSandbox(manager, sid, inputs=inputs))
        path, = inputs.glob("*/*")
        reference = "/inputs/" + path.relative_to(inputs).as_posix()
        if file_tokens(task.goal, [reference]).sub("", task.goal).strip().casefold() != "обнови readme":
            return ExecutionOutcome("failed", "После вложения допишите «Обнови README».")
        def read(name):
            result = tools.execute("read_file", {"path": name})
            if not result["ok"] or result["end_line"] != result["total_lines"]:
                raise StorageError("Не удалось полностью прочитать файл " + name)
            return result
        requirement = read("/inputs/" + path.relative_to(inputs).as_posix())
        match = re.fullmatch(r"Добавь в README\.md отдельную строку:\s*([^\r\n]+)", requirement["content"].strip())
        if not match:
            return ExecutionOutcome("failed", "Формат демо-требования: Добавь в README.md отдельную строку: ваш текст")
        original = read("README.md")
        line = match[1].strip()
        if line not in original["content"].splitlines():
            body = original["content"]
            if body and not body.endswith("\n"):
                body += "\n"
            result = tools.execute("write_file", {"path": "README.md", "expected_sha256": original["sha256"],
                                                  "content": body + line + "\n"})
            if not result["ok"]:
                return ExecutionOutcome("failed", "Не удалось изменить README.md. Проверьте, что снимок в режиме edit.")
        return "Строка из вложения есть в README.md снимка. Откройте «Изменения снимка» для просмотра."


class MinuteReminderModel:
    def __init__(self, body):
        self.body = body

    def complete(self, messages, tools):
        last = messages[-1]
        if last["role"] == "tool":
            receipt = json.loads(last["content"])
            text = ("Напоминание сохранено. Через минуту оно появится в теме при работающем Telegram."
                    if receipt["ok"] else f"Не удалось сохранить напоминание: {receipt.get('error')}")
            return {"role": "assistant", "content": text}
        due = datetime.now(timezone.utc) + timedelta(minutes=1)
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": "minute_reminder", "type": "function", "function": {
                "name": "create_reminder", "arguments": json.dumps({"when": due.isoformat(), "text": self.body})}}]}


async def mock_loop(service, owner, notices: NoticeSink):
    def respond(task, history):
        if task.metadata.get("kind") == "sandbox":
            return mock_sandbox(task, service.store)
        match = re.fullmatch(r"напомни\s+через\s+минуту\b[\s,:.!—-]*(.*)", task.goal.strip(), re.I | re.S)
        if match and task.metadata.get("kind", "chat") == "chat":
            tools = ToolRegistry(ReminderTools(service.store, task.owner_id, task.conversation_id))
            runner = AgentRunner(MinuteReminderModel(match[1] or "Прошла минута."),
                                 JournaledTools(tools, service.store, task, TaskBudget()),
                                 EventLog(Path("runs/tasks") / task.id / "events.jsonl"),
                                 max_steps=2, max_tool_calls=1)
            result = runner.run(task.goal, history=history)
            return ExecutionOutcome("completed" if result.status == "completed" else "failed", result.final_text)
        time.sleep(1.5)
        return (
            "Поручение получено. Это тестовый ответ **без LLM**.\n\n"
            "```python\n"
            "def flash(count: int) -> str:\n"
            "    return \"* \" * count\n\n"
            "print(flash(3))\n"
            "```"
        )

    while True:
        try:
            task = await asyncio.to_thread(service.tick, respond, owner)
        except StorageError as error:
            notices.error(str(error))
            await asyncio.sleep(3)
            continue
        if task is None:
            await asyncio.sleep(0.4)
