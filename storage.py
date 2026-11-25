from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

PENDING_SECONDS = 30 * 60


class ConversationDeletedError(Exception):
    pass


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = path
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY, messages TEXT NOT NULL DEFAULT '[]',
                    busy_until REAL NOT NULL DEFAULT 0, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS reports (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, document TEXT NOT NULL,
                    pdf BLOB NOT NULL, workbook BLOB, reviewed INTEGER NOT NULL DEFAULT 0,
                    mail_status TEXT NOT NULL DEFAULT 'ready', created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS pending_queries (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS limits (
                    key TEXT NOT NULL, bucket INTEGER NOT NULL, count INTEGER NOT NULL,
                    PRIMARY KEY(key, bucket));
                """
            )
            db.execute("INSERT OR IGNORE INTO settings VALUES ('secret', ?)", (secrets.token_hex(32),))
            if "source" not in {row[1] for row in db.execute("PRAGMA table_info(chats)")}:
                db.execute("ALTER TABLE chats ADD COLUMN source TEXT NOT NULL DEFAULT 'mysql'")
            if "workbook" not in {row[1] for row in db.execute("PRAGMA table_info(reports)")}:
                db.execute("ALTER TABLE reports ADD COLUMN workbook BLOB")
        os.chmod(path, 0o600)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def secret(self) -> str:
        with self.connect() as db:
            return db.execute("SELECT value FROM settings WHERE key='secret'").fetchone()["value"]

    def setting(self, key: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    def chat_exists(self, chat_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone() is not None

    def messages(self, chat_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO chats(id, updated) VALUES (?, ?)", (chat_id, time.time()))
            return json.loads(db.execute("SELECT messages FROM chats WHERE id=?", (chat_id,)).fetchone()["messages"])

    def claim_chat(self, chat_id: str) -> bool:
        self.messages(chat_id)
        now = time.time()
        with self.connect() as db:
            return db.execute(
                "UPDATE chats SET busy_until=? WHERE id=? AND busy_until<?",
                (now + 180, chat_id, now),
            ).rowcount == 1

    def create_chat(self, chat_id: str, source: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO chats(id, updated, source) VALUES (?, ?, ?)", (chat_id, time.time(), source))

    def chat_source(self, chat_id: str) -> str:
        self.messages(chat_id)
        with self.connect() as db:
            return db.execute("SELECT source FROM chats WHERE id=?", (chat_id,)).fetchone()["source"]

    def recent_chats(self, chat_ids: list[str]) -> list[dict[str, Any]]:
        if not chat_ids:
            return []
        placeholders = ",".join("?" for _ in chat_ids)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, messages FROM chats WHERE id IN ({placeholders}) ORDER BY updated DESC",
                chat_ids,
            ).fetchall()
        result = []
        for row in rows:
            messages = json.loads(row["messages"])
            first = next((message for message in messages if message["role"] == "user"), None)
            if first:
                result.append({"id": row["id"], "title": first["content"][:100]})
        return result

    def report_activity(self, chat_ids: list[str]) -> tuple[int, float | None]:
        """Report count and latest report time for these conversations."""
        if not chat_ids:
            return 0, None
        placeholders = ",".join("?" for _ in chat_ids)
        with self.connect() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS total, MAX(created) AS latest FROM reports WHERE chat_id IN ({placeholders})",
                chat_ids,
            ).fetchone()
        return row["total"], row["latest"]

    def save_pending(self, chat_id: str, payload: dict[str, Any]) -> str:
        identity = secrets.token_hex(16)
        with self.connect() as db:
            db.execute("DELETE FROM pending_queries WHERE created<?", (time.time() - PENDING_SECONDS,))
            db.execute("INSERT INTO pending_queries VALUES (?, ?, ?, ?)", (identity, chat_id, json.dumps(payload), time.time()))
        return identity

    def pending(self, identity: str, chat_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM pending_queries WHERE id=? AND chat_id=? AND created>=?",
                (identity, chat_id, time.time() - PENDING_SECONDS),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def delete_pending(self, identity: str, chat_id: str) -> bool:
        with self.connect() as db:
            return db.execute("DELETE FROM pending_queries WHERE id=? AND chat_id=?", (identity, chat_id)).rowcount > 0

    def release_chat(self, chat_id: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE chats SET busy_until=0 WHERE id=?", (chat_id,))

    def delete_history(self, chat_ids: list[str]) -> bool:
        if not chat_ids:
            return True
        placeholders = ",".join("?" for _ in chat_ids)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                f"SELECT 1 FROM chats WHERE id IN ({placeholders}) AND busy_until>? LIMIT 1",
                [*chat_ids, time.time()],
            ).fetchone()
            sending = db.execute(
                f"SELECT 1 FROM reports WHERE chat_id IN ({placeholders}) AND mail_status='sending' LIMIT 1",
                chat_ids,
            ).fetchone()
            if active or sending:
                return False
            db.execute(f"DELETE FROM reports WHERE chat_id IN ({placeholders})", chat_ids)
            db.execute(f"DELETE FROM pending_queries WHERE chat_id IN ({placeholders})", chat_ids)
            db.execute(f"DELETE FROM chats WHERE id IN ({placeholders})", chat_ids)
        return True

    def save_turn(
        self,
        chat_id: str,
        question: str,
        answer: str,
        report_id: str | None,
        context_question: str | None = None,
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT messages FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                raise ConversationDeletedError()
            messages = json.loads(row["messages"])
            user_message = {"role": "user", "content": question}
            if context_question is not None and context_question != question:
                user_message["context"] = context_question
            messages.extend([user_message, {"role": "assistant", "content": answer, "report_id": report_id}])
            db.execute("UPDATE chats SET messages=?, updated=? WHERE id=?", (json.dumps(messages[-40:]), time.time(), chat_id))

    def save_report(
        self,
        report_id: str,
        chat_id: str,
        document: dict[str, Any],
        pdf: bytes,
        workbook: bytes | None = None,
    ) -> None:
        with self.connect() as db:
            saved = db.execute(
                "INSERT INTO reports(id, chat_id, document, pdf, workbook, created) "
                "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM chats WHERE id=?)",
                (report_id, chat_id, json.dumps(document), pdf, workbook, time.time(), chat_id),
            )
            if saved.rowcount != 1:
                raise ConversationDeletedError()

    def report(self, report_id: str, chat_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM reports WHERE id=? AND chat_id=?", (report_id, chat_id)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["document"] = json.loads(result["document"])
            return result

    def review(self, report_id: str, chat_id: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE reports SET reviewed=1 WHERE id=? AND chat_id=?", (report_id, chat_id))

    def claim_email(self, report_id: str, chat_id: str) -> bool:
        with self.connect() as db:
            return db.execute(
                "UPDATE reports SET mail_status='sending' WHERE id=? AND chat_id=? "
                "AND reviewed=1 AND mail_status IN ('ready','failed')",
                (report_id, chat_id),
            ).rowcount == 1

    def email_status(self, report_id: str, chat_id: str, status: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE reports SET mail_status=? WHERE id=? AND chat_id=?", (status, report_id, chat_id))

    def allow(self, key: str, maximum: int, seconds: int) -> bool:
        key = f"{seconds}:{key}"
        bucket = int(time.time()) // seconds
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO limits VALUES (?, ?, 0)", (key, bucket))
            return db.execute(
                "UPDATE limits SET count=count+1 WHERE key=? AND bucket=? AND count<?",
                (key, bucket, maximum),
            ).rowcount == 1

    def cleanup(self) -> None:
        with self.connect() as db:
            cutoff = time.time() - 7 * 86400
            db.execute("DELETE FROM reports WHERE created<?", (cutoff,))
            db.execute("DELETE FROM pending_queries WHERE created<?", (time.time() - PENDING_SECONDS,))
            db.execute("DELETE FROM chats WHERE updated<? AND busy_until<?", (cutoff, time.time()))
            db.execute(
                "DELETE FROM limits WHERE (bucket+1) * CAST(substr(key, 1, instr(key, ':')-1) AS INTEGER) < ?",
                (time.time() - 3600,),
            )
