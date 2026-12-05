"""Coordinate CLI and TUI pollers via one session lock per bot in the application DB."""
def polling_active(conn, bot_id):
    acquired = conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (-bot_id,)).fetchone()["ok"]
    if acquired:
        conn.execute("SELECT pg_advisory_unlock(%s)", (-bot_id,))
    return not acquired


def panel_state(store, owner, bot_id, username, conversation=None, stop=False):
    with store.connection() as conn:
        binding = conn.execute("""SELECT owner_id,bot_id,user_id,stop_poll FROM assistant_lab.tg_owner
            WHERE owner_id=%s OR bot_id=%s""", (owner, bot_id)).fetchall()
        if any(r["owner_id"] != owner or r["bot_id"] != bot_id for r in binding):
            return {"conflict": True}
        linked = bool(binding and binding[0]["user_id"] is not None)
        running = polling_active(conn, bot_id)
        if stop and running:
            conn.execute("UPDATE assistant_lab.tg_owner SET stop_poll=true WHERE owner_id=%s AND bot_id=%s",
                         (owner, bot_id))
        base = f"https://t.me/{username}"
        topic = None
        if conversation and linked:
            row = conn.execute("""SELECT thread_id FROM assistant_lab.tg_topics
                WHERE owner_id=%s AND conversation_id=%s""", (owner, conversation)).fetchone()
            topic = (f"{base}/{row['thread_id']}" if row and row["thread_id"]
                     else f"{base}?start=open_{conversation}")
        return {"linked": linked, "running": running, "stopping": bool(running and
                (stop or binding and binding[0]["stop_poll"])), "url": base, "topic": topic}
