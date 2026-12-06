"""Deliver committed events independently of model execution."""
import asyncio
import logging
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .reports import deliver_report


def chunks(text, size=3500):
    # UTF-16 units are a conservative bound for Telegram, including emoji.
    part, units = [], 0
    for char in text:
        width = 2 if ord(char) > 65535 else 1
        if units + width > size:
            yield "".join(part)
            part, units = [], 0
        part.append(char)
        units += width
    if part:
        yield "".join(part)


async def deliver(conn, bot, owner, chat, event):
    cid = event.get("conversation")
    thread = event.get("thread")
    if cid:
        topic = conn.execute("SELECT * FROM assistant_lab.tg_topics WHERE owner_id=%s AND conversation_id=%s FOR UPDATE",
                             (owner, cid)).fetchone()
        thread = topic["thread_id"]
        if event.get("kind") == "rename":
            if thread is not None:
                try:
                    await bot.edit_forum_topic(chat, thread, name=topic["title"])
                except TelegramBadRequest as error:
                    if "not modified" not in error.message.lower() and "not_modified" not in error.message.lower():
                        raise
            return
        if thread is None:
            title = conn.execute("SELECT assistant_lab.tg_title(%s) AS title", (cid,)).fetchone()["title"]
            created = await bot.create_forum_topic(chat, title)
            thread = created.message_thread_id
            conn.execute("UPDATE assistant_lab.tg_topics SET thread_id=%s,title=%s WHERE conversation_id=%s", (thread,title,cid))
    text = event.get("text", "")
    markup = None
    if event.get("menu"):
        username = (await bot.me()).username
        buttons = []
        for conversation in event["menu"]:
            link = conn.execute("SELECT title,thread_id FROM assistant_lab.tg_topics WHERE conversation_id=%s AND owner_id=%s",
                                (conversation, owner)).fetchone()
            if link and link["thread_id"]:
                label, target = link["title"], str(link["thread_id"])
            else:
                label, target = "Подключить разговор "+conversation[:8], "?start=open_"+conversation
            url = f"https://t.me/{username}" + (target if target.startswith("?") else "/"+target)
            buttons.append([InlineKeyboardButton(text=label, url=url)])
        markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    card = None
    task_id = event.get("task")
    if task_id:
        task = conn.execute("SELECT * FROM assistant_lab.tasks WHERE id=%s AND owner_id=%s", (task_id, owner)).fetchone()
        number = task["metadata"].get("turn_number", "–")
        incoming = task["metadata"].get("source") == "telegram"
        pending = event["status"] == "queued"
        prefix = f"№{number} · "
        body = "В очереди"
        if not pending:
            answer = conn.execute("""SELECT content FROM assistant_lab.messages WHERE conversation_id=%s
                AND task_id=%s AND role='assistant' ORDER BY sequence DESC LIMIT 1""", (cid, task_id)).fetchone()
            if task["status"] in {"canceled", "interrupted"}:
                body = (task["result"] or {}).get("text") or task["error_code"] or task["status"]
            else:
                body = answer["content"] if answer else task["error_code"] or event["status"]
        if incoming:
            text = prefix + body
        else:
            channel = "TUI" if task["metadata"].get("source") == "tui" else "CLI"
            text = f"{prefix}из {channel}\nВы: {task['goal']}\n\nАссистент: {body}"
        if pending:
            # Keep the editable placeholder to one message; full text follows at completion.
            text = next(chunks(text, 3400))
        card = conn.execute("SELECT message_id FROM assistant_lab.tg_cards WHERE task_id=%s", (task_id,)).fetchone()
    for index, part in enumerate(chunks(text)):
        if card and index == 0:
            try:
                await bot.edit_message_text(text=part, chat_id=chat, message_id=card["message_id"])
            except TelegramBadRequest as error:
                if "message is not modified" in error.message.lower():
                    continue
                if "message to edit not found" not in error.message.lower():
                    raise
            else:
                continue
        sent = await bot.send_message(chat, part, message_thread_id=thread,
                                      disable_notification=event.get("kind") != "reminder", reply_markup=markup)
        if task_id and index == 0:
            conn.execute("""INSERT INTO assistant_lab.tg_cards VALUES(%s,%s)
                ON CONFLICT(task_id) DO UPDATE SET message_id=excluded.message_id""", (task_id, sent.message_id))


