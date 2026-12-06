"""Prepare and verify a Study Planner patch in a disposable Git-based snapshot."""

from contextlib import contextmanager
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .agent import AgentRunner, SYSTEM_PROMPT
from .idle_profile import PATCH_PATHS, PATCH_TEST
from .owner import prepare_context
from .sandbox import DockerSandbox, SandboxError, SnapshotManager


MAX_PATCH = 16 * 1024
MAX_SOURCE = 32 * 1024

# The controller supplies this script to the read-only container. Candidate
# code runs in a child process and cannot alter the test script or fixture.
OVERDUE_TEST = b"""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

tasks = [
    dict(title="Tomorrow", subject="Physics", due="2026-03-02", status="open"),
    dict(title="DoneYesterday", subject="History", due="2026-02-28", status="done"),
    dict(title="Today", subject="Math", due="2026-03-01", status="open"),
    dict(title="Yesterday", subject="English", due="2026-02-28", status="open"),
]

def run(tasks, *args):
    with TemporaryDirectory() as directory:
        fixture = Path(directory) / "tasks.json"
        fixture.write_text(json.dumps(tasks), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", "-m", "study_planner", "--tasks", str(fixture), *args],
            capture_output=True, encoding="utf-8", timeout=4,
        )

def check(tasks, as_of, expected):
    result = run(tasks, "--view", "overdue", "--as-of", as_of)
    if result.returncode or result.stderr or result.stdout.splitlines() != expected:
        raise SystemExit(1)

yesterday = "2026-02-28  English  Yesterday  [open]"
today = "2026-03-01  Math  Today  [open]"
check(tasks, "2026-03-01", [yesterday])
check(list(reversed(tasks)), "2026-03-01", [yesterday])
check(tasks, "2026-03-02", [yesterday, today])
check(tasks, "2026-02-28", ["\\u0417\\u0430\\u0434\\u0430\\u043d\\u0438\\u0439 \\u043d\\u0435\\u0442."])
if not run(tasks, "--view", "overdue", "--as-of", "2026-02-30").returncode:
    raise SystemExit(1)
if not run(tasks, "--view", "overdue").returncode:
    raise SystemExit(1)
result = run(tasks, "--view", "all")
if result.returncode or len(result.stdout.splitlines()) != len(tasks):
    raise SystemExit(1)
print("study-planner-overdue: PASS")
"""


class PatchRejected(Exception):
    """Uses a fixed reason code suitable for the attempt journal."""


def _git(directory, *args, data=None):
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=directory, input=data, capture_output=True, timeout=10,
    )


@contextmanager
def patch_snapshot(source, base):
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base):
        raise PatchRejected("snapshot_failed")
    tree = _git(source, "ls-tree", "-z", base, "--", *PATCH_PATHS)
    if tree.returncode:
        raise PatchRejected("snapshot_failed")
    blobs = {}
    for entry in tree.stdout.rstrip(b"\0").split(b"\0"):
        match = re.fullmatch(rb"100(?:644|755) blob ([a-f0-9]{40}|[a-f0-9]{64})\t(.*)", entry)
        if match is None:
            raise PatchRejected("snapshot_failed")
        object_id, name = match.groups()
        blobs[name] = object_id.decode("ascii")
    if blobs.keys() != {path.encode("ascii") for path in PATCH_PATHS}:
        raise PatchRejected("snapshot_failed")
    with TemporaryDirectory(prefix="study-planner-patch-") as directory:
        root = Path(directory)
        baseline = root / "base"
        baseline.mkdir()
        for name in PATCH_PATHS:
            result = _git(source, "cat-file", "blob", blobs[name.encode("ascii")])
            if result.returncode or not 0 < len(result.stdout) <= MAX_SOURCE:
                raise PatchRejected("snapshot_failed")
            path = baseline / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(result.stdout)
        manager = SnapshotManager(root / "snapshots")
        # Docker mounts this snapshot read-only. Only the controller applies the diff.
        snapshot = manager.create(baseline, mode="read")
        yield snapshot, manager


def _patch_paths(snapshot, patch, allowed):
    if not patch.startswith(b"diff --git ") or any(
        line.startswith((b"old mode ", b"new mode ", b"new file mode ", b"deleted file mode ",
                         b"rename ", b"copy ", b"GIT binary patch"))
        for line in patch.splitlines()
    ):
        raise PatchRejected("invalid_patch")
    result = _git(snapshot.work, "apply", "--numstat", "-z", "-", data=patch)
    if result.returncode or not result.stdout.endswith(b"\0"):
        raise PatchRejected("invalid_patch")
    paths = []
    for record in result.stdout[:-1].split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3 or not all(field.isdigit() for field in fields[:2]):
            raise PatchRejected("invalid_patch")
        if fields[2] not in {name.encode() for name in allowed}:
            raise PatchRejected("path_not_allowed")
        paths.append(fields[2].decode())
    if len(set(paths)) != len(paths):
        raise PatchRejected("invalid_patch")
    return sorted(paths)


