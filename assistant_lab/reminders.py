"""One-off reminders scoped to the current conversation."""
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from .storage import StorageError, StorageUnavailable, checked_text


def schedule(store, owner, conversation, when, text):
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
            (id,owner_id,conversation_id,due_at,time_zone,body) VALUES (%s,%s,%s,%s,%s,%s)""",
                     (rid, owner, conversation, due, zone, body))
    return {"ok": True, "reminder_id": rid, "due_at": local.isoformat()}


class ReminderTools:
    definitions = [{"type": "function", "function": {
        "name": "create_reminder",
        "description": "По явной просьбе пользователя создать однократное напоминание в Telegram-теме этого разговора.",
        "parameters": {"type": "object", "properties": {
            "when": {"type": "string", "description": "Будущая дата и время ISO 8601. Без смещения используется Asia/Tomsk."},
            "text": {"type": "string", "description": "Текст напоминания."}},
            "required": ["when", "text"], "additionalProperties": False}}}]

    def __init__(self, store, owner, conversation):
        self.store, self.owner, self.conversation = store, owner, conversation

    def execute(self, name, arguments):
        if name != "create_reminder" or not isinstance(arguments, dict) or set(arguments) != {"when", "text"}:
            return {"ok": False, "error": "invalid_arguments"}
        try:
            return schedule(self.store, self.owner, self.conversation, **arguments)
        except StorageUnavailable:
            raise  # The journal records an uncertain write.
        except StorageError as error:
            return {"ok": False, "error": str(error)}
