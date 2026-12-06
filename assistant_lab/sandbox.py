"""Controller-owned project snapshots and a fail-closed Docker executor.

Only snapshot preparation and an explicit owner apply touch original host files.
Model-directed filesystem and shell operations run in a separate container.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Iterator
import uuid

from .task_control import TaskStopped, checkpoint, current_control

from .file_policy import _credential_file, hidden_name_allowed, ignored_directory, is_hidden


APPROVED_IMAGE = "assistant-lab-sandbox:1"
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


class SandboxError(ValueError):
    """An expected controller error, safe to show without raw subprocess output."""


class SandboxCleanupUnconfirmed(TaskStopped):
    """The work copy stays leased until the owner checks the remaining process."""
    def __init__(self):
        super().__init__("lease_lost")
        self.args = ("Остановка контейнера не подтверждена; рабочая копия остаётся заблокированной.",)


@dataclass(frozen=True)
class SnapshotLimits:
    max_files: int = 2000
    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 64 * 1024 * 1024
    max_entries: int = 20000
    max_depth: int = 32

    def __post_init__(self):
        caps = {"max_files": 10000, "max_file_bytes": 32 * 1024 * 1024,
                "max_total_bytes": 256 * 1024 * 1024, "max_entries": 100000,
                "max_depth": 64}
        if any(type(value) is not int or not 1 <= value <= caps[key]
               for key, value in asdict(self).items()):
            raise SandboxError("Неверные ограничения snapshot.")


def _ordinary(path: Path, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise SandboxError("Ссылки, junction и reparse points не разрешены.")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise SandboxError("Ожидался обычный каталог.")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SandboxError("Нужен обычный файл без жёстких ссылок.")
    return info


def _directory_chain(path: Path) -> None:
    for part in [*reversed(path.parents), path]:
        _ordinary(part, directory=True)


def _abs(path: Path) -> Path:
    try:
        return Path(os.path.abspath(path))
    except (TypeError, ValueError, OSError):
        raise SandboxError("Неверный путь.") from None


def _safe_name(name: str) -> bool:
    return (bool(name) and name not in {".", ".."} and name[-1] not in {".", " "}
            and not any(ord(c) < 32 or c in '/\\:~' for c in name)
            and name.split(".")[0].casefold() not in _RESERVED)


def safe_relative(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 1024
            or PureWindowsPath(value).drive or PureWindowsPath(value).root
            or value.startswith("/") or "\\" in value):
        raise SandboxError("Нужен относительный путь внутри рабочей копии.")
    parts = value.split("/")
    if any(not _safe_name(part) for part in parts):
        raise SandboxError("Недопустимый компонент пути.")
    if any(ignored_directory(part) for part in parts[:-1]) or _credential_file(parts[-1]):
        raise SandboxError("Служебные каталоги и секреты исключены.")
    if parts[-1].startswith(".") and not hidden_name_allowed(parts[-1], False):
        raise SandboxError("Скрытый файл исключён.")
    return PurePosixPath(*parts).as_posix()


def _read_regular(path: Path, limit: int) -> bytes:
    _directory_chain(path.parent)
    before = _ordinary(path)
    if before.st_size > limit:
        raise SandboxError("Файл превышает лимит snapshot.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise SandboxError("Файл изменился во время проверки.")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    named = _ordinary(path)
    if (len(data) > limit or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or (named.st_dev, named.st_ino, named.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_mtime_ns)):
        raise SandboxError("Файл изменился во время копирования.")
    return data


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_write(path: Path, value: dict) -> None:
    _directory_chain(path.parent)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))
    os.chmod(temporary, 0o600)
    if path.exists():
        _ordinary(path)
    os.replace(temporary, path)


def _patterns(values, label: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if (not isinstance(values, (tuple, list)) or len(values) > 64
            or any(not isinstance(value, str) or not value or len(value) > 256
                   or value.startswith("/") or "\\" in value or ":" in value
                   or any(part in {"", ".", ".."} for part in value.split("/"))
                   or any(ord(char) < 32 for char in value) for value in values)):
        raise SandboxError(f"Некорректные шаблоны {label}.")
    return tuple(dict.fromkeys(values))


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    # Deliberately simple portable glob: * includes '/', comparisons ignore case.
    return any(fnmatch.fnmatchcase(path.casefold(), pattern.casefold()) for pattern in patterns)


def _inventory(root: Path, limits: SnapshotLimits, includes: tuple[str, ...] = (),
               excludes: tuple[str, ...] = ()) -> tuple[dict[str, dict], dict[str, str]]:
    """Metadata walk; binaries are transferred too, not decoded as model text."""
    _directory_chain(root)
    selected: dict[str, dict] = {}
    excluded = {}
    total = scanned = 0
    pending = [(root, 0)]
    while pending:
        directory, depth = pending.pop()
        _directory_chain(directory)
        with os.scandir(directory) as entries:
            batch = []
            for entry in entries:
                scanned += 1
                if scanned > limits.max_entries:
                    raise SandboxError("Превышен лимит просмотра snapshot.")
                batch.append(entry)
        for entry in sorted(batch, key=lambda e: (e.name.casefold(), e.name)):
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            # Even excluded entries cannot hide a link at this level.
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise SandboxError("Snapshot содержит ссылку или reparse point.")
            is_dir = stat.S_ISDIR(info.st_mode)
            if not is_dir and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                raise SandboxError("Snapshot содержит необычный файл или hardlink.")
            if not _safe_name(entry.name):
                raise SandboxError("Snapshot содержит неподдерживаемое имя файла.")
            if (is_dir and ignored_directory(entry.name)
                    or not is_dir and _credential_file(entry.name)
                    or (entry.name.startswith(".") or is_hidden(info))
                    and not hidden_name_allowed(entry.name, is_dir)):
                excluded[rel] = "policy: runtime, hidden entry or credential file"
                continue
            if _matches(rel, excludes):
                excluded[rel] = "profile: excluded by owner"
                continue
            if is_dir:
                if depth + 1 >= limits.max_depth:
                    raise SandboxError("Превышена глубина snapshot.")
                pending.append((path, depth + 1))
            else:
                safe_relative(rel)
                if includes and not _matches(rel, includes):
                    excluded[rel] = "profile: outside owner include patterns"
                    continue
                total += info.st_size
                if (info.st_size > limits.max_file_bytes or total > limits.max_total_bytes
                        or len(selected) >= limits.max_files):
                    raise SandboxError("Превышен размер или число файлов snapshot.")
                selected[rel] = {"bytes": info.st_size, "executable": bool(info.st_mode & 0o111)}
    return dict(sorted(selected.items())), dict(sorted(excluded.items()))


@dataclass(frozen=True)
class Snapshot:
    task_id: str
    directory: Path
    source: Path
    mode: str
    limits: SnapshotLimits
    baseline: dict[str, dict]
    includes: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    git: bool = False

    @property
    def work(self) -> Path:
        return self.directory / "work"


def snapshot_root(project_root=None):
    base = Path(project_root) if project_root is not None else Path(__file__).resolve().parents[1]
    return Path(os.environ.get("ASSISTANT_SNAPSHOT_STORE") or base / "runs" / "sandboxes")


def snapshot_label(manager, sid):
    if not sid:
        return "Обычный чат"
    try:
        profile = manager.load(sid)
    except (SandboxError, OSError):
        return f"Снимок {sid} недоступен · выберите другой"
    return f"Sandbox · {sid} · {profile.mode}" + (" · Git" if getattr(profile, "git", False) else "")


class SnapshotManager:
    def __init__(self, root: Path):
        self.root = _abs(root)
        # A snapshot store is controller configuration, never a tool argument.
        existing = self.root
        while not existing.exists():
            existing = existing.parent
        _directory_chain(existing)

    def _source(self, source: Path) -> Path:
        source = _abs(source)
        _directory_chain(source)
        if (source == self.root or source in self.root.parents or self.root in source.parents):
            raise SandboxError("Исходник и каталог snapshot не могут быть вложены друг в друга.")
        # Avoid recursively treating any other runtime artifact as a project.
        if any(part.casefold() == "runs" for part in source.parts):
            raise SandboxError("Проект внутри runs не поддерживается.")
        return source

    def preview(self, source: Path, limits: SnapshotLimits | None = None, *,
                include: list[str] | tuple[str, ...] | None = None,
                exclude: list[str] | tuple[str, ...] | None = None) -> dict:
        source = self._source(source)
        limits = limits or SnapshotLimits()
        includes, excludes = _patterns(include, "include"), _patterns(exclude, "exclude")
        files, excluded = _inventory(source, limits, includes, excludes)
        return {"source": str(source), "files": files, "excluded": list(excluded),
                "exclusion_reasons": excluded, "include": list(includes), "exclude": list(excludes),
                "count": len(files), "bytes": sum(x["bytes"] for x in files.values()),
                "limits": asdict(limits)}

    def create(self, source: Path, *, mode: str = "read", task_id: str | None = None,
               limits: SnapshotLimits | None = None, git: bool = False,
               include: list[str] | tuple[str, ...] | None = None,
               exclude: list[str] | tuple[str, ...] | None = None) -> Snapshot:
        if mode not in {"read", "edit"}:
            raise SandboxError("Профиль должен быть read или edit.")
        if type(git) is not bool:
            raise SandboxError("Git-профиль должен быть логическим значением.")
        task_id = "task-" + uuid.uuid4().hex if task_id is None else task_id
        self._validate_id(task_id)
        preview = self.preview(source, limits, include=include, exclude=exclude)
        source = Path(preview["source"])
        limits = SnapshotLimits(**preview["limits"])
        self.root.mkdir(parents=True, exist_ok=True)
        _directory_chain(self.root)
        destination = self.root / task_id
        destination.mkdir(mode=0o700)
        (destination / "work").mkdir(mode=0o777)
        os.chmod(destination / "work", 0o777)
        manifest = {}
        copied = 0
        for rel, info in preview["files"].items():
            data = _read_regular(source / rel, limits.max_file_bytes)
            copied += len(data)
            if copied > limits.max_total_bytes:
                raise SandboxError("Проект вырос во время подготовки snapshot.")
            manifest[rel] = {"sha256": _digest(data), "bytes": len(data)}
            target = destination / "work" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            for part in [target.parent, *target.parent.parents]:
                if part == destination:
                    break
                os.chmod(part, 0o777)
            with target.open("xb") as stream:
                stream.write(data)
            os.chmod(target, 0o777 if info["executable"] else 0o666)
        profile = {"schema_version": 2, "task_id": task_id, "source": str(source),
                   "mode": mode, "limits": asdict(limits), "image": APPROVED_IMAGE,
                   "created_at": datetime.now(timezone.utc).isoformat(), "baseline": manifest,
                   "excluded": preview["excluded"], "exclusion_reasons": preview["exclusion_reasons"],
                   "include": preview["include"], "exclude": preview["exclude"]}
        if git:
            metadata = destination / "git"
            metadata.mkdir()
            os.chmod(metadata, 0o777)
            snapshot = Snapshot(task_id, destination, source, mode, limits, manifest, git=True)
            try:
                DockerSandbox(self, task_id).initialize_git(snapshot)
            except (SandboxError, OSError, KeyboardInterrupt):
                # This invocation created the directory exclusively and has not published a profile.
                _directory_chain(destination)
                if destination.resolve().parent == self.root.resolve():
                    shutil.rmtree(destination)
                raise
            profile["git"] = True
        _json_write(destination / "profile.json", profile)
        return self.load(task_id)

    @staticmethod
    def _validate_id(task_id: str) -> None:
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id) or task_id in _RESERVED:
            raise SandboxError("Некорректный ID snapshot.")

    def load(self, task_id: str) -> Snapshot:
        self._validate_id(task_id)
        directory = self.root / task_id
        _directory_chain(directory)
        try:
            profile = json.loads(_read_regular(directory / "profile.json", 4 * 1024 * 1024))
            if (profile["schema_version"] != 2 or profile["task_id"] != task_id
                    or profile["mode"] not in {"read", "edit"} or profile["image"] != APPROVED_IMAGE):
                raise ValueError()
            source = self._source(Path(profile["source"]))
            limits = SnapshotLimits(**profile["limits"])
            includes = _patterns(profile["include"], "include")
            excludes = _patterns(profile["exclude"], "exclude")
            baseline = profile["baseline"]
            if not isinstance(baseline, dict) or len(baseline) > limits.max_files:
                raise ValueError()
            for rel, info in baseline.items():
                safe_relative(rel)
                if (not isinstance(info, dict) or set(info) != {"sha256", "bytes"}
                        or not isinstance(info["sha256"], str) or not _HASH.fullmatch(info["sha256"])
                        or type(info["bytes"]) is not int or not 0 <= info["bytes"] <= limits.max_file_bytes):
                    raise ValueError()
                if _matches(rel, excludes) or includes and not _matches(rel, includes):
                    raise ValueError()
            _directory_chain(directory / "work")
            git = profile.get("git", False)
            if type(git) is not bool:
                raise ValueError()
            if git:
                _directory_chain(directory / "git")
        except (KeyError, TypeError, json.JSONDecodeError, UnicodeError, ValueError):
            raise SandboxError("Некорректный или незавершённый профиль snapshot.") from None
        return Snapshot(task_id, directory, source, profile["mode"], limits, baseline, includes, excludes, git)

    @contextmanager
    def locked(self, task_id: str) -> Iterator[Snapshot]:
        snapshot = self.load(task_id)
        path = snapshot.directory / "controller.lock"
        if path.exists():
            _ordinary(path)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "r+b") as stream:
            try:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(stream.fileno()).st_size == 0:
                        stream.write(b"0")
                        stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SandboxError("Snapshot уже используется другим запуском.") from None
            try:
                yield snapshot
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    @contextmanager
    def lease(self, task_id: str) -> Iterator[Snapshot]:
        """Reserve a snapshot for a complete executor run, including model waits.

        Exclusive creation is cross-process. A process crash intentionally leaves
        this marker behind; only the owner-operated unlock command removes it.
        Per-operation ``locked`` remains separate, so one leased run can use its
        own Docker tools without recursively taking this lease.
        """
        snapshot = self.load(task_id)
        path = snapshot.directory / "executor.lease.json"
        token = uuid.uuid4().hex
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            raise SandboxError("Snapshot занят или осталась lease после аварии. Проверьте запуск перед явным unlock.") from None
        retain = False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(json.dumps({"token": token, "pid": os.getpid(),
                                         "created_at": datetime.now(timezone.utc).isoformat()}).encode("utf-8"))
            yield snapshot
        except SandboxCleanupUnconfirmed:
            retain = True
            raise
        finally:
            # Never remove a replacement marker belonging to another executor.
            if not retain:
                try:
                    marker = json.loads(_read_regular(path, 4096))
                except FileNotFoundError:
                    marker = None
                except (ValueError, UnicodeError):
                    raise SandboxError("Lease повреждена; требуется проверка владельцем.") from None
                if marker is not None:
                    if not isinstance(marker, dict) or marker.get("token") != token:
                        raise SandboxError("Lease заменена; чужая блокировка не удалена.")
                    path.unlink()

    def unlock(self, task_id: str, *, confirm: bool = False) -> dict:
        """Explicit owner recovery; the caller must establish no executor lives."""
        if confirm is not True:
            raise SandboxError("Снятие lease требует явного --yes владельца.")
        snapshot = self.load(task_id)
        path = snapshot.directory / "executor.lease.json"
        try:
            _ordinary(path)
        except FileNotFoundError:
            return {"ok": True, "removed": False}
        path.unlink()
        return {"ok": True, "removed": True}

    def _changes(self, snapshot: Snapshot) -> tuple[list[dict], list[str]]:
        current, ignored = _inventory(snapshot.work, snapshot.limits, snapshot.includes, snapshot.excludes)
        changes = []
        for rel in sorted(set(current) | set(snapshot.baseline)):
            old = snapshot.baseline.get(rel)
            data = _read_regular(snapshot.work / rel, snapshot.limits.max_file_bytes) if rel in current else None
            digest = _digest(data) if data is not None else None
            if old and digest == old["sha256"]:
                continue
            change = {"path": rel, "kind": "added" if old is None else "deleted" if data is None else "modified",
                      "before_sha256": old["sha256"] if old else None, "after_sha256": digest,
                      "bytes": len(data) if data is not None else 0}
            before = b""
            if not old and os.path.lexists(snapshot.source / rel):
                change.update(conflict=True, diff="Новый путь уже существует в исходном проекте.")
                changes.append(change)
                continue
            if old:
                try:
                    before = _read_regular(snapshot.source / rel, snapshot.limits.max_file_bytes)
                    change["source_sha256"] = _digest(before)
                    valid_baseline = change["source_sha256"] == old["sha256"]
                except (OSError, SandboxError):
                    valid_baseline = False
                if not valid_baseline:
                    change["conflict"] = True
                    change["diff"] = "Original changed or is unavailable; baseline text was not retained. Full diff unavailable."
                    changes.append(change)
                    continue
            change["conflict"] = False
            try:
                if len(before) + len(data or b"") > 128 * 1024 or b"\x00" in before + (data or b""):
                    raise UnicodeError()
                lines = list(difflib.unified_diff(before.decode("utf-8").splitlines(True),
                                                (data or b"").decode("utf-8").splitlines(True),
                                                fromfile="baseline/" + rel, tofile="work/" + rel))
                change["added_lines"] = sum(line.startswith("+") for line in lines[2:])
                change["removed_lines"] = sum(line.startswith("-") for line in lines[2:])
                change["diff"] = "".join(line if line.endswith("\n") else line + "\n" for line in lines)[:65536]
            except UnicodeError:
                change["diff"] = "Binary or large file; compare hashes and bytes."
            changes.append(change)
        return changes, list(ignored)

    def diff(self, task_id: str) -> dict:
        with self.locked(task_id) as snapshot:
            changes, ignored = self._changes(snapshot)
            return {"task_id": task_id, "mode": snapshot.mode, "changes": changes,
                    "revision": self._diff_revision(changes), "excluded_work_paths": ignored}

    @staticmethod
    def _diff_revision(changes):
        entries = [{k: v for k, v in change.items() if k != "diff"} for change in changes]
        return _digest(json.dumps(entries, sort_keys=True).encode())

    def apply(self, task_id: str, *, confirm: bool = False, allow_new: bool = False,
              allow_delete: bool = False, expected_revision: str | None = None) -> dict:
        if confirm is not True:
            raise SandboxError("Применение требует явного --yes владельца.")
        with self.lease(task_id), self.locked(task_id) as snapshot:
            if snapshot.mode != "edit":
                raise SandboxError("Профиль read не допускает применения изменений.")
            changes, ignored = self._changes(snapshot)
            if expected_revision is not None and self._diff_revision(changes) != expected_revision:
                return {"ok": False, "stale": True, "applied": []}
            # Preflight the complete set before the first source mutation.
            contents = {}
            for change in changes:
                rel = safe_relative(change["path"])
                target = snapshot.source / rel
                if change["kind"] == "added" and not allow_new:
                    raise SandboxError("Новые файлы требуют --allow-new.")
                if change["kind"] == "deleted" and not allow_delete:
                    raise SandboxError("Удаление требует --allow-delete.")
                ancestor = target.parent
                while not ancestor.exists():
                    ancestor = ancestor.parent
                _directory_chain(ancestor)
                if target.exists() or target.is_symlink():
                    current = _read_regular(target, snapshot.limits.max_file_bytes)
                    if change["before_sha256"] is None or _digest(current) != change["before_sha256"]:
                        raise SandboxError("Конфликт: исходный проект изменился после snapshot.")
                elif change["before_sha256"] is not None:
                    raise SandboxError("Конфликт: исходный файл исчез после snapshot.")
                if change["kind"] != "deleted":
                    data = _read_regular(snapshot.work / rel, snapshot.limits.max_file_bytes)
                    if _digest(data) != change["after_sha256"]:
                        raise SandboxError("Рабочая копия изменилась во время применения.")
                    contents[rel] = data
            applied = []
            backup = snapshot.directory / ("apply-backup-" + uuid.uuid4().hex)
            backup.mkdir(mode=0o700)
            for change in changes:
                rel = change["path"]
                target = snapshot.source / rel
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _directory_chain(target.parent)
                    if change["before_sha256"] is not None:
                        old = _read_regular(target, snapshot.limits.max_file_bytes)
                        if _digest(old) != change["before_sha256"]:
                            raise SandboxError("Конфликт исходника перед записью.")
                        saved = backup / rel
                        saved.parent.mkdir(parents=True, exist_ok=True)
                        saved.write_bytes(old)
                    elif target.exists() or target.is_symlink():
                        raise SandboxError("Новый файл уже существует в исходном проекте.")
                    if change["kind"] == "deleted":
                        target.unlink()
                    else:
                        temporary = target.with_name("assistant-apply-" + uuid.uuid4().hex + ".tmp")
                        try:
                            with temporary.open("xb") as stream:
                                stream.write(contents[rel])
                            os.replace(temporary, target)
                        finally:
                            if temporary.exists():
                                temporary.unlink()
                    applied.append(rel)
                except (OSError, SandboxError):
                    return {"ok": False, "applied": applied, "failed_path": rel,
                            "message": "Применение остановлено; предыдущие записи могли сохраниться.",
                            "backup": str(backup)}
            return {"ok": True, "applied": applied, "excluded_work_paths": ignored,
                    "backup": str(backup)}


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    output_limited: bool = False
    canceled: bool = False


def _process(argv: list[str], *, data: bytes = b"", timeout: float = 30,
             max_output: int = 65536, cancel: threading.Event | None = None,
             stop=None) -> CommandResult:
    """Drain both pipes with a shared byte cap; never use shell on the host."""
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME",
               "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, shell=False)
    except OSError:
        raise SandboxError("Не удалось запустить Docker CLI; host fallback запрещён.") from None
    outputs = [bytearray(), bytearray()]
    cap = threading.Event()
    lock = threading.Lock()
    def drain(pipe, index):
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            with lock:
                remaining = max_output - sum(map(len, outputs))
                outputs[index].extend(chunk[:max(0, remaining)])
                if len(chunk) > remaining:
                    cap.set()
        pipe.close()
    threads = [threading.Thread(target=drain, args=(process.stdout, 0), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, 1), daemon=True)]
    for thread in threads:
        thread.start()
    def feed():
        try:
            process.stdin.write(data)
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    deadline = time.monotonic() + timeout
    timed_out = canceled = False
    try:
        while process.poll() is None:
            timed_out = time.monotonic() >= deadline
            canceled = bool(cancel and cancel.is_set())
            if timed_out or canceled or cap.is_set():
                if stop:
                    stop()
                process.kill()
                break
            time.sleep(0.02)
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
        for thread in threads:
            thread.join(timeout=5)
        writer.join(timeout=1)
    return CommandResult(process.returncode, outputs[0].decode("utf-8", "replace"),
                         outputs[1].decode("utf-8", "replace"), timed_out,
                         cap.is_set(), canceled)


class DockerSandbox:
    """One short-lived container per operation; no build/pull/start-daemon helpers."""
    def __init__(self, manager: SnapshotManager, task_id: str, *, docker: str = "docker",
                 timeout: int = 30, max_output: int = 65536,
                 cancel: threading.Event | None = None, inputs: Path | None = None):
        self.inputs = inputs
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise SandboxError("Таймаут Docker должен быть от 1 до 120 секунд.")
        if type(max_output) is not int or not 1024 <= max_output <= 262144:
            raise SandboxError("Недопустимый лимит вывода.")
        self.manager, self.task_id, self.docker = manager, task_id, docker
        control = current_control()
        self.timeout, self.max_output = timeout, max_output
        self.cancel = cancel if cancel is not None else control.cancel_event if control else None
        manager._validate_id(task_id)

    def initialize_git(self, snapshot: Snapshot) -> None:
        result = self._run_container(snapshot, ["/bin/bash", "-ec",
            "git init -q -b main && git add -f -A -- . && git commit -q --allow-empty -m 'Initial snapshot'"],
            initialize_git=True)
        if result.exit_code != 0 or result.output_limited or result.timed_out or result.canceled:
            raise SandboxError("Не удалось инициализировать Git в sandbox.")


    def _image(self) -> str:
        checkpoint()
        result = _process([self.docker, "image", "inspect", "--format", "{{.Id}} {{.Os}}", APPROVED_IMAGE],
                          timeout=10, max_output=4096, cancel=self.cancel)
        checkpoint()
        parts = result.stdout.strip().split()
        if (result.exit_code != 0 or len(parts) != 2 or parts[1] != "linux"
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", parts[0])):
            raise SandboxError("Нет проверенного локального Linux-образа sandbox или Docker недоступен. "
                               "Соберите образ вручную; автозагрузка и host fallback запрещены.")
        return parts[0]

    def execute(self, command: list[str], data: bytes = b"") -> CommandResult:
        """Run an argv and stdin supplied by the controller, inside Docker."""
        checkpoint()
        with self.manager.locked(self.task_id) as snapshot:
            return self._run_container(snapshot, command, data)

    def _run_container(self, snapshot: Snapshot, command: list[str], data: bytes = b"", *,
                       initialize_git: bool = False) -> CommandResult:
        if self.cancel and self.cancel.is_set():
            return CommandResult(None, "", "", canceled=True)
        image = self._image()
        work = str(snapshot.work)
        if any(c in work for c in ",\n\r"):
            raise SandboxError("Путь mount содержит неподдерживаемый символ.")
        name = "assistant-lab-" + uuid.uuid4().hex
        mount = f"type=bind,source={work},target=/work" + (",readonly" if snapshot.mode == "read" else "")
        extra = []
        if self.inputs is not None:
            _directory_chain(self.inputs)
            if any(c in str(self.inputs) for c in ",\n\r"):
                raise SandboxError("Недопустимый путь каталога вложений.")
            extra = ["--mount", f"type=bind,source={self.inputs},target=/inputs,readonly"]
        git_args = []
        if snapshot.git:
            metadata = snapshot.directory / "git"
            _directory_chain(metadata)
            if any(c in str(metadata) for c in ",\n\r"):
                raise SandboxError("Недопустимый путь Git снимка.")
            readonly = ",readonly" if snapshot.mode == "read" and not initialize_git else ""
            git_args = ["--mount", f"type=bind,source={metadata},target=/snapshot-git{readonly}"]
            settings = ("GIT_DIR=/snapshot-git", "GIT_WORK_TREE=/work", "GIT_OPTIONAL_LOCKS=0",
                        "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_TERMINAL_PROMPT=0",
                        "GIT_ATTR_NOSYSTEM=1", "GIT_AUTHOR_NAME=Mayak", "GIT_AUTHOR_EMAIL=mayak@sandbox.invalid",
                        "GIT_COMMITTER_NAME=Mayak", "GIT_COMMITTER_EMAIL=mayak@sandbox.invalid")
            for setting in settings:
                git_args.extend(["--env", setting])
            overrides = {"safe.directory": "/work", "core.hooksPath": "/dev/null", "core.fsmonitor": "false",
                         "core.attributesFile": "/dev/null", "protocol.allow": "never", "credential.helper": ""}
            git_args.extend(["--env", f"GIT_CONFIG_COUNT={len(overrides)}"])
            for n, (key, value) in enumerate(overrides.items()):
                git_args.extend(["--env", f"GIT_CONFIG_KEY_{n}={key}", "--env", f"GIT_CONFIG_VALUE_{n}={value}"])
        argv = [self.docker, "create", "-i", "--name", name, "--network=none", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--read-only", "--pids-limit=64",
                "--memory=256m", "--memory-swap=256m", "--cpus=1", "--user=10001:10001",
                "--tmpfs=/tmp:rw,noexec,nosuid,size=32m,mode=1777", "--mount", mount,
                *extra, *git_args, "--workdir=/work", "--log-driver=none", "--env", "POWERSHELL_TELEMETRY_OPTOUT=1",
                "--env", "DOTNET_CLI_TELEMETRY_OPTOUT=1", "--entrypoint", command[0], image,
                *command[1:]]
        control = current_control()
        if control is not None:
            labels = []
            for key, value in (("run_id", control.run_id), ("task_id", control.task_id)):
                try:
                    identifier = str(uuid.UUID(value))
                except (ValueError, TypeError, AttributeError):
                    continue
                labels.extend(["--label", f"assistant_lab.{key}={identifier}"])
            argv[2:2] = labels
        def cleanup():
            try:
                removed = _process([self.docker, "rm", "-f", name], timeout=10, max_output=4096)
                if (removed.exit_code == 0 and not (removed.timed_out or removed.output_limited or removed.canceled)):
                    return True
                # A failed create, or a previous cleanup, can leave no container.
                # Confirm absence; daemon failure is never interpreted as success.
                remaining = _process([self.docker, "ps", "-a", "--format", "{{.Names}}",
                                      "--filter", f"name=^{name}$"], timeout=10, max_output=4096)
                return (remaining.exit_code == 0 and not remaining.stdout.strip()
                        and not (remaining.timed_out or remaining.output_limited or remaining.canceled))
            except SandboxError:
                return False
        try:
            checkpoint()
            created = _process(argv, timeout=15, max_output=4096, cancel=self.cancel)
            checkpoint()
            if created.exit_code != 0 or created.timed_out or created.output_limited or created.canceled:
                raise SandboxError("Docker не создал изолированный контейнер.")
            result = _process([self.docker, "start", "-a", "-i", name], data=data,
                              timeout=self.timeout, max_output=self.max_output,
                              cancel=self.cancel, stop=cleanup)
        finally:
            if not cleanup():
                raise SandboxCleanupUnconfirmed() from None
        checkpoint()
        return result


    def shell(self, command: str, *, shell: str = "bash") -> dict:
        if not isinstance(command, str) or not command.strip() or len(command) > 16384 or "\x00" in command:
            raise SandboxError("Нужна команда длиной до 16384 символов.")
        if shell == "bash":
            argv = ["/bin/bash", "--noprofile", "--norc", "-c", command]
        elif shell == "pwsh":
            argv = ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        else:
            raise SandboxError("Поддерживаются только bash и pwsh.")
        result = self.execute(argv)
        return {"ok": result.exit_code == 0 and not (result.timed_out or result.output_limited or result.canceled),
                **asdict(result)}

    def git_command(self, arguments: list[str]) -> dict:
        result = self.execute(["git", "--no-pager", "--literal-pathspecs", *arguments])
        return {"ok": result.exit_code == 0 and not (result.timed_out or result.output_limited or result.canceled),
                **asdict(result)}

    def file_operation(self, operation: str, arguments: dict, worker: str) -> dict:
        profile = self.manager.load(self.task_id)
        payload = json.dumps({"operation": operation, "arguments": arguments, "mode": profile.mode},
                             ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > 128 * 1024:
            raise SandboxError("Слишком большой запрос файлового инструмента.")
        result = self.execute(["python3", "-I", "-c", worker], payload)
        if result.timed_out or result.canceled or result.output_limited or result.exit_code != 0:
            return {"ok": False, "error": "container_operation_failed",
                    "timed_out": result.timed_out, "canceled": result.canceled,
                    "output_limited": result.output_limited}
        try:
            value = json.loads(result.stdout)
            if not isinstance(value, dict) or type(value.get("ok")) is not bool:
                raise ValueError()
            return value
        except (ValueError, RecursionError):
            return {"ok": False, "error": "invalid_container_response"}


def cleanup_run_containers(run_id: str, *, docker: str = "docker") -> bool:
    """Remove only bounded, validated containers labeled with one lost attempt."""
    try:
        run_id = str(uuid.UUID(run_id))
    except (ValueError, TypeError, AttributeError):
        raise SandboxError("Для очистки нужен корректный ID попытки.") from None
    try:
        listed = _process([docker, "ps", "-a", "-q", "--no-trunc", "--filter",
                           f"label=assistant_lab.run_id={run_id}"], timeout=10, max_output=8192)
        if (listed.exit_code != 0 or listed.timed_out or listed.output_limited or listed.canceled):
            return False
        ids = listed.stdout.split()
        if len(ids) > 64 or any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in ids):
            return False
        if not ids:
            return True
        removed = _process([docker, "rm", "-f", *ids], timeout=15, max_output=8192)
        return removed.exit_code == 0 and not (removed.timed_out or removed.output_limited or removed.canceled)
    except SandboxError:
        return False
