"""Immutable, conversation-scoped file versions selected by the owner."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .sandbox import SandboxError, _inventory, _read_regular, safe_relative
from .file_policy import _CREDENTIAL_DIRECTORIES
from .storage import StorageError, checked_id


def attach(store, owner, cid, path):
    path = Path(path).absolute()
    safe_relative(path.name)
    if '"' in path.name or any(part.startswith(".") or part.casefold() in _CREDENTIAL_DIRECTORIES
                               for part in path.parts[:-1]):
        raise StorageError("Скрытый каталог или неподдерживаемое имя файла.")
    data = _read_regular(path, 2 * 1024 * 1024)
    with store.connection() as conn:
        store._get_conversation(conn, owner, cid)
        row = conn.execute("""INSERT INTO assistant_lab.attachments(id,owner_id,conversation_id,name,digest,body)
            VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(conversation_id,name,digest)
            DO UPDATE SET name=excluded.name RETURNING id::text,name""",
            (str(uuid4()), owner, cid, path.name, sha256(data).hexdigest(), data)).fetchone()
    return row


def catalog(store, owner, cid):
    with store.connection() as conn:
        return conn.execute("""SELECT id::text,name,digest FROM assistant_lab.attachments
            WHERE owner_id=%s AND conversation_id=%s ORDER BY name,id""", (owner,cid)).fetchall()


def project_paths(manager, sid):
    try:
        snapshot = manager.load(sid)
        files, _ = _inventory(snapshot.work, snapshot.limits, snapshot.includes, snapshot.excludes)
    except (OSError, SandboxError):
        return []
    return [f"/work/{name}" for name in files if '"' not in name]


def selected_rows(conn, owner, cid, ids, *, content=False):
    if not isinstance(ids, list) or not 1 <= len(ids) <= 16:
        raise StorageError("Выберите от 1 до 16 вложений.")
    ids = [checked_id(i) for i in ids]
    fields = "id::text,name,body" if content else "id::text,name"
    rows = conn.execute(f"""SELECT {fields} FROM assistant_lab.attachments WHERE owner_id=%s
        AND conversation_id=%s AND id=ANY(%s::uuid[])""", (owner,cid,ids)).fetchall()
    if len(rows) != len(ids):
        raise StorageError("Выбранная версия файла недоступна в этом разговоре.")
    return rows


@contextmanager
def task_inputs(store, task):
    with store.connection() as conn:
        rows = selected_rows(conn, task.owner_id, task.conversation_id, task.metadata["attachment_ids"], content=True)
    with TemporaryDirectory(prefix="mayak-inputs-") as folder:
        root = Path(folder) / "inputs"
        root.mkdir(mode=0o755)
        os.chmod(root, 0o755)
        for row in rows:
            target = root / row["id"] / safe_relative(row["name"])
            target.parent.mkdir()
            os.chmod(target.parent, 0o755)
            target.write_bytes(row["body"])
            os.chmod(target, 0o644)
        yield root
