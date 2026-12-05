import argparse
from pathlib import Path
import sys

from ..config import ConfigError, load_env
from ..service import AssistantService
from ..storage import PostgresStore, StorageError


def main():
    parser = argparse.ArgumentParser(description="Чаты учебного агента")
    parser.add_argument("--env-file", type=Path, default=Path("deploy/assistant.env"))
    parser.add_argument("--owner", default="local-owner")
    parser.add_argument("--mock", action="store_true", help="Отдельный тестовый профиль и автоматические ответы без LLM")
    args = parser.parse_args()
    try:
        from .app import ChatApp
        store = PostgresStore(load_env(args.env_file).get("ASSISTANT_DATABASE_URL", ""))
        store.initialize_schema()
        owner = "mock:" + args.owner if args.mock else args.owner
        ChatApp(AssistantService(store), owner, mock=args.mock).run()
    except ModuleNotFoundError:
        print('Установите зависимости: python -m pip install -e ".[tui]"', file=sys.stderr)
        return 2
    except (ConfigError, StorageError) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
