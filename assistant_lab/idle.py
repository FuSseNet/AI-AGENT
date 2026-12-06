"""Автономная разработка представлений Study Planner."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

from study_planner import SORT_FIELDS, STATUSES, check_view_name, load_view
from study_planner.roadmap import BACKLOG, CHECK_TASKS, check_view

from .activity import ActivityBusy, activity, check_regular_file, ensure_directory
from .agent import AgentRunner, SYSTEM_PROMPT
from .config import ConfigError
from .events import EventLog
from .idle_patch import PatchRejected, prepare_patch
from .idle_profile import load_idle_profile
from .owner import prepare_context, run_assignment
from .providers import DemoModel
from .runtime import build_service
from .sandbox import SandboxCleanupUnconfirmed
from .skills import SkillError
from .task_queue import TaskQueue


class ViewTools:
    def __init__(self, pending: list[str], goals=None, on_proposal=None):
        self.pending = pending
        self.goals = {name: BACKLOG[name][0] for name in pending} if goals is None else goals
        self.on_proposal = on_proposal
        self.proposal = None

    @property
    def definitions(self):
        return [
            {"type": "function", "function": {
                "name": "list_work", "description": "Посмотреть незавершённые задачи своего проекта.",
                "strict": True, "parameters": {"type": "object", "properties": {},
                                               "required": [], "additionalProperties": False}}},
            {"type": "function", "function": {
                "name": "propose_view", "description": "Предложить фильтр и порядок сортировки и проверить их на заданиях.",
                "strict": True, "parameters": {"type": "object", "properties": {
                    "name": {"type": "string", "enum": self.pending},
                    "status": {"type": "string", "enum": list(STATUSES)},
                    "sort_by": {"type": "string", "enum": list(SORT_FIELDS)},
                    "descending": {"type": "boolean"}},
                    "required": ["name", "status", "sort_by", "descending"], "additionalProperties": False}}},
        ]

    def execute(self, name, arguments):
        if name == "list_work" and arguments == {}:
            return {"ok": True, "tasks": [{"name": key, "goal": self.goals[key]} for key in self.pending]}
        if name != "propose_view" or not isinstance(arguments, dict):
            return {"ok": False, "error": "Ожидается предложение представления."}
        key = arguments.get("name")
        if key not in self.pending or self.proposal is not None:
            return {"ok": False, "error": "Выберите одну незавершённую задачу за цикл."}
        rule = {k: v for k, v in arguments.items() if k != "name"}
        try:
            passed = check_view(key, rule)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        if not passed:
            return {"ok": False, "error": "Фильтр или порядок на контрольных данных расходится с целью.",
                    "goal": self.goals[key]}
        if self.on_proposal is not None:
            self.on_proposal(rule)
        self.proposal = key, rule
        return {"ok": True, "status": "validated", "name": key}


class IdleDemoModel(DemoModel):
    def complete(self, messages, tools):
        previous = messages[-1]
        if previous["role"] != "tool":
            return self._call("work", "list_work")
        result = json.loads(previous["content"])
        if previous["tool_call_id"] == "work" and result["ok"]:
            key = result["tasks"][0]["name"]
            for status, field, descending in product(STATUSES, SORT_FIELDS, (False, True)):
                rule = {"status": status, "sort_by": field, "descending": descending}
                if check_view(key, rule):
                    return self._call("propose", "propose_view", name=key, **rule)
            return {"role": "assistant", "content": "Демо не нашло правила для выбранной задачи."}
        return {"role": "assistant", "content": "Проверка предложения завершена."}


def _pending_work(catalog: Path, names=BACKLOG) -> list[str]:
    ensure_directory(catalog)
    pending = []
    for name in names:
        check_view_name(name)
        directory = catalog / name
        try:
            directory.lstat()
        except FileNotFoundError:
            pending.append(name)
            continue
        try:
            ensure_directory(directory)
            for filename in ("view.json", "report.md"):
                if not 0 < check_regular_file(directory / filename).st_size <= 16384:
                    raise ValueError
            if not check_view(name, load_view(catalog, name)):
                raise ValueError
        except (OSError, ValueError, RecursionError):
            raise ConfigError(f"Проверьте сохранённые файлы представления {name} в {catalog}.") from None
    return pending


@contextmanager
def _stage_view(catalog, name, rule, run_id, result, demo):
    # Stage both files on the same filesystem. Readers see the whole change
    # only after the directory rename. Interrupted staging isn't a finished task.
    ensure_directory(catalog)
    with tempfile.TemporaryDirectory(dir=catalog, prefix=".staging-") as temporary:
        staging = Path(temporary)
        view = staging / name
        view.mkdir()
        (view / "view.json").write_text(json.dumps(rule, indent=2) + "\n", encoding="utf-8")
        if not check_view(name, load_view(staging, name)):
            raise ConfigError("Сохранённое представление не прошло повторную проверку.")
        report = (f"# Study Planner · {name}\n\n{BACKLOG[name][0]}\n\n"
                  f"Режим: {'сценарное демо' if demo else 'локальная модель'}.\n"
                  f"Запуск: {run_id}.\n\nПроверены прямая и обратная последовательности "
                  f"из {len(CHECK_TASKS)} учебных заданий и пустой список. "
                  f"Ожидаемый порядок на контрольной выборке: {', '.join(BACKLOG[name][1])}.\n\n"
                  + (f"Обращений к модели: {result.steps}. Вызовов инструментов: {result.tool_calls}.\n"
                     if result.steps is not None else "Счётчики модели доступны в журнале запуска.\n"))
        (view / "report.md").write_text(report, encoding="utf-8")
        yield view


def _run_view(model, tools, log, run_id, busy, *, max_steps, max_calls, context_tokens, project_id):
    prompt = (SYSTEM_PROMPT + f"\nРазвивай свой проект {project_id}. Посмотри list_work, "
              "выбери одну задачу и предложи её реализацию через propose_view. При ошибке "
              "исправь правило. После проверки заверши ответ.")
    runner = AgentRunner(model, tools, log, max_steps=max_steps, max_tool_calls=max_calls,
                         on_event=print, should_yield=busy, system_prompt=prompt,
                         context_manager=prepare_context(model, run_id, log, context_tokens))
    return runner.run("Реализуй одно новое представление списка заданий.")


def _run_id():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid4().hex[:8]}"


VIEW_FILES = {"view": "view.json", "report": "report.md"}
PATCH_FILES = {"patch": "change.patch", "report": "report.md"}


def _bundle_digest(view, files=VIEW_FILES):
    ensure_directory(view)
    digest = sha256()
    for name in files.values():
        path = view / name
        if not 0 < check_regular_file(path).st_size <= 16384:
            raise ConfigError("Некорректный артефакт фоновой задачи.")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _bundle_matches(target, attempt, files):
    expected = (attempt.checkpoint or {}).get("bundle_digest")
    if not expected or not target.exists():
        return False
    try:
        return _bundle_digest(target, files) == expected
    except (OSError, ConfigError):
        return False


def _next_attempt(state, profile, catalog, base, identity, files=VIEW_FILES):
    attempts = state.attempts()
    goals = {goal.target: goal for goal in profile.goals}
    new = goals.keys() - attempts.keys()
    if profile.kind == "python-patch":
        ensure_directory(catalog)
        if any((catalog / name).exists() or (catalog / name).is_symlink() for name in new):
            raise ConfigError("Комплект Python-патча уже существует без записи попытки.")
        pending = set(new)
    else:
        pending = set(_pending_work(catalog, new))
    resumable = set()
    blocked = False
    for name, attempt in attempts.items():
        if name not in goals:
            continue
        target = catalog / name
        if attempt.status == "needs_review":
            blocked = True
            continue
        reason = None
        if attempt.identity != identity:
            reason = "project_changed"
        elif attempt.status == "completed":
            if _bundle_matches(target, attempt, files):
                continue
            reason = "artifact_mismatch"
        elif attempt.base_commit != base:
            reason = "base_changed"
        elif target.exists() or target.is_symlink():
            if _bundle_matches(target, attempt, files):
                state.save(attempt, status="completed", reason=None)
                continue
            reason = "artifact_mismatch"
        if reason is not None:
            state.save(attempt, status="needs_review", reason=reason)
            blocked = True
        elif attempt.status == "failed":
            pending.add(name)
        else:
            resumable.add(name)
    for name, goal in goals.items():
        if name in resumable:
            return goal, attempts[name], False
    for name, goal in goals.items():
        if name in pending:
            return goal, None, False
    return None, None, blocked


def _publish_bundle(staged, target, files, state, attempt, profile, root, base, runs, publish_gate):
    digest = _bundle_digest(staged, files)
    saved = attempt.checkpoint or {}
    if saved.get("bundle_digest", digest) != digest:
        state.save(attempt, status="needs_review", reason="artifact_mismatch")
        return "failed", attempt
    with activity(runs, exclusive=True):
        if profile.revision(root) != base:
            state.save(attempt, status="needs_review", reason="base_changed")
            return "failed", attempt
        if target.exists() or target.is_symlink():
            state.save(attempt, status="needs_review", reason="artifact_mismatch")
            return "failed", attempt
        # Commit the digest before entering the PostgreSQL publication transaction.
        # A crash directly after rename must leave enough evidence to reconcile.
        artifacts = {key: (target / name).relative_to(root).as_posix() for key, name in files.items()}
        attempt = state.save(attempt, checkpoint={**saved, "bundle_digest": digest}, artifacts=artifacts)
        with publish_gate(state) as allowed:
            if not allowed:
                return "paused", attempt
            staged.rename(target)
    return "published", attempt


@contextmanager
def _stage_patch(catalog, patch, paths, base, run_id):
    with tempfile.TemporaryDirectory(dir=catalog, prefix=".staging-") as temporary:
        staged = Path(temporary) / "bundle"
        staged.mkdir()
        (staged / "change.patch").write_bytes(patch)
        (staged / "report.md").write_text(
            "# Study Planner · overdue\n\n"
            f"Базовый коммит `{base}`. Запуск `{run_id}`.\n\n"
            f"Проверенные пути: {', '.join(paths)}.\n\n"
            "Фиксированные проверки CLI пройдены в Docker sandbox. Они проверяют открытые задания "
            "со сроками вчера, сегодня и завтра, завершённое задание, смену даты и прежнее представление all.\n",
            encoding="utf-8",
        )
        yield staged


def _persistent_view(state, profile, root, catalog, runs, model_factory, busy, owner_pending, publish_gate,
                     *, demo, secret, runner_options):
    base = profile.revision(root)
    identity = profile.identity(root)
    patch_mode = profile.kind == "python-patch"
    files = PATCH_FILES if patch_mode else VIEW_FILES
    goal, attempt, blocked = _next_attempt(state, profile, catalog, base, identity, files)
    if goal is None:
        return "failed" if blocked else ("queued" if owner_pending() else "finished")
    if busy():
        return "queued" if owner_pending() else "busy"
    resuming = attempt is not None
    if attempt is None:
        attempt = state.start(goal.target, goal.description, goal.acceptance, base, identity, _run_id())
    else:
        attempt = state.save(attempt, status="running", reason=None)
    run_id = attempt.run_id
    log = EventLog(runs / f"{run_id}.jsonl", secrets=[secret] if secret else [])

    def pause(reason="owner_priority"):
        state.save(attempt, status="paused", reason=reason)
        outcome = "queued" if owner_pending() else "busy"
        log.emit("idle_deferred", status=outcome, stage=reason)
        return outcome

    target = catalog / goal.target
    if patch_mode:
        if resuming:
            log.emit("idle_resumed", status="running")
        saved = attempt.checkpoint or {}
        try:
            proposal = prepare_patch(root / profile.source, base, goal, profile.allowed_paths, model_factory,
                                     saved.get("validated_diff"), log, run_id, busy, **runner_options)
        except KeyboardInterrupt:
            pause("interrupted")
            return "failed"
        except SandboxCleanupUnconfirmed:
            state.save(attempt, status="needs_review", reason="sandbox_cleanup_unconfirmed")
            return "failed"
        except (PatchRejected, OSError, subprocess.SubprocessError, ValueError) as error:
            reason = str(error) if isinstance(error, PatchRejected) else "snapshot_failed"
            status = "needs_review" if reason == "checkpoint_invalid" else "failed"
            state.save(attempt, status=status, reason=reason, checkpoint=None, artifacts={})
            log.emit("idle_patch_rejected", status=reason)
            print(f"Python-патч отклонён ({reason}).")
            return "failed"
        if proposal is None:
            return pause()
        patch, paths = proposal
        attempt = state.save(attempt, checkpoint={**saved, "validated_diff": patch.decode("utf-8")})
        staged_bundle = _stage_patch(catalog, patch, paths, base, run_id)
    else:
        staged_bundle = None

    def checkpoint(rule):
        nonlocal attempt
        attempt = state.save(attempt, checkpoint={"rule": rule})

    if not patch_mode and attempt.checkpoint is None:
        tools = ViewTools([goal.target], {goal.target: goal.description}, checkpoint)
        result = _run_view(model_factory(), tools, log, run_id, busy, project_id=profile.id, **runner_options)
        if result.status == "yielded":
            return pause()
        if result.status != "completed" or not tools.proposal:
            reason = "missing_proposal" if result.status == "completed" else result.status
            state.save(attempt, status="failed", reason=reason, checkpoint=None)
            print(result.final_text)
            return "failed"
        attempt = state.save(attempt, checkpoint={**attempt.checkpoint, "steps": result.steps,
                                                 "tool_calls": result.tool_calls})
    elif not patch_mode:
        log.emit("idle_resumed", status="running")

    if not patch_mode:
        saved = attempt.checkpoint
        rule = saved.get("rule")
        try:
            valid = check_view(goal.target, rule)
        except ValueError:
            valid = False
        if not valid:
            state.save(attempt, status="needs_review", reason="checkpoint_invalid")
            return "failed"
        result = SimpleNamespace(steps=saved.get("steps"), tool_calls=saved.get("tool_calls"))
        staged_bundle = _stage_view(catalog, goal.target, rule, run_id, result, demo)
    if busy():
        return pause()
    try:
        with staged_bundle as staged:
            outcome, attempt = _publish_bundle(staged, target, files, state, attempt, profile, root, base,
                                               runs, publish_gate)
        if outcome != "published":
            return pause() if outcome == "paused" else outcome
    except ActivityBusy:
        return pause()
    except KeyboardInterrupt:
        if not patch_mode:
            raise
        attempt = state.attempts()[goal.target]
        pause("interrupted")
        return "failed"
    except (OSError, ConfigError):
        state.save(state.attempts()[goal.target], status="paused", reason="publication_io")
        log.emit("idle_deferred", status="publication_io")
        raise
    state.save(attempt, status="completed", reason=None)
    log.emit("idle_published", status="completed")
    message = "Опубликован Python-патч" if patch_mode else "Добавлено представление"
    print(f"{message} {goal.target}. Отчёт: {target / 'report.md'}")
    return "published"


def _cycle(queue, runs, catalog, model_factory, *, profile, demo, max_steps, max_calls, read_budget, secret,
           context_tokens, service, executor, owner_id):
    store = service.store if service is not None else None

    def postgres_busy():
        return store is not None and store.has_active_tasks(owner_id)

    def owner_pending():
        return queue.has_pending(demo) or postgres_busy()

    @contextmanager
    def publish_gate(state):
        if queue.has_pending(demo):
            yield False
            return
        with store.idle_publication(owner_id, state=state) as allowed:
            yield allowed

    def busy():
        try:
            with activity(runs, exclusive=True):
                if queue.has_pending(demo):
                    return True
        except ActivityBusy:
            return True
        return postgres_busy()

    if service is not None:
        task = service.tick(executor, owner_id=owner_id)
        if task is not None:
            print(f"Поручение PostgreSQL {task.id}: {task.status}.")
            return "owner_failed" if task.status == "failed" else "owner_done"
        if postgres_busy():
            print("Фоновая работа отложена: есть активное поручение PostgreSQL.")
            return "busy"

    with activity(runs, exclusive=True):
        task = queue.claim_next(demo)
    if task is not None:
        print(f"Выполняю поручение владельца #{task['id']}.")
        try:
            success = run_assignment(queue.root, DemoModel() if demo else model_factory(),
                                     project=Path(task["project"]), task=task["task"], skill_mode=not demo,
                                     max_steps=max_steps, max_calls=max_calls, read_budget=read_budget,
                                     secret=secret, run_id=task["run_id"], queued=True, context_tokens=context_tokens)
        except (OSError, ValueError, SkillError):
            success = queue.has_report(task["run_id"])
            if not success:
                print("Ошибка доступа к файлам или настройки поручения.")
        queue.finish(task, success)
        print(f"Поручение #{task['id']}: {'done' if success else 'failed'}.")
        return "owner_done" if success else "owner_failed"

    runner_options = dict(max_steps=max_steps, max_calls=max_calls, context_tokens=context_tokens)
    if store is not None:
        with store.idle_project(owner_id, profile.id) as state:
            if state is None:
                return "busy"
            return _persistent_view(state, profile, queue.root, catalog, runs, model_factory, busy, owner_pending,
                                    publish_gate, demo=demo, secret=secret, runner_options=runner_options)

    goals = {goal.target: goal.description for goal in profile.goals}
    pending = _pending_work(catalog, goals)
    if not pending:
        with activity(runs, exclusive=True):
            if queue.has_pending(demo):
                return "queued"
        print(f"План {profile.id} выполнен.")
        return "finished"
    run_id = _run_id()
    tools = ViewTools(pending, goals)
    log = EventLog(runs / f"{run_id}.jsonl", secrets=[secret] if secret else [])
    result = _run_view(model_factory(), tools, log, run_id, busy, project_id=profile.id, **runner_options)
    if result.status == "yielded":
        if owner_pending():
            log.emit("idle_deferred", status="queued")
            return "queued"
        raise ActivityBusy
    if result.status != "completed" or not tools.proposal:
        print(result.final_text)
        print("За цикл не подготовлено завершённое изменение.")
        return "failed"
    name, rule = tools.proposal
    try:
        with _stage_view(catalog, name, rule, run_id, result, demo) as view:
            with activity(runs, exclusive=True):
                if queue.has_pending(demo):
                    log.emit("idle_deferred", status="queued")
                    return "queued"
                target = catalog / name
                if target.exists() or target.is_symlink():
                    raise ConfigError(f"Путь представления {name} уже занят.")
                view.rename(target)
    except ActivityBusy:
        log.emit("idle_deferred", status="busy")
        raise
    log.emit("idle_published", status="completed")
    print(f"Добавлено представление {name}. Отчёт: {catalog / name / 'report.md'}")
    return "finished" if len(pending) == 1 else "published"


def run_idle(root, model_factory, *, demo, max_steps, max_calls, read_budget, secret, context_tokens,
             interval=None, runtime=None, owner_id="local-owner", profile_file=None):
    runs = root / "runs"
    queue = TaskQueue(root)
    service, executor = build_service(runtime) if runtime is not None else (None, None)
    profile = load_idle_profile(profile_file, demo=demo)
    if profile.kind == "python-patch" and service is None:
        raise ConfigError("Для Python-патча настройте ASSISTANT_DATABASE_URL.")
    catalog = root / profile.catalog
    if service is not None:
        service.store.initialize_schema()
    while True:
        try:
            with activity(runs / "idle-worker", exclusive=True):
                # Each separate assignment or pet-project cycle gets a fresh task budget.
                outcome = _cycle(queue, runs, catalog, model_factory, profile=profile, demo=demo, max_steps=max_steps,
                                 max_calls=max_calls, read_budget=read_budget, secret=secret,
                                 context_tokens=context_tokens, service=service, executor=executor, owner_id=owner_id)
        except ActivityBusy:
            print("Автономная работа отложена: занят сеанс ассистента.")
            outcome = "busy"
        if outcome == "queued":
            continue
        if outcome == "failed" or (interval is None and outcome == "owner_failed"):
            return 1
        if interval is None or outcome == "finished":
            return 0
        time.sleep(interval)
