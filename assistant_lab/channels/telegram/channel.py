"""Transactional processing of private Telegram messages. No network or model calls."""
from __future__ import annotations

from hashlib import sha256
import json
import secrets
from uuid import UUID, uuid4

COMMANDS = {
    "new": "Создать тему разговора", "chats": "Список разговоров или привязка по ID",
    "where": "Текущий разговор", "history": "Предыдущие реплики",
    "tools": "Доступные действия", "status": "Поручения этой темы",
    "ask": "Передать поручение агенту",
}
MEMORY_COMMANDS = {"remember": ("Сохранить заметку", "memory_add"),
                   "recall": ("Найти заметки по смыслу", "memory_find")}


def command_menu(memory):
    menu = dict(COMMANDS)
    if memory:
        menu.update({name: action[0] for name, action in MEMORY_COMMANDS.items()})
    return menu


def issue_link(store, owner, bot_id):
    code = secrets.token_urlsafe(24)
    with store.connection() as conn:
        row = conn.execute("""
            INSERT INTO assistant_lab.tg_owner(owner_id,bot_id,code_hash,expires)
            VALUES (%s,%s,%s,now()+interval '10 minutes')
            ON CONFLICT(owner_id) DO UPDATE SET code_hash=excluded.code_hash,expires=excluded.expires
            WHERE tg_owner.bot_id=excluded.bot_id AND tg_owner.user_id IS NULL RETURNING owner_id
        """, (owner, bot_id, sha256(code.encode()).hexdigest())).fetchone()
    return code if row else None


def queue(conn, owner, **payload):
    conn.execute("INSERT INTO assistant_lab.tg_delivery(owner_id,payload) VALUES(%s,%s::jsonb)",
                 (owner, json.dumps(payload, ensure_ascii=False)))


def transcript(conn, owner, conversation, before=None):
    rows = conn.execute("""
        SELECT role,content,sequence FROM assistant_lab.messages
        WHERE owner_id=%s AND conversation_id=%s AND sequence<%s AND role IN ('user','assistant')
          AND content IS NOT NULL ORDER BY sequence DESC LIMIT 5
    """, (owner, conversation, before or 2**63-1)).fetchall()
    page = rows[:4]
    labels = {"assistant": "Ассистент", "user": "Вы"}
    text = "\n\n".join(f"{labels[r['role']]}: {r['content']}" for r in reversed(page))
    if len(rows) > 4:
        text += f"\n\nРанее: /history {page[-1]['sequence']}"
    return text or "История пока пуста."


