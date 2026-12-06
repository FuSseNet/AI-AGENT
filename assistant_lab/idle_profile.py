"""Owner-selected project settings for background work."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

from study_planner.roadmap import BACKLOG

from .config import ConfigError


PATCH_TARGET = "overdue"
PATCH_PATHS = ("study_planner/__init__.py", "study_planner/__main__.py")
PATCH_TEST = ("python3", "-B", "-I", "-")


@dataclass(frozen=True)
class IdleGoal:
    target: str
    description: str
    acceptance: tuple[str, ...]


@dataclass(frozen=True)
class GrowthGoal(IdleGoal):
    expected_titles: tuple[str, ...]
    source_path: str
    finding: str


@dataclass(frozen=True)
class IdleProfile:
    id: str
    source: str
    base_branch: str
    catalog: str
    goals: tuple[IdleGoal, ...]
    allowed_paths: tuple[str, ...]
    test_commands: tuple[tuple[str, ...], ...]
    publication: str
    kind: str = "view"

    def identity(self, root: Path) -> str:
        settings = {"root": str(root.resolve()), "profile": asdict(self)}
        if self.kind == "view":
            settings["profile"].pop("kind")
        return sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()

    def revision(self, root: Path) -> str:
        source = root / self.source
        if (source / ".git").exists():
            try:
                commit = subprocess.run(["git", "-C", str(source), "rev-parse", "--verify", "HEAD"],
                                        capture_output=True, text=True, check=True, timeout=5).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                raise ConfigError("Не удалось определить HEAD фонового проекта.") from None
            if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
                raise ConfigError("Некорректный базовый коммит фонового проекта.")
            return commit
        if self.kind == "python-patch" or self.source != "." or not source.is_dir():
            raise ConfigError("Источник фонового проекта должен быть локальным Git-репозиторием.")
        # A packaged installation or demo need not be a Git checkout.
        planner = Path(__file__).resolve().parent.parent / "study_planner"
        digest = sha256()
        for filename in ("__init__.py", "roadmap.py"):
            digest.update((planner / filename).read_bytes())
        return "package:" + digest.hexdigest()


def _relative(value, *, root=False):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_./-]{1,240}", value):
        raise ValueError
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value or (value == "." and not root):
        raise ValueError
    return value


def _strings(values):
    if (not isinstance(values, list) or not values
            or any(not isinstance(value, str) or not value.strip() or len(value) > 1024 or "\x00" in value
                   for value in values)):
        raise ValueError
    return tuple(values)


def load_idle_profile(file: Path | None, *, demo: bool) -> IdleProfile:
    if file is None:
        catalog = "workspace/idle-demo/views" if demo else "study_planner/views"
        goals = tuple(IdleGoal(target, description, ("Порядок контрольной выборки: " + ", ".join(order),))
                      for target, (description, order) in BACKLOG.items())
        return IdleProfile("study-planner", ".", "feature/assistant-owner-queue", catalog, goals, (catalog,),
                           (("python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_idle.py"),),
                           "local")
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
        kind = data.get("kind", "view")
        project = data["id"]
        branch = data["base_branch"]
        if (not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", project) or
                not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}", branch) or
                data["publication"] != "local"):
            raise ValueError
        source = _relative(data["source"], root=True)
        catalog = _relative(data["catalog"])
        paths = tuple(_relative(path) for path in _strings(data["allowed_paths"]))
        if kind == "view" and not any(PurePosixPath(catalog).is_relative_to(path) for path in paths):
            raise ValueError
        raw_goals = data["goals"]
        if not isinstance(raw_goals, dict) or not raw_goals:
            raise ValueError
        goals = tuple(IdleGoal(target, _strings([goal["description"]])[0], _strings(goal["acceptance"]))
                      for target, goal in raw_goals.items())
        commands = data["test_commands"]
        if not isinstance(commands, list) or not commands:
            raise ValueError
        commands = tuple(_strings(command) for command in commands)
        if kind == "python-patch":
            if (set(raw_goals) != {PATCH_TARGET} or not set(paths) <= set(PATCH_PATHS)
                    or commands != (PATCH_TEST,) or not catalog.startswith("runs/")):
                raise ValueError
        elif kind != "view" or not raw_goals.keys() <= BACKLOG.keys():
            raise ValueError
        return IdleProfile(project, source, branch, catalog, goals, paths,
                           commands, "local", kind)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, AttributeError):
        raise ConfigError("Некорректный профиль фонового проекта.") from None
