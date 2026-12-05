import asyncio
import re
import time

from ..attachments import task_inputs
from ..sandbox import DockerSandbox, SnapshotManager, snapshot_root
from ..sandbox_tools import SandboxToolSet
from ..service import ExecutionOutcome
from .composer import file_tokens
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


async def mock_loop(service, owner, notices: NoticeSink):
    def respond(task, history):
        if task.metadata.get("kind") == "sandbox":
            return mock_sandbox(task, service.store)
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
