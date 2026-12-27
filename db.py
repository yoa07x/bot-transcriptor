"""Persistencia en SQLite (aiosqlite) para etiquetas, ejemplos y flujos."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

import aiosqlite

from utils import normalize_tag_name


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DuplicateTagError(Exception):
    """Ya existe una etiqueta del usuario con ese nombre."""


class NotFoundError(Exception):
    """El recurso no existe o no pertenece al usuario."""


@dataclass
class Tag:
    id: int
    user_id: int
    name: str
    created_at: str
    updated_at: str


@dataclass
class Example:
    id: int
    tag_id: int
    user_id: int
    text: str
    created_at: str


@dataclass
class ConfigSession:
    user_id: int
    chat_id: int
    command: str
    command_message_id: int
    step: str
    tag_id: int | None
    state: dict[str, Any] = field(default_factory=dict)
    token: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass
class FlowMessage:
    chat_id: int
    message_id: int


@dataclass
class Pending:
    id: int
    user_id: int
    chat_id: int
    message_id: int
    kind: str
    text_content: str | None
    file_id: str | None
    file_name: str | None
    mime_type: str | None
    file_size: int | None
    status: str
    created_at: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, name_norm)
);

CREATE TABLE IF NOT EXISTS examples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_examples_tag_id ON examples(tag_id);
CREATE INDEX IF NOT EXISTS idx_examples_user_tag ON examples(user_id, tag_id);

CREATE TABLE IF NOT EXISTS config_sessions (
    user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    command TEXT NOT NULL,
    command_message_id INTEGER NOT NULL,
    step TEXT NOT NULL,
    tag_id INTEGER,
    state_json TEXT NOT NULL DEFAULT '{}',
    token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flow_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    UNIQUE(user_id, chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_flow_messages_user ON flow_messages(user_id);

CREATE TABLE IF NOT EXISTS pending_transcriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text_content TEXT,
    file_id TEXT,
    file_name TEXT,
    mime_type TEXT,
    file_size INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_user_status ON pending_transcriptions(user_id, status);
"""


