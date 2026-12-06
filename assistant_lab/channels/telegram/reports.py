"""Send progress reports to the owner's private Telegram topic."""

from datetime import timezone
import logging

from aiohttp import ClientConnectorError
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile

from ...idle_summary import render_idle_summary


TOPIC_TITLE = "Отчёты"
_REPORT_LOCK_NAMESPACE = 724816206
_CONNECT_RETRY_SECONDS = 10
_TASK_STATUS = {
    "queued": "В очереди",
    "running": "В работе",
    "paused": "Пауза",
    "failed": "Ошибка",
    "needs_review": "Нужна проверка",
}
_TASK_REASON = {
    "owner_priority": "приоритет поручений владельца",
    "interrupted": "работа прервана",
    "publication_io": "ошибка записи при публикации",
}
_SCAN_STATUS = {
    "running": "идёт анализ проекта",
    "queued": "по итогам последнего анализа добавлена задача",
    "paused": "анализ приостановлен",
    "duplicate": "последнее предложение уже есть в плане",
    "no_goal": "подходящая задача пока не найдена",
    "failed": "ошибка анализа",
    "limit_reached": "достигнут лимит модели",
}


def _task_line(row):
    goal = " ".join(row["goal"].split())
    reason = row["reason"]
    detail = f" ({_TASK_REASON.get(reason, reason)})" if reason else ""
    return f"- {row['project']}/{row['target']} — {_TASK_STATUS[row['status']]}{detail}. Цель: {goal}"


def _render_progress(checked_at, tasks, changes, scans, owner_busy, results):
    stamp = checked_at.astimezone(timezone.utc).isoformat(timespec="seconds")
    lines = ["Ход фоновой работы", f"Срез: {stamp}", ""]
    if owner_busy:
        lines.append("Поручение владельца имеет приоритет.")
    if not any(row["status"] in {"queued", "running", "paused"} for row in tasks):
        lines.append("Нет активных фоновых задач.")
    lines.extend(_task_line(row) for row in tasks)
    for row in scans:
        status = _SCAN_STATUS.get(row["status"], row["status"])
        lines.append(f"- {row['project']} — поиск новых задач: {status}.")
    if changes:
        lines.extend(["", "Паузы и ошибки за интервал:"])
        lines.extend(_task_line(row) for row in changes)
    lines.extend(["", render_idle_summary(results, markdown=False) if results
                  else "За этот интервал новых завершённых результатов нет."])
    return "\n".join(lines)


def _enqueue_due(conn, store, owner):
    window = conn.execute("""
        SELECT now() AS checked_at,coalesce(c.last_check_at,now()-interval '10 minutes') AS since,
            EXISTS (SELECT 1 FROM assistant_lab.tg_reported_attempts r WHERE r.owner_id=c.owner_id) AS reported
        FROM assistant_lab.tg_report_channels c WHERE c.owner_id=%s AND c.next_check_at<=now()
        """, (owner,)).fetchone()
    if not window:
        return
    conn.execute("""
        UPDATE assistant_lab.tg_report_channels SET last_check_at=%s,next_check_at=%s+interval '10 minutes'
        WHERE owner_id=%s
        """, (window["checked_at"], window["checked_at"], owner))

    tasks = conn.execute("""
        SELECT t.project,t.target,t.goal,a.run_id,coalesce(a.status,'queued') AS status,a.reason
        FROM assistant_lab.idle_tasks t LEFT JOIN assistant_lab.idle_attempts a
            ON a.task_id=t.id AND a.attempt=t.current_attempt
        WHERE t.owner_id=%s AND (a.status IN ('running','paused','failed','needs_review')
            OR (t.current_attempt=0 AND t.growth IS NOT NULL))
        ORDER BY t.project,t.target
        """, (owner,)).fetchall()
    scans = conn.execute("""
        SELECT project,status FROM assistant_lab.idle_growth_scans WHERE owner_id=%s ORDER BY project
        """, (owner,)).fetchall()
    results = conn.execute("""
        SELECT t.project,t.target,t.goal,a.attempt,a.run_id,a.base_commit,a.updated_at,a.artifacts
        FROM assistant_lab.idle_tasks t JOIN assistant_lab.idle_attempts a ON a.task_id=t.id
        WHERE t.owner_id=%s AND a.status='completed' AND NOT EXISTS (
            SELECT 1 FROM assistant_lab.tg_reported_attempts r WHERE r.owner_id=t.owner_id AND r.run_id=a.run_id)
        ORDER BY t.project,a.updated_at DESC,t.target,a.attempt
        """, (owner,)).fetchall()
    changes = conn.execute("""
        SELECT DISTINCT t.project,t.target,t.goal,a.run_id,e->>'status' AS status,e->>'reason' AS reason
        FROM assistant_lab.idle_tasks t JOIN assistant_lab.idle_attempts a ON a.task_id=t.id
        CROSS JOIN LATERAL jsonb_array_elements(a.transitions) e
        WHERE t.owner_id=%s AND a.updated_at>=%s AND e->>'status' IN ('paused','failed','needs_review')
            AND (e->>'time')::timestamptz>=%s AND (e->>'time')::timestamptz<%s
        ORDER BY t.project,t.target,a.run_id,status,reason
        """, (owner, window["since"], window["since"], window["checked_at"])).fetchall()
    if not (tasks or scans or results or changes or window["reported"]):
        return
    conn.execute("""
        INSERT INTO assistant_lab.tg_reported_attempts(owner_id,run_id)
        SELECT %s,run_id FROM unnest(%s::text[]) AS run_id
        ON CONFLICT DO NOTHING
        """, (owner, [row["run_id"] for row in results]))
    body = _render_progress(window["checked_at"], tasks, [row for row in changes if row not in tasks], scans,
                            store._has_active_tasks(conn, owner), results)
    conn.execute("INSERT INTO assistant_lab.tg_report_deliveries(owner_id,body) VALUES(%s,%s)", (owner, body))


