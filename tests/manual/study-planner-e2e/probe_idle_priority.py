from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from html import escape
import json
from multiprocessing import get_context
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from assistant_lab import __main__ as cli
from assistant_lab import idle
from assistant_lab.config import load_env
from assistant_lab.idle_profile import load_idle_profile
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore
from assistant_lab.tui.app import ChatApp
from assistant_lab.tui.composer import ChatInput


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def submit_from_tui(service, owner, env_file):
    app = ChatApp(service, owner, env_file=env_file)
    goal = "Reply with IDLE_PRIORITY_OK."
    async with app.run_test() as pilot:
        await pilot.press("ctrl+n")
        field = app.query_one("#message", ChatInput)
        field.value = goal
        field.focus()
        await pilot.press("enter")
        await pilot.pause()
        tasks = await asyncio.to_thread(service.list_tasks, owner)
    require(len(tasks) == 1, "TUI did not enqueue exactly one task.")
    task = tasks[0]
    require(task.goal == goal and task.metadata.get("source") == "tui", "Unexpected task source or goal.")
    require(task.status == "queued", f"Task was {task.status} while publication was held.")
    print(f"TUI submission: {task.id}, {task.status}", flush=True)
    return task.id


def events_for(root, run_id):
    return [
        json.loads(line)["event"]
        for line in (root / "runs" / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def run_worker(root, owner, env_file, profile, fixture, hold=None):
    original_stage = idle._stage_view

    @contextmanager
    def hold_publication(catalog, name, rule, run_id, result, demo):
        ready, release = hold
        with original_stage(catalog, name, rule, run_id, result, demo) as view:
            require((view / "view.json").is_file() and (view / "report.md").is_file(),
                    "Staged view bundle is incomplete.")
            print(f"Publication paused after preparing: {name}, PID {os.getpid()}", flush=True)
            ready.set()
            require(release.wait(90), "Timed out waiting for TUI submission.")
            yield view

    with ExitStack() as patches:
        patches.enter_context(patch.object(cli, "ROOT", root))
        if hold is not None:
            patches.enter_context(patch.object(idle, "_stage_view", hold_publication))
        if fixture:
            model = idle.IdleDemoModel()

            def complete(_gateway, messages, tools):
                if any(tool["function"]["name"] == "list_work" for tool in tools):
                    return model.complete(messages, tools)
                return {"role": "assistant", "content": "IDLE_PRIORITY_OK"}

            patches.enter_context(patch.object(cli.GatewayClient, "complete", complete))
            patches.enter_context(patch.dict(os.environ, {
                "ASSISTANT_GATEWAY_URL": "http://127.0.0.1:8000/v1",
                "ASSISTANT_MODEL": "idle-priority-fixture",
                "ASSISTANT_API_KEY": "fixture",
                "ASSISTANT_EMBEDDING_MODEL": "",
            }))
        raise SystemExit(cli.main(["--idle", "--owner", owner, "--env-file", str(env_file),
                                   "--idle-profile", str(profile)]))


@contextmanager
def worker_process(context, root, owner, env_file, profile, fixture, hold=None):
    worker = context.Process(target=run_worker, args=(root, owner, env_file, profile, fixture, hold))
    worker.start()
    try:
        yield worker
    finally:
        if worker.is_alive():
            worker.terminate()
        worker.join()
        worker.close()


def check_worker(worker, timeout):
    worker.join(timeout)
    require(worker.exitcode == 0, f"Worker PID {worker.pid} exit status: {worker.exitcode}.")


def wait_for_publication(worker, ready):
    deadline = monotonic() + 180
    while not ready.wait(0.1):
        require(worker.is_alive(), f"Worker exited before preparing the view: {worker.exitcode}.")
        require(monotonic() < deadline, "Idle did not prepare a view within 180 seconds.")


def dashboard_row(store, owner):
    row, = [item for item in store.dashboard(owner) if item["kind"] == "idle"]
    return row


def save_dashboard(root, owner, env_file, row, history):
    output = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "assistant_lab.application_cli", "--env-file", str(env_file),
         "--owner", owner, "dashboard"],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    ).stdout
    (root / "dashboard.html").write_text(output, encoding="utf-8")
    rendered = next((part for part in output.split("<tr>") if f'<td>{row["id"]}</td>' in part), "")
    require("Фоновая (idle)" in rendered and "<summary>Попытки</summary>" in rendered,
            "The HTML dashboard did not render the background attempt.")
    position = rendered.index("<summary>Попытки</summary>")
    for transition in history:
        label = f'{transition["time"]} · {transition["status"]}'
        if transition.get("reason"):
            label += f' · {transition["reason"]}'
        position = rendered.find(f"<li>{escape(label)}</li>", position)
        require(position >= 0, "The HTML dashboard did not render transitions in order.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=Path("deploy/assistant.env"))
    parser.add_argument("--owner", default="manual-check")
    parser.add_argument("--evidence-parent", type=Path, default=Path("runs/study-planner-e2e"))
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    env_file = args.env_file.resolve()
    owner = f"{args.owner}-{uuid4().hex[:8]}"
    database = os.environ["ASSISTANT_TEST_DATABASE_URL"]
    os.environ["ASSISTANT_DATABASE_URL"] = database
    if not args.fixture:
        config = load_env(env_file)
        require(config.get("ASSISTANT_GATEWAY_URL") and config.get("ASSISTANT_MODEL"),
                "Set ASSISTANT_GATEWAY_URL and ASSISTANT_MODEL in the selected gateway profile.")
    store = PostgresStore(database)
    evidence_parent = args.evidence_parent.resolve()
    evidence_parent.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="idle-priority-", dir=evidence_parent))
    settings = load_idle_profile(None, demo=False)
    goal = settings.goals[0]
    target = root / settings.catalog / goal.target
    profile = root / "idle-profile.json"
    goal_settings = asdict(goal)
    del goal_settings["target"]
    profile.write_text(json.dumps({**asdict(settings), "goals": {goal.target: goal_settings}}), encoding="utf-8")
    print(f"Evidence directory: {root}", flush=True)
    print(f"Owner: {owner}. Model: {'scripted fixture' if args.fixture else 'configured gateway'}.", flush=True)

    context = get_context("spawn")
    ready = context.Event()
    release = context.Event()
    worker_args = (owner, env_file, profile, args.fixture)
    with worker_process(context, root, *worker_args, hold=(ready, release)) as first:
        wait_for_publication(first, ready)
        running = dashboard_row(store, owner)
        require((running["status"], running["attempt"]) == ("running", 1), "The first attempt was not running.")
        run_id = running["attempts"][0]["run_id"]
        parallel_root = root / "parallel-worker"
        parallel_root.mkdir()
        # A separate root gives this process its own filesystem lock. The shared lock is in PostgreSQL.
        with worker_process(context, parallel_root, *worker_args) as concurrent:
            check_worker(concurrent, 30)
        require(dashboard_row(store, owner) == running and not (parallel_root / settings.catalog).exists(),
                "The parallel worker changed the in-progress attempt.")
        task_id = asyncio.run(submit_from_tui(AssistantService(store), owner, env_file))
        release.set()
        check_worker(first, 240)

    task = store.get_task(owner, task_id)
    require(task.status == "completed" and task.run_id is not None,
            f"The owner task did not complete: {task.status}, {task.error_code}.")
    paused = dashboard_row(store, owner)
    require((paused["id"], paused["status"], paused["reason"], paused["attempt"],
             paused["attempts"][0]["run_id"]) == (running["id"], "paused", "owner_priority", 1, run_id),
            "The dashboard did not retain the paused background attempt.")
    paused_events = events_for(root, run_id)
    require(paused_events.count("idle_deferred") == 1 and "idle_published" not in paused_events
            and not target.exists(), "The deferred attempt left a published view.")
    print(f"Verified idle_deferred, then TUI task {task.id} completed.", flush=True)

    with worker_process(context, root, *worker_args) as restarted:
        check_worker(restarted, 240)
    resumed = dashboard_row(store, owner)
    attempt, = resumed["attempts"]
    require((resumed["id"], resumed["status"], resumed["attempt"], attempt["run_id"])
            == (running["id"], "completed", 1, run_id), "Restart started a new background attempt.")
    history = attempt["transitions"]
    require([entry["status"] for entry in history] == ["running", "paused", "running", "completed"],
            "The dashboard lost the attempt history.")
    events = events_for(root, run_id)
    require(events.count("idle_resumed") == 1 and events.count("idle_published") == 1
            and events.count("gateway_request") == paused_events.count("gateway_request"),
            "The saved proposal was not resumed and published exactly once.")
    save_dashboard(root, owner, env_file, resumed, history)

    artifacts = [target / "view.json", target / "report.md"]
    original = [(file.read_bytes(), file.stat().st_mtime_ns) for file in artifacts]
    require(run_id in original[1][0].decode("utf-8"), "The report lost the ID of the published attempt.")
    with worker_process(context, root, *worker_args) as repeated:
        check_worker(repeated, 30)
    require(dashboard_row(store, owner) == resumed and events_for(root, run_id) == events,
            "The repeated launch changed the completed attempt.")
    require([(file.read_bytes(), file.stat().st_mtime_ns) for file in artifacts] == original,
            "The repeated launch modified the published files.")
    print(f"PASS: TUI task {task_id} completed and Study Planner published {target}", flush=True)
    print(f"Idle task {resumed['id']}, attempt 1, run {run_id}. Dashboard: {root / 'dashboard.html'}", flush=True)


if __name__ == "__main__":
    main()
