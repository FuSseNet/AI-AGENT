import asyncio
import time

from ..storage import StorageError
from .notifications import NoticeSink


async def mock_loop(service, owner, notices: NoticeSink):
    def respond(task, history):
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