class PatchTools:
    definitions = [{"type": "function", "function": {
        "name": "propose_patch",
        "description": "Предложить один unified diff с заголовками Git.",
        "strict": True,
        "parameters": {"type": "object", "properties": {"diff": {"type": "string"}},
                       "required": ["diff"], "additionalProperties": False},
    }}]

    def __init__(self, snapshot, allowed):
        self.snapshot = snapshot
        self.allowed = allowed
        self.proposal = None
        self.reason = "missing_proposal"

    def execute(self, name, arguments):
        if name != "propose_patch" or set(arguments) != {"diff"} or self.proposal is not None:
            return {"ok": False, "error": "invalid_proposal"}
        value = arguments["diff"]
        if not isinstance(value, str) or not 0 < len(value) <= MAX_PATCH or "\0" in value or "\r" in value:
            return {"ok": False, "error": "invalid_patch"}
        try:
            patch = (value.rstrip("\n") + "\n").encode("utf-8")
            if len(patch) > MAX_PATCH:
                raise PatchRejected("invalid_patch")
            paths = _patch_paths(self.snapshot, patch, self.allowed)
            check = _git(self.snapshot.work, "apply", "--check", "--whitespace=error", "-", data=patch)
            if check.returncode:
                raise PatchRejected("invalid_patch")
        except (PatchRejected, UnicodeError, OSError, subprocess.SubprocessError) as error:
            self.reason = str(error) if isinstance(error, PatchRejected) else "invalid_patch"
            return {"ok": False, "error": self.reason}
        self.proposal = patch, paths
        return {"ok": True, "status": "paths_checked"}


def propose_patch(model, goal, snapshot, allowed, log, run_id, busy, *, max_steps, max_calls, context_tokens):
    tools = PatchTools(snapshot, allowed)
    scope = ", ".join(allowed)
    prompt = (SYSTEM_PROMPT + "\nПредложи Python-патч в инструменте propose_patch. "
              "Если пути или формат отклонены, исправь diff. После принятия заверши ответ. "
              f"Допустимые пути: {scope}. Используй git diff с префиксами a/ и b/.")
    runner = AgentRunner(model, tools, log, should_yield=busy, max_steps=max_steps,
                         max_tool_calls=max_calls, system_prompt=prompt,
                         context_manager=prepare_context(model, run_id, log, context_tokens))
    sources = "\n\n".join(f"{name}\n{(snapshot.work / name).read_text(encoding='utf-8')}" for name in PATCH_PATHS)
    result = runner.run(goal.description + "\n" + "\n".join(goal.acceptance), context_data=sources)
    if result.status == "yielded":
        return None
    if result.status != "completed":
        raise PatchRejected("model_failed" if result.status == "failed" else result.status)
    if tools.proposal is None:
        raise PatchRejected(tools.reason)
    return tools.proposal


def check_patch(snapshot, manager, patch, paths, busy, log):
    result = _git(snapshot.work, "apply", "--whitespace=error", "-", data=patch)
    if result.returncode:
        raise PatchRejected("invalid_patch")
    diff = manager.diff(snapshot.task_id)
    changes = diff["changes"]
    if (diff["excluded_work_paths"] or [change["path"] for change in changes] != paths
            or any(change["kind"] != "modified" or change["conflict"] for change in changes)):
        raise PatchRejected("path_not_allowed")
    log.emit("idle_patch_paths_checked", count=len(changes))
    if busy():
        return False
    try:
        result = DockerSandbox(manager, snapshot.task_id, timeout=60).execute(list(PATCH_TEST), OVERDUE_TEST)
    except SandboxError:
        raise PatchRejected("sandbox_unavailable") from None
    if (result.exit_code != 0 or result.timed_out or result.output_limited or result.canceled
            or result.stdout.strip() != "study-planner-overdue: PASS"):
        raise PatchRejected("tests_failed")
    if manager.diff(snapshot.task_id) != diff:
        raise PatchRejected("snapshot_changed")
    log.emit("idle_patch_tests_passed", ok=True)
    return True


def prepare_patch(source, base, goal, allowed, model_factory, saved_diff, log, run_id, busy, **runner_options):
    with patch_snapshot(source, base) as (snapshot, manager):
        if saved_diff is None:
            proposal = propose_patch(model_factory(), goal, snapshot, allowed, log, run_id, busy, **runner_options)
        else:
            tools = PatchTools(snapshot, allowed)
            if not tools.execute("propose_patch", {"diff": saved_diff})["ok"]:
                raise PatchRejected("checkpoint_invalid")
            proposal = tools.proposal
        if proposal is None:
            return None
        patch, paths = proposal
        return proposal if check_patch(snapshot, manager, patch, paths, busy, log) else None
