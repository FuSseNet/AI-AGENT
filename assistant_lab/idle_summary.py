"""Markdown digest of persisted background results."""

from datetime import timezone
from itertools import groupby
from operator import itemgetter
import re


def _inline(value: str) -> str:
    return re.sub(r"([\\`*_\[\]<>~&])", r"\\\1", " ".join(value.split()))


def render_idle_summary(rows: list[dict]) -> str:
    lines = ["# Сводка фоновых задач", ""]
    if not rows:
        return "\n".join([*lines, "Завершённых фоновых задач по выбранным параметрам нет."])

    lines.extend([f"Завершено задач: {len(rows)}.", ""])
    for project, results in groupby(rows, key=itemgetter("project")):
        lines.extend([f"## {_inline(project)}", ""])
        for row in results:
            updated = row["updated_at"].astimezone(timezone.utc).isoformat(timespec="seconds")
            lines.extend([
                f"- **{_inline(row['target'])}** — {_inline(row['goal'])}",
                f"  - Завершено: {updated}. Попытка: {row['attempt']}.",
                f"  - Запуск: {_inline(row['run_id'])}. Базовый коммит: {_inline(row['base_commit'])}.",
            ])
            for key, label in (("report", "Отчёт"), ("view", "Представление"), ("patch", "Патч")):
                path = row["artifacts"].get(key)
                if path:
                    lines.append(f"  - {label}: {_inline(path)}")
        lines.append("")
    return "\n".join(lines).rstrip()
