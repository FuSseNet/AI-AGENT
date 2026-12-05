"""Owner-operated snapshot/Docker commands, separate from the existing agent CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .sandbox import DockerSandbox, SandboxCleanupUnconfirmed, SandboxError, SnapshotManager, snapshot_root


DEFAULT_STORE = snapshot_root()


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Ассистент: изолированная рабочая копия проекта")
    result.add_argument("--store", type=Path, default=DEFAULT_STORE,
                        help="Каталог доверенных профилей и рабочих копий; не исходный проект")
    sub = result.add_subparsers(dest="action", required=True)
    preview = sub.add_parser("preview", help="Показать отбор файлов без копирования и Docker")
    preview.add_argument("source", type=Path)
    create = sub.add_parser("create", help="Создать snapshot; опция --git инициализирует репозиторий в Docker")
    create.add_argument("source", type=Path)
    create.add_argument("--mode", choices=("read", "edit"), default="read")
    create.add_argument("--task-id")
    create.add_argument("--git", action="store_true", help="Создать в Docker локальную историю выбранных файлов")
    for action in (preview, create):
        action.add_argument("--include", action="append", default=[],
                            help="Включить совпадающие относительные пути; можно повторять. * включает /.")
        action.add_argument("--exclude", action="append", default=[],
                            help="Дополнительно исключить путь/шаблон; можно повторять. Политику секретов не отменяет.")
    run = sub.add_parser("run", help="Выполнить команду только внутри подготовленного Docker sandbox")
    run.add_argument("task_id")
    run.add_argument("--shell", choices=("bash", "pwsh"), default="bash")
    run.add_argument("--timeout", type=int, default=30)
    run.add_argument("--command", required=True)
    diff = sub.add_parser("diff", help="Сравнить рабочую копию с исходником, если его исходный хеш сохранился")
    diff.add_argument("task_id")
    unlock = sub.add_parser("unlock", help="Снять оставшуюся после аварии lease; сначала убедитесь, что executor остановлен")
    unlock.add_argument("task_id")
    unlock.add_argument("--yes", action="store_true", help="Подтверждение владельца: активного executor нет")
    apply = sub.add_parser("apply", help="Явно перенести проверенные изменения в исходный проект")
    apply.add_argument("task_id")
    apply.add_argument("--yes", action="store_true", help="Подтверждение владельца на изменение исходника")
    apply.add_argument("--allow-new", action="store_true")
    apply.add_argument("--allow-delete", action="store_true")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        manager = SnapshotManager(args.store)
        if args.action == "preview":
            output = manager.preview(args.source, include=args.include, exclude=args.exclude)
        elif args.action == "create":
            snapshot = manager.create(args.source, mode=args.mode, task_id=args.task_id,
                                      include=args.include, exclude=args.exclude, git=args.git)
            output = {"task_id": snapshot.task_id, "mode": snapshot.mode,
                      "directory": str(snapshot.directory), "files": len(snapshot.baseline)}
        elif args.action == "run":
            with manager.lease(args.task_id):
                output = DockerSandbox(manager, args.task_id, timeout=args.timeout).shell(args.command, shell=args.shell)
        elif args.action == "diff":
            output = manager.diff(args.task_id)
        elif args.action == "unlock":
            output = manager.unlock(args.task_id, confirm=args.yes)
        else:
            output = manager.apply(args.task_id, confirm=args.yes, allow_new=args.allow_new,
                                   allow_delete=args.allow_delete)
        print("Ассистент — рабочая копия проекта")
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output.get("ok", True) else 1
    except SandboxCleanupUnconfirmed as error:
        print(str(error) + " Проверьте контейнер и только затем выполните unlock --yes.", file=sys.stderr)
        return 1
    except (SandboxError, OSError):
        print("Операция не выполнена: проверьте профиль, пути, конфликты, лимиты и Docker. "
              "Исходник не применяется автоматически.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Остановлено владельцем.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
