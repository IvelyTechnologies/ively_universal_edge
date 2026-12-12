# spool — bounded local SQLite store-and-forward for edge outbound messages
#
# Persists alerts, events, and clip metadata when the cloud WebSocket is down
# or a send fails. Replays in FIFO order on reconnect. Enforces max entries /
# max payload bytes with oldest-first eviction so the edge disk cannot fill.
#
# Never stores plaintext camera credentials or secrets — payload keys that look
# like secrets are stripped before persistence and never logged.

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from agent.config import (
    SPOOL_DB_PATH,
    SPOOL_FLUSH_BATCH,
    SPOOL_MAX_BYTES,
    SPOOL_MAX_ENTRIES,
)

ALLOWED_KINDS = frozenset({"event", "alert", "clip_meta"})

# Keys (case-insensitive, nested) that must never be persisted or logged.
_SECRET_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "private_key",
    "access_key",
    "rtsp_url",  # may embed user:pass@host
    "vault",
)


@dataclass(frozen=True)
class SpoolItem:
    """One queued outbound message awaiting confirmed delivery."""

    id: int
    kind: str
    created_at: float
    payload: Dict[str, Any]
    payload_bytes: int
    attempts: int
    last_error: Optional[str] = None

    def wire_message(self) -> Dict[str, Any]:
        """Envelope sent over the cloud WebSocket."""
        return {
            "type": self.kind,
            "ts": self.created_at,
            "spool_id": self.id,
            "data": self.payload,
        }


def _is_secret_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    if lowered in {"password", "passwd", "secret", "token", "authorization", "vault"}:
        return True
    return any(frag in lowered for frag in _SECRET_KEY_FRAGMENTS)


def sanitize_payload(value: Any) -> Any:
    """
    Deep-copy JSON-ish data while redacting secret-looking keys.
    Non-dict/list leaves are returned as-is (must already be JSON-serializable).
    """
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for key, child in value.items():
            if not isinstance(key, str) or _is_secret_key(key):
                continue
            cleaned[key] = sanitize_payload(child)
        return cleaned
    if isinstance(value, list):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_payload(item) for item in value]
    return value


def build_wire_message(kind: str, payload: Dict[str, Any], *, created_at: Optional[float] = None) -> Dict[str, Any]:
    """Build the outbound WS envelope without a spool id (live send path)."""
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"unsupported spool kind: {kind!r}")
    ts = time.time() if created_at is None else float(created_at)
    return {
        "type": kind,
        "ts": ts,
        "data": sanitize_payload(payload),
    }


