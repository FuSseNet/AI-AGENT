"""Local metadata-only HTML snapshot. No prompts, keys, remote scripts or assets."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape


def render_dashboard(rows: list[dict]) -> str:
    owner_rows = [row for row in rows if row.get("kind") != "idle"]
    measured = sum(int(r["measured_tokens"]) for r in owner_rows)
    unknown = sum(int(r["unknown_requests"]) for r in owner_rows)
    requests = sum(int(r["requests"]) for r in owner_rows)
    reserve = sum(int(r["unknown_reserve"]) for r in owner_rows)
    body = []
    for row in rows:
        idle = row.get("kind") == "idle"
        usage = ["—"] * 5 if idle else [row["requests"], row["measured_tokens"], row["unknown_requests"],
                                         row["unknown_reserve"], f'{float(row["duration_ms"])/1000:.2f}']
        cells = [row["id"], "Фоновая (idle)" if idle else "Поручение", row.get("project"), row.get("goal"),
                 row["status"], row.get("attempt"), row.get("reason"), *usage]
        history = []
        for item in row.get("attempts") or ():
            transitions = []
            for entry in item["transitions"]:
                label = f'{entry["time"]} · {entry["status"]}'
                if entry.get("reason"):
                    label += f' · {entry["reason"]}'
                transitions.append(f"<li>{escape(label)}</li>")
            label = escape(f'{item["attempt"]}. {item["status"]} · {item["run_id"]} · {item["base_commit"]}')
            history.append(f'<li>{label}<ul>{"".join(transitions)}</ul></li>')
        details = f'<details><summary>Попытки</summary><ul>{"".join(history)}</ul></details>' if history else "—"
        body.append("<tr>" + "".join("<td>" + escape(str(c)) + "</td>" if c is not None else "<td>—</td>"
                                     for c in cells) + "<td>" + details + "</td></tr>")
    return """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Ассистент — задачи и расход</title><style>
body{font:16px system-ui;background:#101824;color:#eef3fa;margin:2rem}h1{font-size:1.6rem}
.stats{display:flex;gap:1rem;flex-wrap:wrap}.stat{padding:1rem;background:#1e2b3e;border-radius:12px}
strong{display:block;font-size:1.8rem;color:#79dec2}p{color:#bdcada;max-width:85ch}
table{border-collapse:collapse;width:100%;margin-top:2rem;font-size:14px}td,th{padding:.6rem;text-align:left;border-bottom:1px solid #34445a}
.scroll{overflow:auto}td:first-child{font-family:monospace}
</style><h1>Задачи и расход локального ассистента</h1>""" + (
        f'<p>Снимок на {datetime.now(timezone.utc).isoformat(timespec="seconds")}. '
        f'Показано последних задач: {len(rows)}. Для обновления повторно выполни команду dashboard.</p>'
        f'<div class="stats"><div class="stat"><strong>{requests}</strong>запросов</div>'
        f'<div class="stat"><strong>{measured}</strong>измеренных токенов</div>'
        f'<div class="stat"><strong>{unknown}</strong>запросов с неизвестным usage</div>'
        f'<div class="stat"><strong>{reserve}</strong>резерв токенов для них</div></div>'
        '<p>Неизвестный расход не считается нулевым. Резерв — оценка приложения. '
        'Длительность ниже — сумма запросов к шлюзу. Денежная стоимость локального оборудования '
        'не рассчитана; эти токены не являются денежным счётом провайдера.</p>'
        '<p>Расход фоновых задач записывается в JSONL и LiteLLM.</p>'
        '<div class="scroll"><table><thead><tr><th>Задача</th><th>Тип</th><th>Проект</th><th>Цель</th>'
        '<th>Статус</th><th>Попытка</th><th>Причина</th><th>Запросы</th>'
        '<th>Токены</th><th>Без usage</th><th>Резерв</th><th>Шлюз, сек</th><th>История</th></tr></thead><tbody>'
        + "".join(body) + '</tbody></table></div></html>')
