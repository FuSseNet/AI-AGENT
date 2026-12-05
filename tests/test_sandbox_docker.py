from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from assistant_lab.sandbox import APPROVED_IMAGE, CommandResult, DockerSandbox, SandboxError, SnapshotManager, _process
from assistant_lab.sandbox_tools import SandboxToolSet, WORKER


class DockerContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        source = self.root / "project"
        source.mkdir()
        (source / "README.md").write_text("hello\n", encoding="utf-8")
        self.manager = SnapshotManager(self.root / "snapshots")
        self.snapshot = self.manager.create(source, mode="edit")

    def fake_process(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[1:3] == ["image", "inspect"]:
            return CommandResult(0, "sha256:" + "a" * 64 + " linux\n", "")
        if argv[1] == "start":
            return CommandResult(0, '{"ok":true,"content":"hello\\n","bytes":6}', "")
        return CommandResult(0, "container-id\n", "")

    def test_command_has_only_work_mount_no_network_no_credentials_and_immutable_image(self):
        self.calls = []
        with patch("assistant_lab.sandbox._process", side_effect=self.fake_process):
            result = DockerSandbox(self.manager, self.snapshot.task_id).shell("pwd")
        self.assertTrue(result["ok"])
        create = next(argv for argv, _ in self.calls if argv[1] == "create")
        self.assertIn("--network=none", create)
        self.assertIn("--cap-drop=ALL", create)
        self.assertIn("--read-only", create)
        self.assertIn("--security-opt=no-new-privileges", create)
        self.assertIn("--pids-limit=64", create)
        self.assertIn("--memory=256m", create)
        self.assertIn("--user=10001:10001", create)
        self.assertIn("sha256:" + "a" * 64, create)
        mounts = [create[i+1] for i, x in enumerate(create) if x == "--mount"]
        self.assertEqual(mounts, [f"type=bind,source={self.snapshot.work},target=/work"])
        self.assertNotIn(str(self.snapshot.source), " ".join(create))
        self.assertNotIn("--privileged", create)
        self.assertTrue(any(argv[1:3] == ["rm", "-f"] for argv, _ in self.calls))

    def test_read_only_profile_uses_read_only_mount_and_hides_mutating_tools(self):
        readonly = self.manager.create(self.snapshot.source, mode="read")
        self.calls = []
        with patch("assistant_lab.sandbox._process", side_effect=self.fake_process):
            backend = DockerSandbox(self.manager, readonly.task_id)
            backend.shell("pwd", shell="pwsh")
        create = next(argv for argv, _ in self.calls if argv[1] == "create")
        self.assertTrue(create[create.index("--mount")+1].endswith(",readonly"))
        self.assertIn("pwsh", create)
        tools = SandboxToolSet(backend)
        names = {x["function"]["name"] for x in tools.definitions}
        self.assertNotIn("write_file", names)
        self.assertFalse(tools.execute("write_file", {"path": "README.md", "content": "x", "expected_sha256": "missing"})["ok"])

    def test_unavailable_image_never_runs_host_command_or_pulls_image(self):
        self.calls = []
        def absent(argv, **kwargs):
            self.calls.append(argv)
            return CommandResult(1, "", "not available")
        with patch("assistant_lab.sandbox._process", side_effect=absent), self.assertRaises(SandboxError):
            DockerSandbox(self.manager, self.snapshot.task_id).shell("touch DO_NOT_RUN")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1:3], ["image", "inspect"])
        self.assertNotIn("pull", self.calls[0])

    def test_worker_is_literal_fixed_code_and_arguments_are_stdin_data(self):
        compile(WORKER, "container-worker", "exec")
        self.calls = []
        with patch("assistant_lab.sandbox._process", side_effect=self.fake_process):
            result = SandboxToolSet(DockerSandbox(self.manager, self.snapshot.task_id)).execute("read_file", {"path": "README.md"})
        self.assertTrue(result["ok"])
        create = next(argv for argv, _ in self.calls if argv[1] == "create")
        self.assertIn(WORKER, create)
        payload = next(kwargs["data"] for argv, kwargs in self.calls if argv[1] == "start")
        value = json.loads(payload)
        self.assertEqual(value["arguments"]["path"], "README.md")
        self.assertEqual(value["mode"], "edit")
        self.assertNotIn("README.md", [a for a in create if a != WORKER])

    def test_read_budget_counts_repeated_successful_reads(self):
        self.calls = []
        with patch("assistant_lab.sandbox._process", side_effect=self.fake_process):
            tools = SandboxToolSet(DockerSandbox(self.manager, self.snapshot.task_id), read_budget=6)
            self.assertTrue(tools.execute("read_file", {"path": "README.md"})["ok"])
            self.assertEqual(tools.remaining_read_bytes, 0)
            before = len(self.calls)
            self.assertFalse(tools.execute("read_file", {"path": "README.md"})["ok"])
            self.assertEqual(len(self.calls), before)

    def test_unknown_parameters_and_profile_escalation_are_rejected(self):
        tools = SandboxToolSet(DockerSandbox(self.manager, self.snapshot.task_id))
        for name, args in [("run_shell", {"command": "pwd", "image": "evil"}),
                           ("read_file", {"path": "x", "mode": "edit"}),
                           ("apply", {"yes": True})]:
            self.assertFalse(tools.execute(name, args)["ok"])

    def test_bounded_process_drains_large_output_and_stops_on_timeout(self):
        # Unit test of controller subprocess plumbing; this is not a Docker proof.
        result = _process([sys.executable, "-c", "import sys;sys.stdout.write('x'*200000);sys.stdout.flush()"],
                          timeout=5, max_output=1024)
        self.assertTrue(result.output_limited)
        self.assertLessEqual(len(result.stdout.encode()), 1024)
        stopped = []
        result = _process([sys.executable, "-c", "import time;time.sleep(10)"],
                          timeout=0.1, stop=lambda: stopped.append(True))
        self.assertTrue(result.timed_out)
        self.assertEqual(stopped, [True])

    def test_cancellation_prevents_container_creation(self):
        cancel = threading.Event()
        cancel.set()
        with patch("assistant_lab.sandbox._process") as execute:
            result = DockerSandbox(self.manager, self.snapshot.task_id, cancel=cancel).shell("pwd")
        self.assertTrue(result["canceled"])
        execute.assert_not_called()


