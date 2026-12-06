"""Persistent owner CLI. Channels submit to the same queue; a worker executes it."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import time
from threading import Event, Thread

from .config import ConfigError, load_env
from .service import AssistantService
from .runtime import RuntimeConfig, build_service
from .storage import PostgresStore, SCHEMA_VERSION, StorageError
from .workflows import WorkflowError


def interactive_chat(service, owner, conversation):
    cursor = 0
    stopped = Event()
    roles = {"user": "Вы", "assistant": "Ассистент"}

    def refresh():
        nonlocal cursor
        while not stopped.is_set():
            rows = service.store.messages_after(owner, conversation, cursor)
            for row in rows:
                if row["role"] in roles and row["content"]:
                    print(f"{roles[row['role']]}: {row['content']}", flush=True)
                cursor = row["sequence"]
            if len(rows) < 100:
                return

    def watch():
        while not stopped.wait(0.6):
            try:
                refresh()
            except StorageError:
                print("История временно недоступна. Повтор через 3 секунды.", file=sys.stderr)
                stopped.wait(3)

    refresh()
    print("Введите сообщение и нажмите Enter. Для выхода введите /exit.", flush=True)
    watcher = Thread(target=watch, daemon=True)
    watcher.start()
    try:
        while True:
            try:
                line = input().strip()
            except EOFError:
                break
            if line == "/exit":
                break
            if line:
                task = service.submit(owner, conversation, line, {"kind": "chat"})
                print(f"Принято: {task.id}", flush=True)
    finally:
        stopped.set()
        watcher.join()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--owner", default="local-owner", help="Локальный профиль, не удалённая аутентификация")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("db-init")
    sub.add_parser("session-new")
    chat = sub.add_parser("chat", help="Писать и читать сообщения в одном терминале")
    chat.add_argument("conversation")
    history = sub.add_parser("history")
    history.add_argument("conversation")
    history.add_argument("--follow", action="store_true")
    submit = sub.add_parser("submit")
    submit.add_argument("conversation")
    submit.add_argument("goal")
    submit.add_argument("--project", type=Path, action="append",
                        help="Разрешённый проект; повторять для workflow")
    mode = submit.add_mutually_exclusive_group()
    mode.add_argument("--auto-plan", action="store_true", help="Построить и выполнить план скиллов через очередь")
    mode.add_argument("--compare-projects", action="store_true", help="Обзоры 2–4 проектов и сравнение через очередь")
    mode.add_argument("--snapshot", help="ID заранее отобранной рабочей копии")
    mode.add_argument("--remember", action="store_true", help="Явно сохранить заметку через embeddings")
    mode.add_argument("--recall", action="store_true", help="Найти заметки по смыслу")
    worker = sub.add_parser("worker")
    cadence = worker.add_mutually_exclusive_group(required=True)
    cadence.add_argument("--once", action="store_true", help="Обработать одну задачу и выйти")
    cadence.add_argument("--loop", action="store_true", help="Ожидать и выполнять поручения")
    worker.add_argument("--smoke", action="store_true", help="Фиксированный ответ для отдельного владельца telegram-smoke")
    sub.add_parser("tasks")
    get = sub.add_parser("task")
    get.add_argument("task_id")
    usage = sub.add_parser("usage")
    usage.add_argument("task_id")
    cancel = sub.add_parser("cancel", help="Отменить задачу или запросить остановку текущей попытки")
    cancel.add_argument("task_id")
    answer = sub.add_parser("answer", help="Ответить на уточнение waiting_input с сохранением ID задачи")
    answer.add_argument("task_id")
    answer.add_argument("text")
    inputs = sub.add_parser("inputs", help="Показать уточнения и ответы владельца")
    inputs.add_argument("task_id")
    recover = sub.add_parser("recover", help="Отметить потерянные попытки прерванными без переисполнения")
    recover.add_argument("--include-legacy", action="store_true",
                         help="Также старые running без lease; сначала остановите прежние worker")
    dashboard = sub.add_parser("dashboard", help="Вывести HTML снимок метаданных в stdout")
    dashboard.add_argument("--limit", type=int, default=100)
    summary = sub.add_parser("idle-summary", help="вывести Markdown-сводку завершённых фоновых задач")
    summary.add_argument("--project", help="ID фонового профиля. По умолчанию выводятся все профили владельца.")
    args = parser.parse_args(argv)
    try:
        if args.action == "worker" and not args.smoke:
            cfg = RuntimeConfig.read(args.root, args.env_file)
            service, executor = build_service(cfg)
            store = service.store
        else:
            values = load_env(args.env_file or args.root / "deploy" / "assistant.env")
            store = PostgresStore(values.get("ASSISTANT_DATABASE_URL", ""))
            if args.action == "idle-summary":
                from .idle_summary import render_idle_summary
                print(render_idle_summary(store.idle_results(args.owner, args.project)))
                return 0
            service = AssistantService(store)
        if args.action == "db-init":
            store.initialize_schema()
            output = {"ok": True, "schema_version": SCHEMA_VERSION}
        elif args.action == "session-new":
            output = asdict(service.new_conversation(args.owner))
        elif args.action == "chat":
            return interactive_chat(service, args.owner, args.conversation)
        elif args.action == "history":
            if args.follow:
                cursor = 0
                while True:
                    rows = store.messages_after(args.owner, args.conversation, cursor)
                    for row in rows:
                        print(json.dumps(row, ensure_ascii=False), flush=True)
                        cursor = row["sequence"]
                    if not rows:
                        time.sleep(1)
            output = service.history(args.owner, args.conversation)
        elif args.action == "submit":
            metadata = {"kind": "chat"}
            if args.project and (args.snapshot or args.remember or args.recall):
                raise ConfigError("--project используется для обзора или workflow.")
            if args.auto_plan or args.compare_projects:
                from .workflow_tasks import workflow_metadata
                if args.auto_plan and len(args.goal) > 16_384:
                    raise ConfigError("Поручение планировщика ограничено 16384 символами.")
                metadata = workflow_metadata(args.project or [], "auto_plan" if args.auto_plan else "compare_projects")
            elif args.project is not None:
                from .workflows import validate_project_roots
                if len(args.project) != 1:
                    raise ConfigError("Для одного обзора нужен один --project; для цепочки укажи --auto-plan или --compare-projects.")
                source = validate_project_roots(args.project)[0]
                metadata = {"kind": "review", "project": str(source)}
            elif args.snapshot:
                from .sandbox import SnapshotManager, snapshot_root
                SnapshotManager(snapshot_root(args.root.absolute())).load(args.snapshot)
                metadata = {"kind": "sandbox", "snapshot_id": args.snapshot}
            elif args.remember or args.recall:
                metadata = {"kind": "memory_add" if args.remember else "memory_find"}
            output = asdict(service.submit(args.owner, args.conversation, args.goal, metadata))
        elif args.action == "worker":
            if args.smoke:
                if args.owner != "telegram-smoke":
                    raise ConfigError("Для --smoke укажите --owner telegram-smoke.")
                def executor(task, history):
                    return "Получено (тест без LLM)."
            if args.loop:
                unavailable = False
                while True:
                    try:
                        task = service.tick(executor, owner_id=args.owner)
                        if unavailable:
                            print("Соединение с очередью восстановлено.", file=sys.stderr, flush=True)
                        unavailable = False
                        if task is None:
                            time.sleep(1)
                    except StorageError:
                        if not unavailable:
                            print("Очередь временно недоступна. Worker повторит подключение; действия не переигрываются.",
                                  file=sys.stderr, flush=True)
                        unavailable = True
                        time.sleep(3)
            task = service.tick(executor, owner_id=args.owner)
            output = asdict(task) if task else {"status": "idle"}
        elif args.action == "tasks":
            output = [asdict(task) for task in service.list_tasks(args.owner)]
        elif args.action == "task":
            output = asdict(store.get_task(args.owner, args.task_id))
        elif args.action == "cancel":
            output = asdict(service.cancel(args.owner, args.task_id))
        elif args.action == "answer":
            output = asdict(service.answer(args.owner, args.task_id, args.text))
        elif args.action == "inputs":
            output = store.task_inputs(args.owner, args.task_id)
        elif args.action == "recover":
            from .runtime import recover_lost_task
            output = [{**asdict(task), "container_cleanup": recover_lost_task(task)}
                      for task in service.recover(args.owner, include_legacy=args.include_legacy)]
        elif args.action == "dashboard":
            from .dashboard import render_dashboard
            print(render_dashboard(store.dashboard(args.owner, args.limit)))
            return 0
        else:
            store.get_task(args.owner, args.task_id)  # Distinguish an empty usage from an absent task.
            output = store.usage(args.owner, args.task_id)
        print(json.dumps(output, ensure_ascii=False, default=str, indent=2))
        return 0
    except KeyboardInterrupt:
        return 130
    except (ConfigError, StorageError, WorkflowError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Операция не выполнена. Проверьте конфигурацию и журнал задачи; подробности с данными скрыты.", file=sys.stderr)
        return 2
    finally:
        # A one-shot CLI must flush finished spans before its process exits.
        if "executor" in locals() and hasattr(executor, "tracing"):
            executor.tracing.force_flush()


if __name__ == "__main__":
    raise SystemExit(main())
