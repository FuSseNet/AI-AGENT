import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time

from ..agent import AgentRunner
from ..events import EventLog
from ..gateway import TaskBudget
from ..reminders import ReminderTools
from ..runtime import JournaledTools
from ..service import ExecutionOutcome
from ..tool_registry import ToolRegistry
from ..storage import StorageError
from .notifications import NoticeSink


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