class EventSpool:
    """
    Thread-safe, bounded SQLite FIFO for outbound edge messages.

    Delivery contract:
      - enqueue() persists a sanitized payload
      - peek() returns pending items oldest-first
      - mark_delivered() removes an item only after confirmed send
      - mark_failed() keeps the item and increments attempts
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        max_entries: int = SPOOL_MAX_ENTRIES,
        max_bytes: int = SPOOL_MAX_BYTES,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        self.db_path = Path(db_path)
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._open()

    def _open(self) -> None:
        parent = self.db_path.parent
        if str(parent):
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS spool_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_bytes INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_spool_created
                ON spool_items(created_at, id);
            """
        )
        conn.commit()
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def reopen(self) -> None:
        """Close and reopen the DB handle (simulates process restart for tests)."""
        with self._lock:
            self.close()
            self._open()

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("EventSpool is closed")
        return self._conn

    def enqueue(self, kind: str, payload: Dict[str, Any], *, created_at: Optional[float] = None) -> int:
        """Persist one outbound item. Returns the assigned spool id."""
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"unsupported spool kind: {kind!r}")
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dict")

        clean = sanitize_payload(payload)
        blob = json.dumps(clean, separators=(",", ":"), ensure_ascii=False)
        size = len(blob.encode("utf-8"))
        if size > self.max_bytes:
            raise ValueError(
                f"payload size {size} exceeds spool max_bytes {self.max_bytes}"
            )
        ts = time.time() if created_at is None else float(created_at)

        with self._lock:
            db = self._db()
            cur = db.execute(
                """
                INSERT INTO spool_items
                    (created_at, kind, payload_json, payload_bytes, attempts, last_error)
                VALUES (?, ?, ?, ?, 0, NULL)
                """,
                (ts, kind, blob, size),
            )
            item_id = int(cur.lastrowid)
            self._enforce_bounds(db)
            db.commit()
            return item_id

    def peek(self, limit: int = SPOOL_FLUSH_BATCH) -> List[SpoolItem]:
        """Return up to `limit` pending items in FIFO (oldest first) order."""
        if limit < 1:
            return []
        with self._lock:
            rows = self._db().execute(
                """
                SELECT id, created_at, kind, payload_json, payload_bytes,
                       attempts, last_error
                FROM spool_items
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def mark_delivered(self, item_id: int) -> bool:
        """Remove an item after confirmed send. Returns True if a row was deleted."""
        with self._lock:
            db = self._db()
            cur = db.execute("DELETE FROM spool_items WHERE id = ?", (int(item_id),))
            db.commit()
            return (cur.rowcount or 0) > 0

    def mark_delivered_many(self, item_ids: Sequence[int]) -> int:
        """Delete multiple delivered items. Returns deleted count."""
        ids = [int(i) for i in item_ids]
        if not ids:
            return 0
        with self._lock:
            db = self._db()
            placeholders = ",".join("?" for _ in ids)
            cur = db.execute(
                f"DELETE FROM spool_items WHERE id IN ({placeholders})",
                ids,
            )
            db.commit()
            return cur.rowcount or 0

    def mark_failed(self, item_id: int, error: str = "") -> bool:
        """Keep the item queued and record a failed send attempt."""
        # Never log raw secrets — errors are truncated and payload is separate.
        safe_error = (error or "")[:500]
        with self._lock:
            db = self._db()
            cur = db.execute(
                """
                UPDATE spool_items
                SET attempts = attempts + 1, last_error = ?
                WHERE id = ?
                """,
                (safe_error or None, int(item_id)),
            )
            db.commit()
            return (cur.rowcount or 0) > 0

    def pending_count(self) -> int:
        with self._lock:
            row = self._db().execute("SELECT COUNT(*) AS c FROM spool_items").fetchone()
        return int(row["c"] if row else 0)

    def total_bytes(self) -> int:
        with self._lock:
            row = self._db().execute(
                "SELECT COALESCE(SUM(payload_bytes), 0) AS b FROM spool_items"
            ).fetchone()
        return int(row["b"] if row else 0)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            db = self._db()
            count = int(db.execute("SELECT COUNT(*) AS c FROM spool_items").fetchone()["c"])
            nbytes = int(
                db.execute(
                    "SELECT COALESCE(SUM(payload_bytes), 0) AS b FROM spool_items"
                ).fetchone()["b"]
            )
            by_kind_rows = db.execute(
                """
                SELECT kind, COUNT(*) AS c
                FROM spool_items
                GROUP BY kind
                """
            ).fetchall()
        return {
            "pending": count,
            "bytes": nbytes,
            "max_entries": self.max_entries,
            "max_bytes": self.max_bytes,
            "by_kind": {str(r["kind"]): int(r["c"]) for r in by_kind_rows},
            "db_path": str(self.db_path),
        }

    def _enforce_bounds(self, db: sqlite3.Connection) -> int:
        """
        Evict oldest rows until within max_entries and max_bytes.
        Caller must hold the lock; commit is left to the caller.
        Returns number of evicted rows.
        """
        evicted = 0
        while True:
            row = db.execute(
                """
                SELECT COUNT(*) AS c,
                       COALESCE(SUM(payload_bytes), 0) AS b
                FROM spool_items
                """
            ).fetchone()
            count = int(row["c"])
            nbytes = int(row["b"])
            if count <= self.max_entries and nbytes <= self.max_bytes:
                break
            if count == 0:
                break
            victim = db.execute(
                """
                SELECT id FROM spool_items
                ORDER BY created_at ASC, id ASC
                LIMIT 1
                """
            ).fetchone()
            if victim is None:
                break
            db.execute("DELETE FROM spool_items WHERE id = ?", (int(victim["id"]),))
            evicted += 1
        return evicted

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> SpoolItem:
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            payload = {"value": payload}
        return SpoolItem(
            id=int(row["id"]),
            kind=str(row["kind"]),
            created_at=float(row["created_at"]),
            payload=payload,
            payload_bytes=int(row["payload_bytes"]),
            attempts=int(row["attempts"]),
            last_error=row["last_error"],
        )


# ---------------------------------------------------------------------------
# Process-wide default spool (lazy), used by the WebSocket transport.
# ---------------------------------------------------------------------------
_default_lock = threading.Lock()
_default_spool: Optional[EventSpool] = None


def get_default_spool() -> EventSpool:
    """Return the process-wide EventSpool singleton."""
    global _default_spool
    if _default_spool is not None:
        return _default_spool
    with _default_lock:
        if _default_spool is None:
            _default_spool = EventSpool(
                SPOOL_DB_PATH,
                max_entries=SPOOL_MAX_ENTRIES,
                max_bytes=SPOOL_MAX_BYTES,
            )
        return _default_spool


def reset_default_spool_for_tests() -> None:
    """Close and clear the singleton (tests only)."""
    global _default_spool
    with _default_lock:
        if _default_spool is not None:
            _default_spool.close()
            _default_spool = None


def enqueue_outbound(kind: str, payload: Dict[str, Any]) -> int:
    """Enqueue on the default spool (used when offline or after send failure)."""
    return get_default_spool().enqueue(kind, payload)


async def flush_to_sender(
    send_coro,
    *,
    spool: Optional[EventSpool] = None,
    batch_size: int = SPOOL_FLUSH_BATCH,
) -> Dict[str, int]:
    """
    Replay pending items FIFO via `send_coro(wire_message_dict)`.

    `send_coro` must be an async callable that raises on failure.
    Items are removed only after a successful send. On the first failure the
    failing item is marked failed and remaining items stay queued.

    Returns counts: {"sent": N, "failed": 0|1, "remaining": M}.
    """
    store = spool if spool is not None else get_default_spool()
    sent = 0
    failed = 0
    items = store.peek(limit=batch_size)
    for item in items:
        try:
            await send_coro(item.wire_message())
        except Exception as exc:
            store.mark_failed(item.id, str(exc))
            failed = 1
            break
        store.mark_delivered(item.id)
        sent += 1
    return {
        "sent": sent,
        "failed": failed,
        "remaining": store.pending_count(),
    }


def drain_with_sender(
    send_fn,
    *,
    spool: Optional[EventSpool] = None,
    batch_size: int = SPOOL_FLUSH_BATCH,
) -> Dict[str, int]:
    """
    Synchronous FIFO drain helper for unit tests / sync callers.

    `send_fn(wire_message_dict)` must raise on failure.
    """
    store = spool if spool is not None else get_default_spool()
    sent = 0
    failed = 0
    items = store.peek(limit=batch_size)
    for item in items:
        try:
            send_fn(item.wire_message())
        except Exception as exc:
            store.mark_failed(item.id, str(exc))
            failed = 1
            break
        store.mark_delivered(item.id)
        sent += 1
    return {
        "sent": sent,
        "failed": failed,
        "remaining": store.pending_count(),
    }