async def _send(bot, chat, thread, body):
    # Keep one Telegram request per report, including reports that exceed the message limit.
    if len(body.encode("utf-16-le")) <= 4096 * 2:
        return await bot.send_message(chat, body, message_thread_id=thread, disable_notification=True)
    document = BufferedInputFile(body.encode("utf-8"), filename="idle-summary.txt")
    return await bot.send_document(chat, document, caption="Сводка фоновых задач",
                                   message_thread_id=thread, disable_notification=True)


async def deliver_report(store, bot, owner):
    with store.connection() as conn:
        conn.autocommit = True
        locked = conn.execute("SELECT pg_try_advisory_lock(%s,hashtext(%s)) AS locked",
                              (_REPORT_LOCK_NAMESPACE, owner)).fetchone()["locked"]
        if not locked:
            return False

        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute("""
                INSERT INTO assistant_lab.tg_report_channels(owner_id)
                SELECT owner_id FROM assistant_lab.tg_owner WHERE owner_id=%s AND user_id IS NOT NULL
                ON CONFLICT DO NOTHING
                """, (owner,))
            channel = conn.execute("""
                SELECT c.thread_id,c.topic_state,o.user_id FROM assistant_lab.tg_report_channels c
                JOIN assistant_lab.tg_owner o USING(owner_id) WHERE owner_id=%s AND o.user_id IS NOT NULL
                """, (owner,)).fetchone()
            if not channel or channel["topic_state"] in {"failed", "unknown"}:
                return False
            if channel["topic_state"] == "creating":
                conn.execute("UPDATE assistant_lab.tg_report_channels SET topic_state='unknown' WHERE owner_id=%s",
                             (owner,))
                logging.warning("Telegram: исход создания темы отчётов неизвестен")
                return False
            interrupted = conn.execute("""
                UPDATE assistant_lab.tg_report_deliveries SET state='unknown'
                WHERE owner_id=%s AND state='sending' RETURNING id
                """, (owner,)).fetchone()
            if interrupted:
                logging.warning("Telegram: исход доставки отчёта %s неизвестен", interrupted["id"])

            _enqueue_due(conn, store, owner)
            report = conn.execute("""
                SELECT id,body,available_at<=clock_timestamp() AS ready
                FROM assistant_lab.tg_report_deliveries
                WHERE owner_id=%s AND state='pending' ORDER BY id LIMIT 1
                """, (owner,)).fetchone()
            if not report or not report["ready"]:
                return False

            creating_topic = channel["thread_id"] is None
            if creating_topic:
                conn.execute("UPDATE assistant_lab.tg_report_channels SET topic_state='creating' WHERE owner_id=%s",
                             (owner,))
            else:
                conn.execute("UPDATE assistant_lab.tg_report_deliveries SET state='sending' WHERE id=%s",
                             (report["id"],))

        # A committed marker prevents a repeat if Telegram accepts a request and the process loses the reply.
        result, delay = None, None
        try:
            if creating_topic:
                result = await bot.create_forum_topic(channel["user_id"], TOPIC_TITLE)
            else:
                result = await _send(bot, channel["user_id"], channel["thread_id"], report["body"])
        except TelegramRetryAfter as error:
            delay = error.retry_after
            state = "pending"
        except TelegramNetworkError as error:
            if isinstance(error.__context__, ClientConnectorError):
                delay = _CONNECT_RETRY_SECONDS
                state = "pending"
            else:
                state = "unknown"
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramUnauthorizedError):
            state = "failed"
        except Exception:
            state = "unknown"
        else:
            state = "sent"

        with conn.transaction():
            if creating_topic:
                conn.execute("""
                    UPDATE assistant_lab.tg_report_channels SET topic_state=%s,thread_id=%s WHERE owner_id=%s
                    """, ("ready" if result else state, result.message_thread_id if result else None, owner))
            else:
                conn.execute("""
                    UPDATE assistant_lab.tg_report_deliveries SET state=%s,message_id=%s WHERE id=%s
                    """, (state, result.message_id if result else None, report["id"]))
            if delay is not None:
                conn.execute("""
                    UPDATE assistant_lab.tg_report_deliveries
                    SET available_at=clock_timestamp()+make_interval(secs=>%s) WHERE id=%s
                    """, (delay, report["id"]))
        if state in {"failed", "unknown"}:
            logging.warning("Telegram: отчёт %s, операция %s, статус %s",
                            report["id"], "создание темы" if creating_topic else "отправка", state)
        return state == "sent"