def enqueue_due(conn, owner):
    from ...reminders import PERIODS
    from datetime import timezone
    rows = conn.execute("""SELECT r.id,r.conversation_id,r.body,c.title,r.recurrence,r.due_at,now() AS tick
        FROM assistant_lab.reminders r
        JOIN assistant_lab.conversations c ON c.id=r.conversation_id
        JOIN assistant_lab.tg_owner o ON o.owner_id=r.owner_id AND o.user_id IS NOT NULL
        WHERE r.owner_id=%s AND r.queued_at IS NULL AND r.due_at<=now()
        ORDER BY r.due_at,r.id LIMIT 32 FOR UPDATE OF r SKIP LOCKED""", (owner,)).fetchall()
    for row in rows:
        cid = row["conversation_id"]
        title = row["title"] or "Разговор " + str(cid)[:8]
        conn.execute("""INSERT INTO assistant_lab.tg_topics(conversation_id,owner_id,title)
            VALUES(%s,%s,%s) ON CONFLICT DO NOTHING""", (cid, owner, title[:128]))
        conn.execute("""INSERT INTO assistant_lab.tg_delivery(owner_id,payload)
            VALUES(%s,jsonb_build_object('kind','reminder','conversation',%s::uuid,
            'reminder',%s::uuid,'text',%s::text,'recover',true))""",
                     (owner, cid, row["id"], "Напоминание: " + row["body"]))
        if row["recurrence"] == "once":
            conn.execute("UPDATE assistant_lab.reminders SET queued_at=now() WHERE id=%s", (row["id"],))
        else:
            period = PERIODS[row["recurrence"]]
            due = row["due_at"].astimezone(timezone.utc)
            elapsed = row["tick"].astimezone(timezone.utc) - due
            next_due = due + (elapsed // period + 1) * period
            conn.execute("UPDATE assistant_lab.reminders SET due_at=%s WHERE id=%s", (next_due, row["id"]))


async def deliver_one(store, bot, owner):
    with store.connection() as conn:
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,921)) AS ok",
                            (owner,)).fetchone()["ok"]:
            return False
        enqueue_due(conn, owner)
        row = conn.execute("""SELECT d.*,o.user_id FROM assistant_lab.tg_delivery d
            JOIN assistant_lab.tg_owner o USING(owner_id) WHERE owner_id=%s AND state='pending'
            ORDER BY id LIMIT 1 FOR UPDATE OF d""", (owner,)).fetchone()
        if not row or not conn.execute("SELECT %s<=now() AS ready",(row["available_at"],)).fetchone()["ready"]:
            return False
        try:
            await deliver(conn, bot, owner, row["user_id"], row["payload"])
        except TelegramRetryAfter as error:
            delay = error.retry_after
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            payload = row["payload"]
            missing = "thread not found" in error.message.lower() or "topic_deleted" in error.message.lower()
            if missing and payload.get("recover"):
                conn.execute("UPDATE assistant_lab.tg_topics SET thread_id=NULL WHERE conversation_id=%s AND owner_id=%s",
                             (payload["conversation"], owner))
                delay = 1
            else:
                conn.execute("UPDATE assistant_lab.tg_delivery SET state='failed' WHERE id=%s", (row["id"],))
                logging.warning("Telegram: доставка %s отклонена", row["id"])
                return True
        except TelegramAPIError:
            delay = 10
        else:
            conn.execute("UPDATE assistant_lab.tg_delivery SET state='sent' WHERE id=%s", (row["id"],))
            return True
        conn.execute("UPDATE assistant_lab.tg_delivery SET available_at=now()+make_interval(secs=>%s) WHERE id=%s",
                     (delay, row["id"]))
        return False


async def pump(store, bot, owner):
    while True:
        try:
            worked = await deliver_one(store, bot, owner)
        except Exception:
            logging.warning("Telegram: доставка временно недоступна")
            worked = False
        try:
            reported = await deliver_report(store, bot, owner)
        except Exception:
            logging.warning("Telegram: доставка сводок временно недоступна")
            reported = False
        await asyncio.sleep(0 if worked or reported else 1)
