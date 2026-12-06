"""Prepare private desktop Google Calendar settings; no OAuth or HTTP calls."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.configure_web_search import SetupError, _directory, _read, _updated, _values, _write


def configure(root: Path = ROOT, *, client_file: Path | None = None,
              replace_client: bool = False) -> dict:
    from cryptography.fernet import Fernet

    root = Path(os.path.abspath(root))
    deploy = root / "deploy"
    _directory(deploy)
    profile = deploy / "assistant.env"
    text, original = _read(profile)
    values = _values(text)
    key_path = deploy / "google-calendar.key"
    target = deploy / "google-calendar.client.json"
    if os.path.lexists(key_path):
        key_text, _ = _read(key_path)
        key = key_text.strip().encode("ascii")
        Fernet(key)  # Validate the existing key; never replace it automatically.
    else:
        key = Fernet.generate_key()

    imported = None
    target_original = _read(target)[1] if os.path.lexists(target) else None
    if client_file is not None:
        from assistant_lab.google_calendar_auth import load_desktop_client

        imported = load_desktop_client(Path(os.path.abspath(client_file)), require_private=False)
        if target_original is not None and not replace_client:
            previous = load_desktop_client(target)
            if previous != imported:
                raise SetupError("An OAuth client already exists; use --replace-client for an intentional replacement.")
        imported = json.dumps(imported, ensure_ascii=False, indent=2) + "\n"

    updates = {
        "ASSISTANT_GOOGLE_CALENDAR_ENABLED": "true",
        "ASSISTANT_GOOGLE_CALENDAR_CLIENT_FILE": "deploy/google-calendar.client.json",
        "ASSISTANT_GOOGLE_CALENDAR_KEY_FILE": "deploy/google-calendar.key",
    }
    for name in ("ASSISTANT_GOOGLE_CALENDAR_CLIENT_FILE", "ASSISTANT_GOOGLE_CALENDAR_KEY_FILE"):
        if values.get(name) and values[name] != updates[name]:
            raise SetupError("The profile uses custom credential paths; keep them or migrate them explicitly.")
    # Validate all inputs before writing. Each file is replaced atomically.
    changed = False
    if not os.path.lexists(key_path):
        changed |= _write(key_path, key.decode("ascii") + "\n", None)
    if imported is not None:
        changed |= _write(target, imported, target_original)
    changed |= _write(profile, _updated(text, updates), original)
    return {"changed": changed, "client_present": target.is_file()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--client-file", type=Path, help="Downloaded OAuth Desktop app JSON; never paste tokens")
    parser.add_argument("--replace-client", action="store_true", help="Replace an existing client and reconnect accounts")
    args = parser.parse_args(argv)
    try:
        result = configure(args.root, client_file=args.client_file, replace_client=args.replace_client)
    except ModuleNotFoundError:
        print('Установите зависимости: python -m pip install -e ".[google-calendar]"')
        return 2
    except Exception:
        # OAuth/client/crypto errors may contain private values. Do not print them.
        print("Не удалось подготовить Google Calendar. Проверьте приватный профиль, права и Desktop app JSON.")
        print("Существующий OAuth-клиент меняется только с --replace-client. Секреты не выводятся.")
        return 1
    print("Профиль Google Calendar подготовлен." if result["changed"] else "Профиль Google Calendar уже подготовлен.")
    if not result["client_present"]:
        print("Добавьте OAuth Desktop app JSON через --client-file PATH; инструкция: docs/GOOGLE_CALENDAR.md.")
    print("Перезапустите worker и TUI. Ctrl+P → Google Calendar → Подключить.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