def _row_to_tag(row: aiosqlite.Row) -> Tag:
    return Tag(
        id=row["id"],
        user_id=row["user_id"],
        name=row["name"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_example(row: aiosqlite.Row) -> Example:
    return Example(
        id=row["id"],
        tag_id=row["tag_id"],
        user_id=row["user_id"],
        text=row["text"],
        created_at=row["created_at"],
    )


def _row_to_config(row: aiosqlite.Row) -> ConfigSession:
    try:
        state = json.loads(row["state_json"] or "{}")
        if not isinstance(state, dict):
            state = {}
    except (TypeError, ValueError):
        state = {}
    return ConfigSession(
        user_id=row["user_id"],
        chat_id=row["chat_id"],
        command=row["command"],
        command_message_id=row["command_message_id"],
        step=row["step"],
        tag_id=row["tag_id"],
        state=state,
        token=row["token"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_pending(row: aiosqlite.Row) -> Pending:
    return Pending(
        id=row["id"],
        user_id=row["user_id"],
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        kind=row["kind"],
        text_content=row["text_content"],
        file_id=row["file_id"],
        file_name=row["file_name"],
        mime_type=row["mime_type"],
        file_size=row["file_size"],
        status=row["status"],
        created_at=row["created_at"],
    )


class Database:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ setup
    @classmethod
    async def connect(cls, path: str = "data/bot.db") -> "Database":
        if path != ":memory:" and not path.startswith("file:"):
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        try:
            await conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.executescript(SCHEMA)
        await conn.commit()
        return cls(conn)

    async def close(self) -> None:
        await self.conn.close()

    async def _rollback(self) -> None:
        try:
            await self.conn.rollback()
        except Exception:
            pass

    async def ensure_user(self, user_id: int) -> None:
        async with self._lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
                (user_id, now_iso()),
            )
            await self.conn.commit()

    # ------------------------------------------------------------------- tags
    async def get_tag(self, user_id: int, tag_id: int) -> Tag | None:
        cursor = await self.conn.execute(
            "SELECT * FROM tags WHERE id = ? AND user_id = ?", (tag_id, user_id)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return _row_to_tag(row) if row else None

    async def find_tag_by_name(self, user_id: int, name: str) -> Tag | None:
        cursor = await self.conn.execute(
            "SELECT * FROM tags WHERE user_id = ? AND name_norm = ?",
            (user_id, normalize_tag_name(name)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return _row_to_tag(row) if row else None

    async def list_tags(self, user_id: int, *, only_with_examples: bool = False) -> list[Tag]:
        if only_with_examples:
            sql = (
                "SELECT t.* FROM tags t WHERE t.user_id = ? "
                "AND EXISTS (SELECT 1 FROM examples e WHERE e.tag_id = t.id) "
                "ORDER BY t.name COLLATE NOCASE, t.id"
            )
        else:
            sql = "SELECT * FROM tags WHERE user_id = ? ORDER BY name COLLATE NOCASE, id"
        cursor = await self.conn.execute(sql, (user_id,))
        rows = await cursor.fetchall()
        await cursor.close()
        return [_row_to_tag(row) for row in rows]

    async def create_tag(self, user_id: int, name: str) -> Tag:
        now = now_iso()
        async with self._lock:
            try:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
                    (user_id, now),
                )
                cursor = await self.conn.execute(
                    "INSERT INTO tags(user_id, name, name_norm, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, name, normalize_tag_name(name), now, now),
                )
                tag_id = cursor.lastrowid
                await cursor.close()
                await self.conn.commit()
            except sqlite3.IntegrityError as exc:
                await self._rollback()
                raise DuplicateTagError(name) from exc
        return Tag(id=int(tag_id), user_id=user_id, name=name, created_at=now, updated_at=now)

    async def rename_tag(self, user_id: int, tag_id: int, new_name: str) -> Tag:
        now = now_iso()
        async with self._lock:
            try:
                cursor = await self.conn.execute(
                    "UPDATE tags SET name = ?, name_norm = ?, updated_at = ? "
                    "WHERE id = ? AND user_id = ?",
                    (new_name, normalize_tag_name(new_name), now, tag_id, user_id),
                )
                if cursor.rowcount != 1:
                    await cursor.close()
                    await self._rollback()
                    raise NotFoundError(tag_id)
                await cursor.close()
                await self.conn.commit()
            except sqlite3.IntegrityError as exc:
                await self._rollback()
                raise DuplicateTagError(new_name) from exc
        tag = await self.get_tag(user_id, tag_id)
        if tag is None:
            raise NotFoundError(tag_id)
        return tag

    async def delete_tag(self, user_id: int, tag_id: int) -> bool:
        async with self._lock:
            cursor = await self.conn.execute(
                "DELETE FROM tags WHERE id = ? AND user_id = ?", (tag_id, user_id)
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
            await self.conn.commit()
        return deleted

    # --------------------------------------------------------------- examples
    async def list_examples(self, user_id: int, tag_id: int) -> list[Example]:
        cursor = await self.conn.execute(
            "SELECT e.* FROM examples e JOIN tags t ON t.id = e.tag_id "
            "WHERE t.id = ? AND t.user_id = ? ORDER BY e.id ASC",
            (tag_id, user_id),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [_row_to_example(row) for row in rows]

    async def get_examples_by_ids(
        self, user_id: int, tag_id: int, example_ids: Iterable[int]
    ) -> list[Example]:
        ids = [int(i) for i in dict.fromkeys(example_ids)]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        cursor = await self.conn.execute(
            f"SELECT e.* FROM examples e JOIN tags t ON t.id = e.tag_id "
            f"WHERE t.id = ? AND t.user_id = ? AND e.id IN ({placeholders}) ORDER BY e.id ASC",
            (tag_id, user_id, *ids),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [_row_to_example(row) for row in rows]

    async def add_examples(self, user_id: int, tag_id: int, texts: list[str]) -> int:
        clean = [t for t in (texts or []) if isinstance(t, str) and t.strip()]
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT 1 FROM tags WHERE id = ? AND user_id = ?", (tag_id, user_id)
            )
            exists = await cursor.fetchone()
            await cursor.close()
            if not exists:
                raise NotFoundError(tag_id)
            if not clean:
                return 0
            now = now_iso()
            await self.conn.executemany(
                "INSERT INTO examples(tag_id, user_id, text, created_at) VALUES (?, ?, ?, ?)",
                [(tag_id, user_id, text, now) for text in clean],
            )
            await self.conn.execute(
                "UPDATE tags SET updated_at = ? WHERE id = ? AND user_id = ?",
                (now, tag_id, user_id),
            )
            await self.conn.commit()
        return len(clean)

    async def create_tag_with_examples(
        self, user_id: int, name: str, texts: list[str]
    ) -> Tag:
        clean = [t for t in (texts or []) if isinstance(t, str) and t.strip()]
        now = now_iso()
        async with self._lock:
            try:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
                    (user_id, now),
                )
                cursor = await self.conn.execute(
                    "INSERT INTO tags(user_id, name, name_norm, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, name, normalize_tag_name(name), now, now),
                )
                tag_id = int(cursor.lastrowid)
                await cursor.close()
                if clean:
                    await self.conn.executemany(
                        "INSERT INTO examples(tag_id, user_id, text, created_at) VALUES (?, ?, ?, ?)",
                        [(tag_id, user_id, text, now) for text in clean],
                    )
                await self.conn.commit()
            except sqlite3.IntegrityError as exc:
                await self._rollback()
                raise DuplicateTagError(name) from exc
            except Exception:
                await self._rollback()
                raise
        return Tag(id=tag_id, user_id=user_id, name=name, created_at=now, updated_at=now)

    async def delete_examples(self, user_id: int, tag_id: int, example_ids: Iterable[int]) -> int:
        ids = [int(i) for i in dict.fromkeys(example_ids)]
        if not ids:
            return 0
        deleted = 0
        async with self._lock:
            cursor = await self.conn.execute(
                "SELECT 1 FROM tags WHERE id = ? AND user_id = ?", (tag_id, user_id)
            )
            exists = await cursor.fetchone()
            await cursor.close()
            if not exists:
                raise NotFoundError(tag_id)
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = await self.conn.execute(
                    f"DELETE FROM examples WHERE tag_id = ? AND user_id = ? AND id IN ({placeholders})",
                    (tag_id, user_id, *chunk),
                )
                deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                await cur.close()
            await self.conn.execute(
                "UPDATE tags SET updated_at = ? WHERE id = ? AND user_id = ?",
                (now_iso(), tag_id, user_id),
            )
            await self.conn.commit()
        return deleted

    # ---------------------------------------------------------------- config
    async def start_config(
        self,
        user_id: int,
        chat_id: int,
        command: str,
        command_message_id: int,
        step: str,
        token: str,
    ) -> ConfigSession:
        now = now_iso()
        async with self._lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
                (user_id, now),
            )
            await self.conn.execute("DELETE FROM flow_messages WHERE user_id = ?", (user_id,))
            await self.conn.execute("DELETE FROM config_sessions WHERE user_id = ?", (user_id,))
            await self.conn.execute(
                "INSERT INTO config_sessions(user_id, chat_id, command, command_message_id, "
                "step, tag_id, state_json, token, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, '{}', ?, ?, ?)",
                (user_id, chat_id, command, command_message_id, step, token, now, now),
            )
            await self.conn.execute(
                "INSERT OR IGNORE INTO flow_messages(user_id, chat_id, message_id) VALUES (?, ?, ?)",
                (user_id, chat_id, command_message_id),
            )
            await self.conn.commit()
        return ConfigSession(
            user_id=user_id,
            chat_id=chat_id,
            command=command,
            command_message_id=command_message_id,
            step=step,
            tag_id=None,
            state={},
            token=token,
            created_at=now,
            updated_at=now,
        )

    async def get_config(self, user_id: int) -> ConfigSession | None:
        cursor = await self.conn.execute(
            "SELECT * FROM config_sessions WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return _row_to_config(row) if row else None

    async def save_config(self, session: ConfigSession) -> bool:
        now = now_iso()
        session.updated_at = now
        payload = json.dumps(session.state or {}, ensure_ascii=False)
        async with self._lock:
            cursor = await self.conn.execute(
                "UPDATE config_sessions SET step = ?, tag_id = ?, state_json = ?, updated_at = ? "
                "WHERE user_id = ? AND token = ?",
                (session.step, session.tag_id, payload, now, session.user_id, session.token),
            )
            updated = cursor.rowcount == 1
            await cursor.close()
            await self.conn.commit()
        return updated

    async def record_flow_message(self, user_id: int, chat_id: int, message_id: int) -> None:
        async with self._lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO flow_messages(user_id, chat_id, message_id) VALUES (?, ?, ?)",
                (user_id, chat_id, message_id),
            )
            await self.conn.commit()

    async def get_flow_messages(self, user_id: int) -> list[FlowMessage]:
        cursor = await self.conn.execute(
            "SELECT chat_id, message_id FROM flow_messages WHERE user_id = ? ORDER BY id ASC",
            (user_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [FlowMessage(chat_id=row["chat_id"], message_id=row["message_id"]) for row in rows]

    async def clear_config(self, user_id: int) -> None:
        async with self._lock:
            await self.conn.execute("DELETE FROM config_sessions WHERE user_id = ?", (user_id,))
            await self.conn.execute("DELETE FROM flow_messages WHERE user_id = ?", (user_id,))
            await self.conn.commit()

    # --------------------------------------------------------------- pending
    async def create_pending(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        kind: str,
        *,
        text_content: str | None = None,
        file_id: str | None = None,
        file_name: str | None = None,
        mime_type: str | None = None,
        file_size: int | None = None,
    ) -> Pending:
        now = now_iso()
        async with self._lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
                (user_id, now),
            )
            await self.conn.execute(
                "UPDATE pending_transcriptions SET status = 'superseded', updated_at = ? "
                "WHERE user_id = ? AND status = 'pending'",
                (now, user_id),
            )
            cursor = await self.conn.execute(
                "INSERT INTO pending_transcriptions(user_id, chat_id, message_id, kind, text_content, "
                "file_id, file_name, mime_type, file_size, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    user_id,
                    chat_id,
                    message_id,
                    kind,
                    text_content,
                    file_id,
                    file_name,
                    mime_type,
                    file_size,
                    now,
                    now,
                ),
            )
            pending_id = int(cursor.lastrowid)
            await cursor.close()
            await self.conn.commit()
        return Pending(
            id=pending_id,
            user_id=user_id,
            chat_id=chat_id,
            message_id=message_id,
            kind=kind,
            text_content=text_content,
            file_id=file_id,
            file_name=file_name,
            mime_type=mime_type,
            file_size=file_size,
            status="pending",
            created_at=now,
        )

    async def get_pending(self, pending_id: int) -> Pending | None:
        cursor = await self.conn.execute(
            "SELECT * FROM pending_transcriptions WHERE id = ?", (pending_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return _row_to_pending(row) if row else None

    async def claim_pending(self, pending_id: int, user_id: int) -> Pending | None:
        async with self._lock:
            cursor = await self.conn.execute(
                "UPDATE pending_transcriptions SET status = 'processing', updated_at = ? "
                "WHERE id = ? AND user_id = ? AND status = 'pending'",
                (now_iso(), pending_id, user_id),
            )
            claimed = cursor.rowcount == 1
            await cursor.close()
            await self.conn.commit()
        if not claimed:
            return None
        return await self.get_pending(pending_id)

    async def set_pending_status(self, pending_id: int, status: str) -> None:
        async with self._lock:
            await self.conn.execute(
                "UPDATE pending_transcriptions SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_iso(), pending_id),
            )
            await self.conn.commit()

    async def cancel_pending(self, pending_id: int, user_id: int) -> bool:
        async with self._lock:
            cursor = await self.conn.execute(
                "UPDATE pending_transcriptions SET status = 'canceled', updated_at = ? "
                "WHERE id = ? AND user_id = ? AND status = 'pending'",
                (now_iso(), pending_id, user_id),
            )
            canceled = cursor.rowcount == 1
            await cursor.close()
            await self.conn.commit()
        return canceled

    async def expire_stale_pending(self, older_than_iso: str) -> int:
        async with self._lock:
            cursor = await self.conn.execute(
                "UPDATE pending_transcriptions SET status = 'expired', updated_at = ? "
                "WHERE status IN ('pending', 'processing') AND created_at < ?",
                (now_iso(), older_than_iso),
            )
            count = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            await cursor.close()
            await self.conn.commit()
        return count

    # ------------------------------------------------------ helpers de prueba
    async def count_examples(self, user_id: int, tag_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS n FROM examples e JOIN tags t ON t.id = e.tag_id "
            "WHERE t.id = ? AND t.user_id = ?",
            (tag_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row["n"]) if row else 0

    async def list_all_example_texts(self, user_id: int) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT text FROM examples WHERE user_id = ? ORDER BY id", (user_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [row["text"] for row in rows]
