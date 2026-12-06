from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
from queue import Queue
from tempfile import mkdtemp
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

from textual.widgets import Input

from assistant_lab import __main__ as cli
from assistant_lab import idle
from assistant_lab.config import load_env
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore
from assistant_lab.tui.app import ChatApp


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def submit_from_tui(service, owner, env_file):
    app = ChatApp(service, owner, env_file=env_file)
    goal = "Reply with IDLE_PRIORITY_OK."
    async with app.run_test() as pilot:
        await pilot.press("ctrl+n")
        field = app.query_one("#message", Input)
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=Path("deploy/assistant.env"))
    parser.add_argument("--owner", default="manual-check")
    parser.add_argument("--evidence-parent", type=Path, default=Path("runs/study-planner-e2e"))
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    env_file = args.env_file.resolve()
    owner = f"{args.owner}-{uuid4().hex[:8]}"
    store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
    evidence_parent = args.evidence_parent.resolve()
    evidence_parent.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="idle-priority-", dir=evidence_parent))
    print(f"Evidence directory: {root}", flush=True)
    print(f"Owner: {owner}. Model: {'scripted fixture' if args.fixture else 'configured gateway'}.", flush=True)

    ready = Event()
    release = Event()
    finished = Event()
    outcome = Queue()
    staged = []
    task_id = None
    original_stage = idle._stage_view

    @contextmanager
    def hold_first_publication(catalog, name, rule, run_id, result, demo):
        with original_stage(catalog, name, rule, run_id, result, demo) as view:
            require((view / "view.json").is_file() and (view / "report.md").is_file(),
                    "Staged view bundle is incomplete.")
            staged.append((name, run_id))
            if len(staged) == 1:
                print(f"Publication paused after preparing: {name}", flush=True)
                ready.set()
                require(release.wait(30), "Timed out waiting for TUI submission.")
            elif len(staged) == 2:
                require(task_id is not None, "Idle resumed without a TUI task.")
                task = store.get_task(owner, task_id)
                require(task.status == "completed" and task.run_id is not None,
                        f"Idle resumed before the task completed: {task.status}, {task.error_code}.")
                first_name, first_run = staged[0]
                require((name, run_id) == (first_name, first_run), "Restart started a new background attempt.")
                first_events = events_for(root, first_run)
                require("idle_deferred" in first_events and "idle_resumed" in first_events
                        and "idle_published" not in first_events, "The saved attempt was not resumed.")
                require(not (catalog / first_name).exists(),
                        "The deferred attempt left a published view.")
                print(f"Verified idle_deferred, then task {task.id} completed, then prepared {name}.", flush=True)
            yield view

    def worker(*options):
        try:
            outcome.put(cli.main(["--idle", "--owner", owner, "--env-file", str(env_file), *options]))
        except BaseException as error:
            outcome.put(error)
        finally:
            finished.set()
            ready.set()

    def check_worker():
        exit_result = outcome.get_nowait()
        if isinstance(exit_result, BaseException):
            raise exit_result
        require(exit_result == 0, f"Idle exited with status {exit_result}.")

    with ExitStack() as patches:
        patches.enter_context(patch.object(cli, "ROOT", root))
        patches.enter_context(patch.object(idle, "_stage_view", hold_first_publication))
        if args.fixture:
            fixture = idle.IdleDemoModel()

            def complete(_gateway, messages, tools):
                if any(tool["function"]["name"] == "list_work" for tool in tools):
                    return fixture.complete(messages, tools)
                return {"role": "assistant", "content": "IDLE_PRIORITY_OK"}

            patches.enter_context(patch.object(cli.GatewayClient, "complete", complete))
            patches.enter_context(patch.dict(os.environ, {
                "ASSISTANT_GATEWAY_URL": "http://127.0.0.1:8000/v1",
                "ASSISTANT_MODEL": "idle-priority-fixture",
                "ASSISTANT_API_KEY": "fixture",
                "ASSISTANT_EMBEDDING_MODEL": "",
            }))
        else:
            config = load_env(env_file)
            require(config.get("ASSISTANT_GATEWAY_URL") and config.get("ASSISTANT_MODEL"),
                    "Set ASSISTANT_GATEWAY_URL and ASSISTANT_MODEL in the selected gateway profile.")

        worker_thread = Thread(target=worker, daemon=True)
        worker_thread.start()
        try:
            require(ready.wait(180), "Idle did not prepare a view within 180 seconds.")
            if finished.is_set():
                check_worker()
                raise RuntimeError("Idle exited before the first publication attempt.")
            task_id = asyncio.run(submit_from_tui(AssistantService(store), owner, env_file))
        finally:
            release.set()
        require(finished.wait(240), "The first worker did not finish after serving the owner task.")
        check_worker()
        paused, = [row for row in store.dashboard(owner) if row["kind"] == "idle"]
        require((paused["status"], paused["reason"], paused["attempt"]) == ("paused", "owner_priority", 1),
                "The dashboard did not retain the paused background task.")
        finished.clear()
        Thread(target=worker, args=("--idle-interval", "1"), daemon=True).start()
        require(finished.wait(240), "The restarted worker did not finish.")
        check_worker()

    require(len(staged) >= 2, "Idle did not retry publication after the TUI task.")
    view_name, published_run = staged[1]
    require("idle_published" in events_for(root, published_run), "The resumed run did not publish.")
    resumed, = [row for row in store.dashboard(owner) if row["id"] == paused["id"]]
    require((resumed["status"], resumed["attempt"]) == ("completed", 1),
            "The dashboard did not retain the identity of the completed background task.")
    require([entry["status"] for entry in resumed["attempts"][0]["transitions"]]
            == ["running", "paused", "running", "completed"], "The dashboard lost the attempt history.")
    target = root / "study_planner" / "views" / view_name
    require((target / "view.json").is_file() and (target / "report.md").is_file(),
            "The resumed run did not publish both files.")
    print(f"PASS: TUI task {task_id} completed and Study Planner published {target}", flush=True)


if __name__ == "__main__":
    main()