@unittest.skipUnless(os.environ.get("ASSISTANT_SANDBOX_DOCKER_TESTS") == "1",
                     "Opt-in: requires already running Docker and manually built sandbox image")
class RealDockerSandboxTests(unittest.TestCase):
    def test_agent_commits_and_reads_history_in_next_container(self):
        from assistant_lab.agent import AgentRunner
        from assistant_lab.events import EventLog

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "project"
            source.mkdir()
            (source / "README.md").write_text("original", encoding="utf-8")
            manager = SnapshotManager(root / "snapshots")
            snapshot = manager.create(source, mode="edit", git=True)
            tools = SandboxToolSet(DockerSandbox(manager, snapshot.task_id))
            calls = iter([("git_switch", {"branch": "demo", "create": True}),
                          ("write_file", {"path": "result.txt", "content": "done", "expected_sha256": "missing"}),
                          ("git_stage", {"path": "result.txt"}), ("git_commit", {"message": "Record result"}),
                          ("git_log", {})])
            observed = []

            class Model:
                def complete(self, messages, definitions):
                    if messages[-1]["role"] == "tool":
                        observed.append(json.loads(messages[-1]["content"]))
                    call = next(calls, None)
                    if call is None:
                        return {"role": "assistant", "content": "Готово."}
                    name, args = call
                    return {"role": "assistant", "tool_calls": [{"id": name, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}

            with manager.lease(snapshot.task_id):
                result = AgentRunner(Model(), tools, EventLog(root / "events.jsonl")).run("Создай коммит и проверь историю")
            self.assertEqual(result.status, "completed")
            self.assertEqual(len(observed), 5)
            self.assertTrue(all(r["ok"] for r in observed), observed)
            self.assertIn("Record result", observed[-1]["stdout"])
            self.assertIn("Initial snapshot", observed[-1]["stdout"])
            self.assertIn("result.txt", str(manager.diff(snapshot.task_id)))
            self.assertEqual([p.name for p in source.iterdir()], ["README.md"])
            readonly = manager.create(source, mode="read", git=True)
            backend = DockerSandbox(manager, readonly.task_id)
            self.assertTrue(SandboxToolSet(backend).execute("git_status", {})["ok"])
            self.assertFalse(backend.shell("git commit --allow-empty -m denied")["ok"])

    def test_real_bash_pwsh_file_tools_and_source_isolation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "project"
            source.mkdir()
            (source / "README.md").write_text("before\n", encoding="utf-8")
            (source / ".env").write_text("FAKE_TEST_SECRET=not-a-real-secret", encoding="utf-8")
            manager = SnapshotManager(root / "snapshots")
            snapshot = manager.create(source, mode="edit")
            backend = DockerSandbox(manager, snapshot.task_id)
            self.assertTrue(backend.shell("test ! -e /work/.env && test ! -e /profile.json && pwd")["ok"])
            isolated = backend.shell("python3 -c \"import os,socket; assert 'ASSISTANT_TEST_CANARY' not in os.environ; "
                                     "s=socket.socket(); s.settimeout(1); assert s.connect_ex(('1.1.1.1',80)) != 0\"")
            self.assertTrue(isolated["ok"], isolated)
            readonly_root = backend.shell("! touch /etc/assistant-sandbox-test 2>/dev/null")
            self.assertTrue(readonly_root["ok"], readonly_root)
            version = backend.shell("$PSVersionTable.PSVersion.Major", shell="pwsh")
            self.assertTrue(version["ok"], version)
            self.assertGreaterEqual(int(version["stdout"].strip()), 7)
            tools = SandboxToolSet(backend)
            read = tools.execute("read_file", {"path": "README.md"})
            self.assertTrue(read["ok"], read)
            changed = tools.execute("patch_file", {"path": "README.md", "expected_sha256": read["sha256"],
                                                    "old_text": "before", "new_text": "inside container"})
            self.assertTrue(changed["ok"], changed)
            self.assertEqual((source / "README.md").read_text(encoding="utf-8"), "before\n")
            self.assertIn("inside container", (snapshot.work / "README.md").read_text(encoding="utf-8"))
            self.assertTrue(manager.apply(snapshot.task_id, confirm=True)["ok"])
            self.assertEqual((source / "README.md").read_text(encoding="utf-8"), "inside container\n")
            timeout = DockerSandbox(manager, snapshot.task_id, timeout=1).shell("sleep 5")
            self.assertTrue(timeout["timed_out"], timeout)
            readonly = manager.create(source, mode="read")
            denied = DockerSandbox(manager, readonly.task_id).shell("echo changed > README.md")
            self.assertFalse(denied["ok"], denied)
            self.assertEqual((readonly.work / "README.md").read_text(encoding="utf-8"), "inside container\n")


if __name__ == "__main__":
    unittest.main()
