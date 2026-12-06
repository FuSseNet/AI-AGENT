"""Read-only project analysis that can propose a verified Study Planner goal."""

from itertools import product
from pathlib import Path
import subprocess

from study_planner import ALL_TASKS, SORT_FIELDS, STATUSES, apply_view, check_view_name
from study_planner.roadmap import BACKLOG, CHECK_TASKS, check_view

from .agent import AgentRunner, SYSTEM_PROMPT
from .idle_patch import _git
from .idle_profile import GrowthGoal
from .owner import prepare_context


SOURCE_PATHS = ("study_planner/__init__.py", "study_planner/__main__.py")


def project_sources(root, profile, revision, read_budget):
    source = root / profile.source
    packaged = Path(__file__).resolve().parent.parent
    sources = {}
    for path in SOURCE_PATHS:
        if revision.startswith("package:"):
            data = (packaged / path).read_bytes()
        else:
            result = _git(source, "cat-file", "blob", f"{revision}:{path}")
            if result.returncode:
                continue
            data = result.stdout
        if read_budget <= 0:
            break
        # Share the available budget with the remaining files.
        limit = read_budget // (len(SOURCE_PATHS) - len(sources))
        sources[path] = {"text": data[:limit].decode("utf-8", errors="ignore"), "truncated": len(data) > limit}
        read_budget -= min(len(data), limit)
    return sources


def _titles(rule):
    return tuple(task["title"] for task in apply_view(CHECK_TASKS, rule))


class GrowthTools:
    definitions = [
        {"type": "function", "function": {"name": "inspect_project",
         "description": "Прочитать исходники, текущий план и контрольные задания Study Planner.",
         "strict": True, "parameters": {"type": "object", "properties": {},
                                        "required": [], "additionalProperties": False}}},
        {"type": "function", "function": {"name": "propose_growth_goal",
         "description": "Предложить одно новое, полезное и проверяемое представление списка заданий.",
         "strict": True, "parameters": {"type": "object", "properties": {
             "target": {"type": "string"}, "description": {"type": "string"},
             "source_path": {"type": "string"}, "finding": {"type": "string"},
             "expected_titles": {"type": "array", "items": {"type": "string"}},
         }, "required": ["target", "description", "source_path", "finding", "expected_titles"],
             "additionalProperties": False}}},
    ]

    def __init__(self, sources, goals, catalog):
        self.sources = sources
        self.goals = {name: description for name, (description, _) in BACKLOG.items()}
        self.goals.update({goal.target: goal.description for goal in goals})
        self.catalog = catalog
        self.existing_orders = {order for _, order in BACKLOG.values()} | {_titles(ALL_TASKS)}
        self.existing_orders.update(goal.expected_titles for goal in goals if isinstance(goal, GrowthGoal))
        self.inspected = False
        self.proposal = None

    def execute(self, name, arguments):
        if name == "inspect_project" and arguments == {}:
            self.inspected = True
            return {"ok": True, "sources": self.sources, "existing_goals": self.goals,
                    "existing_orders": sorted(self.existing_orders), "fixture": CHECK_TASKS,
                    "statuses": STATUSES, "sort_fields": SORT_FIELDS}
        if (name != "propose_growth_goal" or not self.inspected or self.proposal is not None
                or set(arguments) != {"target", "description", "source_path", "finding", "expected_titles"}):
            return {"ok": False, "error": "Сначала изучи проект и предложи одну задачу с критериями."}
        target, description = arguments["target"], arguments["description"]
        source_path, finding = arguments["source_path"], arguments["finding"]
        expected = arguments["expected_titles"]
        try:
            check_view_name(target)
        except ValueError:
            return {"ok": False, "error": "Недопустимое имя цели."}
        if target in self.goals or (self.catalog / target).exists() or (self.catalog / target).is_symlink():
            return {"ok": False, "error": "Цель с таким именем уже есть."}
        if (not isinstance(source_path, str) or source_path not in self.sources or not self.sources[source_path]["text"]
                or any(not isinstance(text, str) or not text.strip() or len(text) > 1024 or "\0" in text
                       for text in (description, finding))):
            return {"ok": False, "error": "Укажи просмотренный исходник, наблюдение и конкретную пользу."}
        if (not isinstance(expected, list) or not 1 <= len(expected) <= len(CHECK_TASKS)
                or not all(isinstance(title, str) for title in expected)):
            return {"ok": False, "error": "Укажи ожидаемые названия заданий по порядку."}
        order = tuple(expected)
        if order in self.existing_orders:
            return {"ok": False, "error": "Такой результат уже покрыт планом проекта."}
        rules = ({"status": status, "sort_by": field, "descending": descending}
                 for status, field, descending in product(STATUSES, SORT_FIELDS, (False, True)))
        if not any(check_view(target, rule, expected=order) for rule in rules):
            return {"ok": False, "error": "Критерий невозможно выполнить средствами текущего планировщика."}
        acceptance = ("Порядок на контрольной выборке: " + ", ".join(order),
                      "Тот же порядок при обратном входе. Пустой список остаётся пустым.")
        self.proposal = GrowthGoal(target, description.strip(), acceptance, order, source_path, finding.strip())
        return {"ok": True, "status": "criteria_validated"}


def analyze_growth(model, root, profile, revision, goals, catalog, log, run_id, busy,
                   *, read_budget, max_steps, max_calls, context_tokens):
    try:
        sources = project_sources(root, profile, revision, read_budget)
    except (OSError, subprocess.SubprocessError):
        return "source_unavailable", None
    if not any(source["text"] for source in sources.values()):
        return "source_unavailable", None
    tools = GrowthTools(sources, goals, catalog)
    prompt = (SYSTEM_PROMPT + "\nПрочитай проект через inspect_project. Найди один пробел в рабочих "
              "сценариях пользователя Study Planner и предложи его как новую задачу через propose_growth_goal. "
              "Укажи конкретную пользу, наблюдение из прочитанного исходника и точный порядок названий "
              "заданий на контрольной выборке. Предлагай только представления, поддерживаемые текущими "
              "фильтрами и сортировкой. Если подходящей идеи нет, заверши анализ без предложения.")
    runner = AgentRunner(model, tools, log, max_steps=max_steps, max_tool_calls=max_calls,
                         should_yield=busy, system_prompt=prompt,
                         context_manager=prepare_context(model, run_id, log, context_tokens))
    result = runner.run(f"Найди следующую проверяемую цель для проекта {profile.id}.")
    if result.status == "yielded":
        return "paused", None
    if result.status != "completed":
        return result.status, None
    return ("proposal", tools.proposal) if tools.proposal is not None else ("no_goal", None)
