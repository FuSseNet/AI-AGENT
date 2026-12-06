"""Markdown digest of persisted background results."""

from datetime import timezone
from itertools import groupby
from operator import itemgetter
import re


def _inline(value: str, markdown: bool) -> str:
    text = " ".join(value.split())
    return re.sub(r"([\\`*_\[\]<>~&])", r"\\\1", text) if markdown else text


def render_idle_summary(rows: list[dict], *, markdown: bool = True) -> str:
    lines = ["# Сводка фоновых задач" if markdown else "Сводка фоновых задач", ""]
    if not rows:
        return "\n".join([*lines, "Завершённых фоновых задач по выбранным параметрам нет."])

    lines.extend([f"Завершено задач: {len(rows)}.", ""])
    for project, results in groupby(rows, key=itemgetter("project")):
        heading = "## " if markdown else ""
        lines.extend([heading + _inline(project, markdown), ""])
        for row in results:
            target = _inline(row["target"], markdown)
            if markdown:
                target = f"**{target}**"
            updated = row["updated_at"].astimezone(timezone.utc).isoformat(timespec="seconds")
            lines.extend([
                f"- {target} — {_inline(row['goal'], markdown)}",
                f"  - Завершено: {updated}. Попытка: {row['attempt']}.",
                f"  - Запуск: {_inline(row['run_id'], markdown)}. "
                f"Базовый коммит: {_inline(row['base_commit'], markdown)}.",
            ])
            for key, label in (("report", "Отчёт"), ("view", "Представление"), ("patch", "Патч")):
                path = row["artifacts"].get(key)
                if path:
                    lines.append(f"  - {label}: {_inline(path, markdown)}")
        lines.append("")
    return "\n".join(lines).rstrip()
