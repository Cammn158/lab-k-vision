from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class LabDatabase:
    def __init__(self, db_path: Path, max_events: int = 10000) -> None:
        self.db_path = db_path
        self.max_events = max(100, int(max_events))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._insert_counter = 0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    person TEXT NOT NULL,
                    source TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    greeting TEXT NOT NULL,
                    embeddings_json TEXT NOT NULL,
                    wav_path TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL
                );
                """
            )
            self._conn.commit()

    def load_runtime_state(self, default_mode: str = "NORMAL") -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM kv_state").fetchall()
        data = {r["key"]: r["value"] for r in rows}
        return {
            "count": max(0, int(data.get("count", "0"))),
            "mode": data.get("mode", default_mode),
            "snooze_until": int(data.get("snooze_until", "0")),
        }

    def save_runtime_state(self, count: int, mode: str, snooze_until: int) -> None:
        items = [
            ("count", str(max(0, int(count)))),
            ("mode", str(mode)),
            ("snooze_until", str(max(0, int(snooze_until)))),
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO kv_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                items,
            )
            self._conn.commit()

    def record_event(
        self,
        event: str,
        count: int,
        person: str = "GUEST",
        source: str = "VISION",
        ts: int | None = None,
    ) -> dict[str, Any]:
        stamp = int(ts if ts is not None else time.time())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts, event, count, person, source) VALUES (?, ?, ?, ?, ?)",
                (stamp, event, int(count), person, source),
            )
            row_id = cur.lastrowid
            self._insert_counter += 1
            if self._insert_counter % 100 == 0:
                self._conn.execute(
                    "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                    (self.max_events,),
                )
            self._conn.commit()
        return {
            "id": row_id,
            "ts": stamp,
            "event": event,
            "count": int(count),
            "person": person,
            "source": source,
        }

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, event, count, person, source FROM events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_members(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name, greeting, embeddings_json, wav_path, created_ts FROM members ORDER BY name ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            embs = json.loads(r["embeddings_json"])
            out.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "greeting": r["greeting"],
                    "embeddings": embs,
                    "sample_count": len(embs),
                    "wav_path": r["wav_path"],
                    "created_ts": r["created_ts"],
                }
            )
        return out

    def upsert_member(
        self,
        name: str,
        greeting: str,
        embedding: list[float],
        wav_path: str = "",
        max_samples: int = 5,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Member name cannot be empty")
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT id, embeddings_json, wav_path FROM members WHERE LOWER(name)=LOWER(?)",
                (clean_name,),
            ).fetchone()
            if row:
                embs = json.loads(row["embeddings_json"])
                embs.append(embedding)
                if len(embs) > max_samples:
                    embs = embs[-max_samples:]
                final_wav = wav_path or row["wav_path"]
                self._conn.execute(
                    "UPDATE members SET name=?, greeting=?, embeddings_json=?, wav_path=? WHERE id=?",
                    (clean_name, greeting, json.dumps(embs), final_wav, row["id"]),
                )
                mid = row["id"]
            else:
                embs = [embedding]
                cur = self._conn.execute(
                    "INSERT INTO members(name, greeting, embeddings_json, wav_path, created_ts) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (clean_name, greeting, json.dumps(embs), wav_path, now),
                )
                mid = cur.lastrowid
                final_wav = wav_path
            self._conn.commit()
        return {
            "id": mid,
            "name": clean_name,
            "greeting": greeting,
            "sample_count": len(embs),
            "wav_path": final_wav,
            "created_ts": now,
        }

    def update_member_wav(self, member_id: int, wav_path: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE members SET wav_path=? WHERE id=?", (wav_path, member_id))
            self._conn.commit()

    def delete_member(self, member_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, name, wav_path FROM members WHERE id=?", (member_id,)
            ).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM members WHERE id=?", (member_id,))
            self._conn.commit()
            return dict(row)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
