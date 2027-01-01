from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RecordDB:
    """使用 SQLite 记录每场直播与回放状态，避免 txt 重复下载与数据丢失。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS web_targets (
                key TEXT PRIMARY KEY, raw TEXT, paused INTEGER NOT NULL
            )""")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcasts (
                    broadcast_key TEXT PRIMARY KEY,
                    uid TEXT,
                    nickname TEXT,
                    live_id TEXT,
                    status_id TEXT,
                    object_id TEXT,
                    title TEXT,
                    start_time INTEGER,
                    end_time INTEGER,
                    live_files TEXT DEFAULT '[]',
                    replay_url TEXT,
                    replay_file TEXT,
                    replay_status TEXT DEFAULT 'pending',
                    uploaded_files TEXT DEFAULT '[]',
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_broadcasts_live_id ON broadcasts(live_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_broadcasts_status_id ON broadcasts(status_id)"
            )

    @staticmethod
    def make_key(
        live_id: str | None,
        status_id: str | None,
        object_id: str | None,
        uid: str | None = None,
        start_time: int | None = None,
    ) -> str:
        if live_id:
            return f"live:{live_id}"
        if object_id:
            return f"obj:{object_id}"
        if status_id:
            return f"status:{status_id}"
        return f"fallback:{uid or 'unknown'}:{start_time or 0}"

    def upsert_broadcast(
        self,
        broadcast_key: str,
        *,
        uid: str | None = None,
        nickname: str | None = None,
        live_id: str | None = None,
        status_id: str | None = None,
        object_id: str | None = None,
        title: str | None = None,
        start_time: int | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT broadcast_key FROM broadcasts WHERE broadcast_key = ?",
                (broadcast_key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO broadcasts (
                        broadcast_key, uid, nickname, live_id, status_id, object_id,
                        title, start_time, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        broadcast_key,
                        uid,
                        nickname,
                        live_id,
                        status_id,
                        object_id,
                        title,
                        start_time,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE broadcasts SET
                        uid = COALESCE(?, uid),
                        nickname = COALESCE(?, nickname),
                        live_id = COALESCE(?, live_id),
                        status_id = COALESCE(?, status_id),
                        object_id = COALESCE(?, object_id),
                        title = COALESCE(?, title),
                        start_time = COALESCE(?, start_time),
                        updated_at = ?
                    WHERE broadcast_key = ?
                    """,
                    (
                        uid,
                        nickname,
                        live_id,
                        status_id,
                        object_id,
                        title,
                        start_time,
                        now,
                        broadcast_key,
                    ),
                )

    def append_live_file(self, broadcast_key: str, file_path: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT live_files FROM broadcasts WHERE broadcast_key = ?",
                (broadcast_key,),
            ).fetchone()
            files: list[str] = json.loads(row["live_files"]) if row and row["live_files"] else []
            if file_path not in files:
                files.append(file_path)
            conn.execute(
                "UPDATE broadcasts SET live_files = ?, updated_at = ? WHERE broadcast_key = ?",
                (json.dumps(files, ensure_ascii=False), now, broadcast_key),
            )

    def mark_live_ended(self, broadcast_key: str, end_time: int) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE broadcasts SET end_time = ?, updated_at = ? WHERE broadcast_key = ?",
                (end_time, now, broadcast_key),
            )

    def mark_replay_result(
        self,
        broadcast_key: str,
        *,
        replay_status: str,
        replay_url: str | None = None,
        replay_file: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE broadcasts SET
                    replay_status = ?,
                    replay_url = COALESCE(?, replay_url),
                    replay_file = COALESCE(?, replay_file),
                    updated_at = ?
                WHERE broadcast_key = ?
                """,
                (replay_status, replay_url, replay_file, now, broadcast_key),
            )

    def mark_file_uploaded(self, broadcast_key: str, file_path: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT uploaded_files FROM broadcasts WHERE broadcast_key = ?",
                (broadcast_key,),
            ).fetchone()
            files: list[str] = (
                json.loads(row["uploaded_files"]) if row and row["uploaded_files"] else []
            )
            if file_path not in files:
                files.append(file_path)
            conn.execute(
                "UPDATE broadcasts SET uploaded_files = ?, updated_at = ? WHERE broadcast_key = ?",
                (json.dumps(files, ensure_ascii=False), now, broadcast_key),
            )

    def get_broadcast(self, broadcast_key: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM broadcasts WHERE broadcast_key = ?",
                (broadcast_key,),
            ).fetchone()
            return dict(row) if row else None

    def is_replay_done(
        self,
        live_id: str | None = None,
        status_id: str | None = None,
        broadcast_key: str | None = None,
    ) -> bool:
        """判断是否已成功记录或下载过该场回放，防止重启时重复下载/推送。"""
        with self._lock, self._connect() as conn:
            conditions: list[str] = []
            params: list[str] = []
            if broadcast_key:
                conditions.append("broadcast_key = ?")
                params.append(broadcast_key)
            if live_id:
                conditions.append("live_id = ?")
                params.append(live_id)
            if status_id:
                conditions.append("status_id = ?")
                params.append(status_id)
            if not conditions:
                return False
            sql = (
                "SELECT replay_status, replay_file, replay_url FROM broadcasts "
                f"WHERE ({' OR '.join(conditions)})"
            )
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                if r["replay_status"] in ("downloaded", "recorded_url"):
                    return True
            return False

    def web_targets(self) -> list[sqlite3.Row]:
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT key, raw, paused FROM web_targets").fetchall()

    def save_target(self, key: str, raw: str | None, paused: bool) -> None:
        with self._lock, self._connect() as conn:
            if raw is None and not paused:
                conn.execute("DELETE FROM web_targets WHERE key=?", (key,))
            else:
                conn.execute("INSERT OR REPLACE INTO web_targets VALUES (?, ?, ?)", (key, raw, paused))

    def recent(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT nickname, title, start_time, replay_status, live_id
                FROM broadcasts ORDER BY start_time DESC LIMIT 50
            """)]

    def replace_live_file(self, key: str, old: str, new: str) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT live_files FROM broadcasts WHERE broadcast_key=?", (key,)).fetchone()
            if row:
                paths = json.loads(row["live_files"])
                if old in paths:
                    paths[paths.index(old)] = new
                    conn.execute("UPDATE broadcasts SET live_files=?, updated_at=? WHERE broadcast_key=?",
                                 (json.dumps(paths, ensure_ascii=False), _utc_now_iso(), key))
