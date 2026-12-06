"""Reminders scoped to the current conversation."""
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from .storage import StorageError, StorageUnavailable, checked_text


PERIODS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1), "weekly": timedelta(weeks=1)}


def schedule(store, owner, conversation, when, text, repeat="once"):
    if not isinstance(repeat, str) or repeat not in ("once", *PERIODS):
        raise StorageError("Неизвестная периодичность напоминания.")
    body = checked_text(text, "Текст напоминания", 3000).strip()
    value = checked_text(when, "Дата и время", 64).strip()
    try:
        if len(value) < 16 or value[10] not in {" ", "T"}:
            raise ValueError()
        local = datetime.fromisoformat(value)
    except ValueError:
        raise StorageError("Введите дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.") from None
    zone = "Asia/Tomsk"
    if local.tzinfo is None:
        local = local.replace(tzinfo=ZoneInfo(zone))
    else:
        zone = local.strftime("%z")
    due = local.astimezone(timezone.utc)
    if due <= datetime.now(timezone.utc):
        raise StorageError("Время напоминания должно быть в будущем.")
    rid = str(uuid4())
    with store.connection() as conn:
        store._get_conversation(conn, owner, conversation)
        conn.execute("""INSERT INTO assistant_lab.reminders
            (id,owner_id,conversation_id,due_at,time_zone,body,recurrence) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                     (rid, owner, conversation, due, zone, body, repeat))
        linked = (_delivery_installed(conn) and conn.execute(
            "SELECT 1 FROM assistant_lab.tg_owner WHERE owner_id=%s AND user_id IS NOT NULL", (owner,)).fetchone() is not None)
    return {"ok": True, "reminder_id": rid, "due_at": local.isoformat(), "repeat": repeat,
            "delivery_status": "scheduled" if linked else "awaiting_telegram_link",
            "delivery_requires_running_channel": True}


def _delivery_installed(conn):
    return conn.execute("SELECT to_regclass('assistant_lab.tg_delivery') IS NOT NULL AS installed").fetchone()["installed"]


def active_reminders(store, owner, conversation):
    with store.connection() as conn:
        pending = """EXISTS (SELECT FROM assistant_lab.tg_delivery d WHERE d.owner_id=r.owner_id
            AND d.state='pending' AND d.payload->>'reminder'=r.id::text)""" if _delivery_installed(conn) else "false"
        return conn.execute(f"""SELECT r.id,r.body,r.due_at,r.recurrence FROM assistant_lab.reminders r
            WHERE owner_id=%s AND conversation_id=%s AND (queued_at IS NULL OR {pending})
            ORDER BY due_at,id""", (owner, conversation)).fetchall()


def cancel_reminder(store, owner, conversation, reminder_id):
    with store.connection() as conn:
        # The Telegram sender holds the same transaction lock during dispatch.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,921))", (owner,))
        row = conn.execute("""SELECT queued_at FROM assistant_lab.reminders
            WHERE id=%s AND owner_id=%s AND conversation_id=%s FOR UPDATE""",
                           (reminder_id, owner, conversation)).fetchone()
        if row is None:
            return False
        pending = 0
        if _delivery_installed(conn):
            pending = conn.execute("""DELETE FROM assistant_lab.tg_delivery WHERE owner_id=%s
                AND state='pending' AND payload->>'reminder'=%s""", (owner, str(reminder_id))).rowcount
        if row["queued_at"] is not None and not pending:
            return False
        conn.execute("DELETE FROM assistant_lab.reminders WHERE id=%s", (reminder_id,))
        return True


class ReminderTools:
    definitions = [{"type": "function", "function": {
        "name": "create_reminder",
        "description": "По явной просьбе пользователя сохранить напоминание для Telegram-темы этого разговора. "
                       "Доставка требует привязанного Telegram и работающего polling/webhook. "
                       "Успех означает сохранение расписания, а не уже выполненную доставку; "
                       "при awaiting_telegram_link сообщи, что сначала нужно привязать Telegram.",
        "parameters": {"type": "object", "properties": {
            "when": {"type": "string", "description": "Будущая дата и время ISO 8601. Без смещения используется Asia/Tomsk."},
            "text": {"type": "string", "description": "Текст напоминания."},
            "repeat": {"type": "string", "enum": ["once", *PERIODS], "description": "Без повтора по умолчанию."}},
            "required": ["when", "text"], "additionalProperties": False}}},
        {"type": "function", "function": {
            "name": "list_reminders",
            "description": "Показать активные напоминания владельца в текущем чате. Дай нумерованный список "
                           "с текстом, временем по Томску, повтором и точным reminder_id для следующей реплики.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
        {"type": "function", "function": {
            "name": "cancel_reminder",
            "description": "По явной просьбе отменить выбранное напоминание текущего чата. Для повтора "
                           "отменяется вся серия. Используй ID из ранее показанного списка. При неоднозначности "
                           "уточни выбор. Если пользователь просит пропустить лишь одно срабатывание серии, "
                           "объясни ограничение и уточни, хочет ли он отменить всю серию.",
            "parameters": {"type": "object", "properties": {"reminder_id": {"type": "string"}},
                           "required": ["reminder_id"], "additionalProperties": False}}}]

    def __init__(self, store, owner, conversation):
        self.store, self.owner, self.conversation = store, owner, conversation

    def execute(self, name, arguments):
        if not isinstance(arguments, dict):
            return {"ok": False, "error": "invalid_arguments"}
        try:
            if name == "list_reminders" and not arguments:
                rows = active_reminders(self.store, self.owner, self.conversation)
                zone = ZoneInfo("Asia/Tomsk")
                return {"ok": True, "reminders": [
                    {"reminder_id": str(row["id"]), "text": row["body"], "repeat": row["recurrence"],
                     "due_at": row["due_at"].astimezone(zone).isoformat()} for row in rows]}
            if name == "cancel_reminder" and arguments.keys() == {"reminder_id"}:
                try:
                    rid = UUID(str(arguments["reminder_id"]))
                except ValueError:
                    return {"ok": False, "error": "invalid_reminder_id"}
                if cancel_reminder(self.store, self.owner, self.conversation, rid):
                    return {"ok": True, "reminder_id": str(rid)}
                return {"ok": False, "error": "reminder_not_active"}
            if name == "create_reminder" and {"when", "text"} <= arguments.keys() <= {"when", "text", "repeat"}:
                return schedule(self.store, self.owner, self.conversation, **arguments)
            return {"ok": False, "error": "invalid_arguments"}
        except StorageUnavailable:
            raise  # The journal records an uncertain write.
        except StorageError as error:
            return {"ok": False, "error": str(error)}