def receive(store, owner, bot_id, update, memory=False):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user = (message.get("from") or {}).get("id")
    if chat.get("type") != "private" or type(user) is not int or user != chat.get("id"):
        return
    value = (message.get("text") or "").strip()
    renamed = (message.get("forum_topic_edited") or {}).get("name")
    if not value and not renamed:
        return
    first, _, arg = value.partition(" ")
    cmd = first.split("@")[0] if first.startswith("/") else ""
    thread = message.get("message_thread_id")
    with store.connection() as conn:
        binding = conn.execute("SELECT * FROM assistant_lab.tg_owner WHERE owner_id=%s AND bot_id=%s FOR UPDATE",
                               (owner, bot_id)).fetchone()
        if not binding:
            return
        if binding["user_id"] is None and cmd == "/start":
            valid = conn.execute("""UPDATE assistant_lab.tg_owner SET user_id=%s,linked_at=clock_timestamp(),
                code_hash=NULL,expires=NULL WHERE owner_id=%s AND expires>now() AND code_hash=%s RETURNING user_id""",
                                 (user, owner, sha256(arg.encode()).hexdigest())).fetchone()
            if not valid:
                return
        elif binding["user_id"] != user:
            return
        fresh = conn.execute("""INSERT INTO assistant_lab.tg_updates VALUES(%s,%s)
            ON CONFLICT DO NOTHING RETURNING update_id""", (bot_id, update["update_id"])).fetchone()
        if not fresh:
            return
        topic = conn.execute("SELECT conversation_id FROM assistant_lab.tg_topics WHERE owner_id=%s AND thread_id=%s",
                             (owner, thread)).fetchone()
        cid = str(topic["conversation_id"]) if topic else None
        if renamed:
            if cid and isinstance(renamed, str) and renamed.strip():
                conn.execute("UPDATE assistant_lab.tg_topics SET title=%s WHERE conversation_id=%s", (renamed,cid))
                conn.execute("UPDATE assistant_lab.conversations SET title=%s WHERE id=%s AND owner_id=%s",
                             (renamed,cid,owner))
            return
        if cmd == "/start" and arg.startswith("open_"):
            cmd, arg = "/chats", arg[5:]
        if cmd == "/new":
            cid = str(uuid4())
            conn.execute("INSERT INTO assistant_lab.conversations(id,owner_id,title) VALUES(%s,%s,%s)",
                         (cid, owner, arg[:100] or None))
            conn.execute("INSERT INTO assistant_lab.tg_topics(conversation_id,owner_id,title) VALUES(%s,%s,%s)",
                         (cid, owner, (arg or "Новый разговор")[:100]))
            queue(conn, owner, conversation=cid, text=f"Новый разговор {cid}")
            return
        if cmd == "/chats" and arg:
            try:
                selected = str(UUID(arg.strip()))
            except ValueError:
                selected = None
            row = conn.execute("SELECT id FROM assistant_lab.conversations WHERE id=%s AND owner_id=%s FOR UPDATE",
                               (selected, owner)).fetchone()
            if row:
                conn.execute("""INSERT INTO assistant_lab.tg_topics(conversation_id,owner_id,title)
                    VALUES(%s,%s,%s) ON CONFLICT DO NOTHING""", (selected, owner, "Разговор "+selected[:8]))
                queue(conn, owner, conversation=selected, text=transcript(conn, owner, selected), recover=True)
                queue(conn, owner, thread=thread, text="Перейти в разговор:", menu=[selected])
                return
            reply = "Разговор не найден."
        elif cmd == "/chats":
            rows = conn.execute("SELECT id FROM assistant_lab.conversations WHERE owner_id=%s ORDER BY created_at DESC LIMIT 30",
                                (owner,)).fetchall()
            if rows:
                queue(conn, owner, thread=thread, text="Выберите разговор:", menu=[str(r["id"]) for r in rows])
                return
            reply = "Создайте разговор командой /new."
        elif cmd in {"/start", "/tools"}:
            reply = "\n".join(f"/{name} — {description}" for name, description in command_menu(memory).items())
        elif not cid:
            reply = "Выберите разговор через /chats или создайте тему через /new."
        elif cmd == "/where":
            from ...sandbox import SnapshotManager, snapshot_label, snapshot_root
            binding = store._get_conversation(conn, owner, cid)
            reply = cid + "\n" + snapshot_label(SnapshotManager(snapshot_root()), binding["snapshot_id"])
        elif cmd == "/history":
            reply = (transcript(conn, owner, cid, int(arg) if arg else None)
                     if not arg or (arg.isascii() and arg.isdigit() and len(arg)<=18) else "Используйте /history или /history N.")
        elif cmd == "/status":
            rows = conn.execute("""SELECT metadata->>'turn_number' AS n,status FROM assistant_lab.tasks
                WHERE conversation_id=%s AND owner_id=%s ORDER BY created_at DESC LIMIT 10""", (cid, owner)).fetchall()
            reply = "\n".join(f"№{r['n'] or '–'} · {r['status']}" for r in rows) or "Поручений пока нет."
        elif not cmd or (arg.strip() and (cmd == "/ask" or memory and cmd[1:] in MEMORY_COMMANDS)):
            kind = MEMORY_COMMANDS[cmd[1:]][1] if cmd[1:] in MEMORY_COMMANDS else "chat"
            store.enqueue(conn, owner, cid, arg if cmd else value, json.dumps({"kind": kind, "source": "telegram"}))
            return
        else:
            reply = "Список команд: /tools. Для /ask укажите поручение."
        queue(conn, owner, thread=thread, text=reply)
