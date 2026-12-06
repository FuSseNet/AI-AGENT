"""Send completed background results to the owner's private Telegram topic."""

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


def _enqueue_due(conn, store, owner):
    due = conn.execute("""
        UPDATE assistant_lab.tg_report_channels
        SET next_check_at=clock_timestamp()+interval '10 minutes'
        WHERE owner_id=%s AND next_check_at<=clock_timestamp() RETURNING owner_id
        """, (owner,)).fetchone()
    if not due:
        return

    results = store.idle_results(owner)
    if not results:
        return
    queued = conn.execute("""
        INSERT INTO assistant_lab.tg_reported_attempts(owner_id,run_id)
        SELECT %s,run_id FROM unnest(%s::text[]) AS run_id
        ON CONFLICT DO NOTHING RETURNING run_id
        """, (owner, [row["run_id"] for row in results])).fetchall()
    new_runs = {row["run_id"] for row in queued}
    if new_runs:
        body = render_idle_summary([row for row in results if row["run_id"] in new_runs], markdown=False)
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
