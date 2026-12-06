"""Prepare private SearXNG settings without Docker, search or model requests.

Only deploy/.env, deploy/assistant.env and deploy/searxng/settings.yml are written.
The root .env is never opened. Existing unrelated lines and secrets are preserved.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
CONTACT = "https://github.com/FuSseNet/AI-AGENT/issues"
_LIMIT = 65_536


class SetupError(ValueError):
    """Fixed safe diagnostics; never include private file contents."""


def _directory(path: Path) -> None:
    for folder in [*reversed(path.parents), path]:
        info = folder.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise SetupError("Configuration directories must not be links or reparse points.")


def _read(path: Path) -> tuple[str, bytes]:
    _directory(path.parent)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _LIMIT
            or stat.S_ISLNK(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400):
        raise SetupError("Configuration must be a regular file without links, up to 64 KiB.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if ((opened.st_ino, opened.st_dev) != (before.st_ino, before.st_dev)
                or opened.st_nlink != 1):
            raise SetupError("Configuration changed during reading.")
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise SetupError("Configuration exceeds 64 KiB.")
    return raw.decode("utf-8-sig"), raw


def _values(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*", line)
        if not match or match[1] in values:
            raise SetupError("Configuration has an invalid or repeated setting.")
        value = match[2]
        if value[:1] in {"'", '"'}:
            if len(value) < 2 or value[-1] != value[0]:
                raise SetupError("Configuration has an unclosed quote.")
            value = value[1:-1]
        values[match[1]] = value
    return values


def _updated(text: str, updates: dict[str, str], remove=()) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    remaining = dict(updates)
    lines = []
    for line in text.splitlines(keepends=True):
        match = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=", line)
        key = match[1] if match else None
        if key in remove:
            continue
        if key in remaining:
            lines.append(key + "=" + remaining.pop(key) + newline)
        else:
            lines.append(line)
    result = "".join(lines)
    if remaining:
        if result and not result.endswith(("\n", "\r")):
            result += newline
        result += "".join(key + "=" + value + newline for key, value in remaining.items())
    return result


def _write(path: Path, text: str, expected: bytes | None, *, mode: int = 0o600) -> bool:
    raw = text.encode("utf-8")
    if expected == raw:
        return False
    _directory(path.parent)
    if expected is None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        return True
    if _read(path)[1] != expected:
        raise SetupError("Configuration changed; retry after checking other setup processes.")
    fd, temporary = tempfile.mkstemp(prefix=".web-search-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def _contact(value: str) -> str:
    if (not value or len(value) > 2048 or any(c.isspace() or c in "$'\"\\\x00" for c in value)):
        raise SetupError("Provide a valid HTTPS contact page or mailto address.")
    parts = urlsplit(value)
    if ((parts.scheme == "https" and parts.hostname and parts.username is None and parts.password is None)
            or (parts.scheme == "mailto" and "@" in parts.path)):
        return value
    raise SetupError("Provide a valid HTTPS contact page or mailto address.")


def configure(root: Path = ROOT, *, port: int | None = None, contact_url: str | None = None) -> dict:
    root = Path(os.path.abspath(root))
    deploy = root / "deploy"
    _directory(deploy)
    deployment_path, app_path = deploy / ".env", deploy / "assistant.env"
    deployment_text, deployment_raw = _read(deployment_path)
    app_text, app_raw = _read(app_path)
    deployment, application = _values(deployment_text), _values(app_text)
    try:
        selected_port = port if port is not None else int(deployment.get("ASSISTANT_SEARXNG_PORT", "8088"))
        if type(selected_port) is not int or not 1 <= selected_port <= 65_535:
            raise ValueError()
    except (ValueError, TypeError):
        raise SetupError("Search port must be between 1 and 65535.") from None
    secret = deployment.get("SEARXNG_SECRET") or secrets.token_hex(32)
    if (not 32 <= len(secret) <= 512 or any(not 33 <= ord(c) <= 126 or c in "$'\"" for c in secret)):
        raise SetupError("Existing SearXNG secret must contain 32–512 safe ASCII characters.")
    contact = _contact(contact_url if contact_url is not None
                       else deployment.get("SEARXNG_CONTACT_URL") or CONTACT)
    application_updates = {
        "ASSISTANT_WEB_SEARCH_PROVIDER": "searxng",
        "ASSISTANT_WEB_SEARCH_URL": f"http://127.0.0.1:{selected_port}",
    }
    for name, default, maximum in (("ASSISTANT_WEB_SEARCH_TIMEOUT", "10", 30),
                                    ("ASSISTANT_WEB_SEARCH_MAX_CALLS", "3", 10)):
        try:
            value = application.get(name, default)
            if not 1 <= int(value) <= maximum:
                raise ValueError()
        except ValueError:
            raise SetupError("Existing web-search limits are invalid.") from None
        application_updates[name] = value
    config_directory = deploy / "searxng"
    config_directory.mkdir(exist_ok=True)
    _directory(config_directory)
    config_path = config_directory / "settings.yml"
    existing_config = _read(config_path)[1] if os.path.lexists(config_path) else None
    template_text, _ = _read(config_directory / "settings.yml.example")
    # Read and validate everything before the first write. Each file replacement
    # is atomic; the small multi-file setup itself is not a DB transaction.
    deployment_new = _updated(deployment_text, {
        "SEARXNG_SECRET": secret, "SEARXNG_CONTACT_URL": contact,
        "ASSISTANT_SEARXNG_PORT": str(selected_port)})
    app_new = _updated(app_text, application_updates, remove={"ASSISTANT_WEB_SEARCH_API_KEY"})
    changed = {
        "deployment": _write(deployment_path, deployment_new, deployment_raw),
        "application": _write(app_path, app_new, app_raw),
        # This template contains no credentials; the container's uid 977 must
        # be able to read it on Linux hosts too. Secrets remain in private .env.
        "settings": _write(config_path, template_text, None, mode=0o644) if existing_config is None else False,
    }
    return {"changed": any(changed.values()), "url": application_updates["ASSISTANT_WEB_SEARCH_URL"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--port", type=int)
    parser.add_argument("--contact-url")
    args = parser.parse_args(argv)
    try:
        result = configure(args.root, port=args.port, contact_url=args.contact_url)
    except (SetupError, OSError, UnicodeError, ValueError):
        print("Не удалось подготовить SearXNG: проверьте пути, приватные профили и параметры.")
        return 1
    print(("Настройки SearXNG подготовлены: " if result["changed"] else "SearXNG уже настроен: ") + result["url"])
    print("Перезапустите search-сервис и worker. Ключи и пароли не выводятся.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
