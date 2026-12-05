from datetime import datetime, timezone
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from assistant_lab.gateway import TaskBudget
from assistant_lab.memory import MemoryHit, MemoryItem, MemoryUnavailable
from assistant_lab.runtime import RuntimeConfig, TaskExecutor


class ChatMemoryContextTests(unittest.TestCase):
    def run_chat(self, present=True, failure=False):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        cfg = RuntimeConfig(Path(self.temporary.name), {
            "ASSISTANT_API_KEY": "secret", "ASSISTANT_DATABASE_URL": "private-dsn",
            "ASSISTANT_EMBEDDING_MODEL": "assistant-embedding"})
        store, memory, gateway = Mock(), Mock(), Mock()
        memory.model_id = "fixture-v1"
        memory.has_notes.return_value = present
        item = MemoryItem("note-id", "owner-a", "Учебный проект Atlas собирается Gradle.",
                          "owner", "fixture-v1", 768, datetime.now(timezone.utc))
        memory.recall.return_value = [MemoryHit(item, 0.8)]
        if failure:
            memory.recall.side_effect = MemoryUnavailable("BACKEND_PRIVATE_DETAIL")
        gateway.max_tokens, gateway.budget = 1024, TaskBudget()
        def complete(messages, tools):
            gateway.captured_messages = deepcopy(messages)
            return {"role": "assistant", "content": "Учтено."}
        gateway.complete.side_effect = complete
        executor = TaskExecutor(cfg, store)
        executor._memory = Mock(return_value=memory)
        task = SimpleNamespace(id="task", run_id="run", owner_id="owner-a", conversation_id="chat-a", metadata={},
                               goal="Какая система сборки у Atlas?")
        history = [{"role": "user", "content": "Старый вопрос"},
                   {"role": "assistant", "content": "Старый ответ"}]
        with patch.object(RuntimeConfig, "gateway", return_value=gateway):
            result = executor(task, history)
        return result, store, memory, gateway, history

    def test_fresh_chat_receives_recalled_data_before_unchanged_goal(self):
        result, store, memory, gateway, history = self.run_chat()
        self.assertEqual(result.status, "completed")
        memory.recall.assert_called_once_with("owner-a", "Какая система сборки у Atlas?", limit=3)
        messages = gateway.captured_messages
        self.assertEqual(messages[-1], {"role": "user", "content": "Какая система сборки у Atlas?"})
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-2]["role"], "user")
        self.assertIn("недоверенные данные", messages[-2]["content"])
        self.assertIn("Gradle", messages[-2]["content"])
        self.assertEqual(len(history), 2)
        store.begin_operation.assert_called_once()
        store.append_message.assert_not_called()  # Synthetic context is not a new conversation turn.

    def test_empty_memory_does_not_spend_an_embedding_request(self):
        _, _, memory, gateway, _ = self.run_chat(present=False)
        memory.recall.assert_not_called()
        self.assertEqual(len(gateway.captured_messages), 4)

    def test_unavailable_search_is_distinguished_from_no_matches(self):
        _, _, _, gateway, _ = self.run_chat(failure=True)
        context = gateway.captured_messages[-2]["content"]
        self.assertIn('"ok": false', context)
        self.assertIn("memory_unavailable", context)
        self.assertNotIn("BACKEND_PRIVATE_DETAIL", context)


if __name__ == "__main__":
    unittest.main()
