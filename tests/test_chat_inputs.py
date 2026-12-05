import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from assistant_lab.attachments import attach, catalog
from assistant_lab.gateway import TaskBudget
from assistant_lab.runtime import RuntimeConfig, TaskExecutor
from assistant_lab.sandbox import SnapshotManager
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore, StorageError


@unittest.skipUnless(os.getenv("ASSISTANT_TEST_DATABASE_URL") and os.getenv("ASSISTANT_SANDBOX_DOCKER_TESTS") == "1",
                     "Requires test PostgreSQL, TUI and Docker")
class ChatInputsTest(unittest.IsolatedAsyncioTestCase):
    async def test_mock_demo_reads_attachment_and_applies_diff(self):
        from assistant_lab.tui.mock import mock_sandbox
        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = str(uuid4())
        self.addCleanup(self.clean, store, owner)
        service = AssistantService(store)
        cid = service.new_conversation(owner).id
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"ASSISTANT_SNAPSHOT_STORE": str(Path(tmp)/"snapshots")}):
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            original = project / "README.md"
            original.write_text("Demo\n", encoding="utf8")
            manager = SnapshotManager(root/"snapshots")
            snapshot = manager.create(project, mode="edit")
            service.bind_snapshot(owner,cid,snapshot.task_id,manager)
            path = root/"requirements.txt"
            path.write_text("Добавь в README.md отдельную строку: Проверено.",encoding="utf8")
            item = attach(store,owner,cid,path)
            service.submit(owner,cid,f'@"/inputs/{item["id"]}/requirements.txt" Обнови README',
                           {"attachment_ids":[item["id"]],"snapshot_revision":1})
            completed = service.tick(lambda task, history: mock_sandbox(task,store),owner)
            self.assertEqual(completed.status,"completed")
            review = manager.diff(snapshot.task_id)
            self.assertIn("+Проверено.",review["changes"][0]["diff"])
            self.assertEqual(original.read_text(encoding="utf8"),"Demo\n")
            self.assertTrue(manager.apply(snapshot.task_id,confirm=True,expected_revision=review["revision"])["ok"])
            self.assertEqual(original.read_text(encoding="utf8"),"Demo\nПроверено.\n")

    async def test_selected_version_survives_source_edit_and_is_read_only(self):
        from assistant_lab.tui.app import ChatApp
        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = str(uuid4())
        self.addCleanup(self.clean, store, owner)
        service = AssistantService(store)
        cid = service.new_conversation(owner).id
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            manager = SnapshotManager(root / "runs" / "sandboxes")
            snapshot = manager.create(project, mode="edit")
            service.bind_snapshot(owner, cid, snapshot.task_id, manager)
            external = root / "Тест файл.txt"
            external.write_text("first version", encoding="utf8")
            app = ChatApp(service, owner)
            app.snapshot_manager = manager
            async with app.run_test() as pilot:
                app.select_chat(cid)
                await app.sync_view()
                app.chat.field.value = "@"
                app.chat.field.cursor_position = 1
                picker = Mock(returncode=0)
                picker.communicate = AsyncMock(return_value=(str(external).encode("utf8"), b""))
                with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=picker)):
                    await pilot.press("tab")
                    await app.workers.wait_for_complete()
                first, = catalog(store, owner, cid)
                self.assertIn(first["id"], app.chat.field.value)
                self.assertIn("@/inputs/", app.chat.field.value)
                self.assertNotIn('"', app.chat.field.value)
                app.chat.field.value = "Прочитай @Тест"
                app.chat.field.cursor_position = len(app.chat.field.value)
                await pilot.press("tab", "enter")
                await pilot.pause()
            task, = store.list_tasks(owner)
            self.assertEqual(task.metadata["attachment_ids"], [first["id"]])
            external.write_text("second version", encoding="utf8")
            second = attach(store, owner, cid, external)
            self.assertNotEqual(second["id"], first["id"])
            other = service.new_conversation(owner).id
            service.bind_snapshot(owner, other, snapshot.task_id, manager)
            with self.assertRaises(StorageError):
                service.submit(owner, other, "read", {"attachment_ids":[first["id"]],"snapshot_revision":1})
            path = f"/inputs/{first['id']}/{external.name}"
            commands = iter([("read_file", {"path": path}), ("run_shell", {"command":
                f'test ! -e "/inputs/{second["id"]}" && ! (echo bad > "{path}")'})])
            observed = []
            def complete(messages, tools):
                if messages[-1]["role"] == "tool":
                    observed.append(json.loads(messages[-1]["content"]))
                command = next(commands, None)
                if command is None:
                    return {"role":"assistant","content":"Проверено"}
                name, args = command
                return {"role":"assistant","tool_calls":[{"id":name,"type":"function","function":{
                    "name": name, "arguments":json.dumps(args)}}]}
            gateway = Mock(max_tokens=1024,budget=TaskBudget())
            gateway.complete.side_effect = complete
            cfg = RuntimeConfig(root, {"ASSISTANT_API_KEY":"unused","ASSISTANT_DATABASE_URL":"unused"})
            with patch.object(RuntimeConfig, "gateway", return_value=gateway):
                result = service.tick(TaskExecutor(cfg,store),owner)
            self.assertEqual(result.status,"completed")
            self.assertEqual(observed[0]["content"],"first version")
            self.assertTrue(observed[1]["ok"],observed)
            self.assertEqual(external.read_text(encoding="utf8"),"second version")

    @staticmethod
    def clean(store, owner):
        with store.connection() as conn:
            for table in ("operations","messages","runs","tasks","conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s",(owner,))
