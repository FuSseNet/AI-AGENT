"""Persistent owner CLI. Channels submit to the same queue; a worker executes it."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .config import ConfigError
from .runtime import RuntimeConfig, build_service
from .storage import StorageError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--owner", default="local-owner", help="Локальный профиль, не удалённая аутентификация")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("db-init")
    sub.add_parser("session-new")
    history = sub.add_parser("history")
    history.add_argument("conversation")
    submit = sub.add_parser("submit")
    submit.add_argument("conversation")
    submit.add_argument("goal")
    mode = submit.add_mutually_exclusive_group()
    mode.add_argument("--project", type=Path, help="Только чтение проекта и отдельный отчёт")
    mode.add_argument("--snapshot", help="ID заранее отобранной рабочей копии")
    mode.add_argument("--remember", action="store_true", help="Явно сохранить заметку через embeddings")
    mode.add_argument("--recall", action="store_true", help="Найти заметки по смыслу")
    worker = sub.add_parser("worker")
    worker.add_argument("--once", action="store_true", required=True, help="Обработать одну задачу и выйти")
    sub.add_parser("tasks")
    get = sub.add_parser("task")
    get.add_argument("task_id")
    usage = sub.add_parser("usage")
    usage.add_argument("task_id")
    cancel = sub.add_parser("cancel", help="Отменить ещё не начатую задачу")
    cancel.add_argument("task_id")
    dashboard = sub.add_parser("dashboard", help="Вывести HTML снимок метаданных в stdout")
    dashboard.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        cfg = RuntimeConfig.read(args.root, args.env_file)
        service, executor = build_service(cfg)
        store = service.store
        if args.action == "db-init":
            store.initialize_schema()
            output = {"ok": True, "schema_version": 1}
        elif args.action == "session-new":
            output = asdict(service.new_conversation(args.owner))
        elif args.action == "history":
            output = service.history(args.owner, args.conversation)
        elif args.action == "submit":
            metadata = {"kind": "chat"}
            if args.project is not None:
                from .workflows import validate_project_roots
                source = validate_project_roots([args.project])[0]
                metadata = {"kind": "review", "project": str(source)}
            elif args.snapshot:
                from .sandbox import SnapshotManager
                SnapshotManager(cfg.root / "runs" / "sandboxes").load(args.snapshot)
                metadata = {"kind": "sandbox", "snapshot_id": args.snapshot}
            elif args.remember or args.recall:
                metadata = {"kind": "memory_add" if args.remember else "memory_find"}
            output = asdict(service.submit(args.owner, args.conversation, args.goal, metadata))
        elif args.action == "worker":
            task = service.tick(executor, owner_id=args.owner)
            output = asdict(task) if task else {"status": "idle"}
        elif args.action == "tasks":
            output = [asdict(task) for task in service.list_tasks(args.owner)]
        elif args.action == "task":
            output = asdict(store.get_task(args.owner, args.task_id))
        elif args.action == "cancel":
            output = asdict(store.cancel_queued(args.owner, args.task_id))
        elif args.action == "dashboard":
            from .dashboard import render_dashboard
            print(render_dashboard(store.dashboard(args.owner, args.limit)))
            return 0
        else:
            store.get_task(args.owner, args.task_id)  # Distinguish an empty usage from an absent task.
            output = store.usage(args.owner, args.task_id)
        print(json.dumps(output, ensure_ascii=False, default=str, indent=2))
        return 0
    except (ConfigError, StorageError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Операция не выполнена. Проверьте конфигурацию и журнал задачи; подробности с данными скрыты.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
