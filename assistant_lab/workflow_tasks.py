"""Run the existing skill planner/workflows as one durable queue task."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

from .context import ContextManager
from .gateway import PurposeChatModel
from .planner import ModelPlanner, PlanningError
from .service import ExecutionOutcome
from .skills import SkillRegistry
from .storage import checked_id, checked_text
from .workflows import WorkflowError, WorkflowRunner, project_comparison_plan, validate_project_roots


def workflow_metadata(projects: list[Path], mode: str) -> dict:
    """For a trusted channel: explicitly grant project roots before submission."""
    if not isinstance(mode, str) or mode not in {"auto_plan", "compare_projects"}:
        raise WorkflowError("Неизвестный режим workflow.")
    roots = validate_project_roots(projects, min_count=2 if mode == "compare_projects" else 1)
    return {"kind": "workflow", "mode": mode, "projects": [str(root) for root in roots]}


def _validated(task) -> tuple[str, tuple[Path, ...]]:
    data = task.metadata
    required = {"kind", "mode", "projects"}
    if (not isinstance(data, dict) or not required <= set(data)
            or set(data) - required - {"source", "turn_number"} or data["kind"] != "workflow"):
        raise WorkflowError("Некорректные метаданные workflow.")
    if ("source" in data and (not isinstance(data["source"], str) or data["source"] not in {"cli", "tui", "telegram"})
            or "turn_number" in data and (type(data["turn_number"]) is not int
                or not 1 <= data["turn_number"] < 2**63)):
        raise WorkflowError("Некорректные метаданные канала workflow.")
    projects = data["projects"]
    if (not isinstance(projects, list) or not 1 <= len(projects) <= 4
            or any(not isinstance(p, str) or not p or len(p) > 4096
                   or not Path(p).is_absolute() for p in projects)):
        raise WorkflowError("Workflow требует явно разрешённые абсолютные пути проектов.")
    checked_text(task.goal, "Поручение workflow", 32_768)
    if data["mode"] == "auto_plan" and len(task.goal) > 16_384:
        raise PlanningError("Поручение планировщика ограничено 16384 символами.")
    clean = workflow_metadata([Path(p) for p in projects], data["mode"])
    return clean["mode"], tuple(Path(p) for p in clean["projects"])


def _new_output(root: Path, task_id: str, run_id: str) -> Path:
    path = root / "runs" / "tasks" / checked_id(task_id) / "workflow" / checked_id(run_id)
    for folder in [*reversed(path.parents), path]:
        if os.path.lexists(folder):
            info = folder.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise WorkflowError("Каталог артефактов workflow не должен быть ссылкой.")
            if folder == path:
                raise WorkflowError("Артефакты этой попытки уже существуют; повтор не выполняется автоматически.")
        else:
            folder.mkdir()
    return path


def _write_json(path: Path, value: dict) -> None:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    if len(raw) > 1_048_576:
        raise WorkflowError("Артефакт workflow превышает 1 МиБ.")
    with path.open("xb") as file:
        file.write(raw + b"\n")


def _brief(text: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= 8192:
        return text
    return encoded[:8000].decode("utf-8", errors="ignore") + "\n[Ответ сокращён; полный текст в result.json.]"


def execute_workflow_task(task, config, gateway, log, *, toolset_wrapper=None,
                          clarifications=None) -> ExecutionOutcome:
    """One gateway/budget; fresh stage histories; no implicit path permissions."""
    mode, roots = _validated(task)  # Recheck on worker; a queued path may have changed.
    output = _new_output(config.root, task.id, task.run_id)
    relative = lambda path: path.relative_to(config.root).as_posix()
    registry = SkillRegistry()
    context = ContextManager(gateway,
                             context_tokens=config.number("CONTEXT_TOKENS", 8192, 1_000_000),
                             reply_tokens=gateway.max_tokens)
    planning_requests = 0
    if mode == "auto_plan":
        planner = ModelPlanner(PurposeChatModel(gateway, "planning", context), registry, log)
        proposal = (planner.plan(task.goal, list(roots), clarifications=clarifications)
                    if clarifications else planner.plan(task.goal, list(roots)))
        planning_requests = proposal.requests
        if proposal.status != "ready":
            _write_json(output / "planning.json", {"status": proposal.status, "message": proposal.message,
                                                  "requests": proposal.requests})
            return ExecutionOutcome("waiting_input" if proposal.status == "clarification" else "failed",
                                    _brief(proposal.message),
                                    "planning_clarification" if proposal.status == "clarification" else "planning_failed",
                                    {"text": _brief(proposal.message), "planning_requests": planning_requests,
                                     "artifact_directory": relative(output), "stages": []})
        steps = list(proposal.steps)
    else:
        steps = project_comparison_plan(list(roots), task.goal)

    aliases = {os.path.normcase(str(root)): f"project-{n}" for n, root in enumerate(roots, 1)}
    plan = {"mode": mode, "projects": [{"alias": f"project-{n}", "name": p.name}
                                      for n, p in enumerate(roots, 1)], "steps": []}
    for step in steps:
        plan["steps"].append({"id": step.step_id, "skill": step.skill, "task": step.task,
                              "project": aliases[os.path.normcase(str(step.project_dir))] if step.project_dir else None,
                              "depends_on": list(step.depends_on)})
    _write_json(output / "plan.json", plan)
    outcome = WorkflowRunner(gateway, registry, log, output,
                             max_steps=config.number("MAX_STEPS", 12, 50),
                             max_tool_calls=config.number("MAX_TOOL_CALLS", 20, 50),
                             read_budget=config.number("READ_BUDGET", 4096, 1_048_576),
                             context_manager=context, toolset_wrapper=toolset_wrapper).run(steps)
    stage_skills = {step.step_id: step.skill for step in steps}
    stages = [{"id": stage.step_id, "skill": stage_skills[stage.step_id],
               "status": stage.result.status, "steps": stage.result.steps,
               "tool_calls": stage.result.tool_calls,
               "report": relative(stage.report_path) if stage.report_path else None}
              for stage in outcome.stages]
    dependencies = {dep for step in steps for dep in step.depends_on}
    final_reports = [s["report"] for s in stages
                     if s["report"] and s["status"] == "completed" and s["id"] not in dependencies]
    status = "completed" if outcome.status == "completed" else "failed"
    result = {"text": _brief(outcome.final_text), "workflow_status": outcome.status,
              "planning_requests": planning_requests, "stage_model_requests": outcome.steps,
              "model_requests": gateway.budget.requests, "tool_calls": outcome.tool_calls,
              "plan": relative(output / "plan.json"), "artifact_directory": relative(output),
              "final_reports": final_reports, "stages": stages}
    _write_json(output / "result.json", {**result, "text": outcome.final_text})
    return ExecutionOutcome(status, result["text"], None if status == "completed" else "workflow_" + outcome.status,
                            result)
