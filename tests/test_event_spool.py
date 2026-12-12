"""Unit tests for offline event/alert/clip-metadata spool (store-and-forward)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent.spool import (
    ALLOWED_KINDS,
    EventSpool,
    build_wire_message,
    drain_with_sender,
    flush_to_sender,
    sanitize_payload,
)


@pytest.fixture
def spool(tmp_path: Path) -> EventSpool:
    db = tmp_path / "event_spool.db"
    store = EventSpool(db, max_entries=100, max_bytes=64 * 1024)
    yield store
    store.close()


def test_enqueue_while_offline_and_peek_fifo(spool: EventSpool):
    """Queueing while disconnected preserves FIFO order."""
    id1 = spool.enqueue("alert", {"camera": "cam1", "code": "motion"})
    id2 = spool.enqueue("event", {"name": "door_open"})
    id3 = spool.enqueue("clip_meta", {"clip_id": "c-1", "duration_sec": 12})

    assert id1 < id2 < id3
    items = spool.peek(limit=10)
    assert [i.id for i in items] == [id1, id2, id3]
    assert [i.kind for i in items] == ["alert", "event", "clip_meta"]
    assert items[0].payload["camera"] == "cam1"
    assert spool.pending_count() == 3


def test_fifo_replay_on_reconnect_marks_delivered(spool: EventSpool):
    """On reconnect, items replay oldest-first and are removed only after send."""
    spool.enqueue("alert", {"n": 1})
    spool.enqueue("alert", {"n": 2})
    spool.enqueue("event", {"n": 3})

    sent = []

    def send_fn(msg):
        sent.append(msg)

    result = drain_with_sender(send_fn, spool=spool, batch_size=50)
    assert result == {"sent": 3, "failed": 0, "remaining": 0}
    assert [m["data"]["n"] for m in sent] == [1, 2, 3]
    assert [m["type"] for m in sent] == ["alert", "alert", "event"]
    assert all("spool_id" in m for m in sent)
    assert spool.pending_count() == 0


def test_persistence_across_reopen(tmp_path: Path):
    """Queued items survive close/re-open of the SQLite database (restart)."""
    db = tmp_path / "persist.db"
    store = EventSpool(db, max_entries=50, max_bytes=10_000)
    store.enqueue("clip_meta", {"clip_id": "abc", "path": "/recordings/x.mp4"})
    store.enqueue("alert", {"severity": "high"})
    store.close()

    restored = EventSpool(db, max_entries=50, max_bytes=10_000)
    items = restored.peek(limit=10)
    assert len(items) == 2
    assert items[0].kind == "clip_meta"
    assert items[0].payload["clip_id"] == "abc"
    assert items[1].kind == "alert"
    assert items[1].payload["severity"] == "high"
    restored.close()


def test_bounded_capacity_evicts_oldest_by_entry_count(tmp_path: Path):
    store = EventSpool(tmp_path / "bound.db", max_entries=3, max_bytes=1_000_000)
    for n in range(5):
        store.enqueue("event", {"n": n})
    items = store.peek(limit=10)
    assert len(items) == 3
    assert [i.payload["n"] for i in items] == [2, 3, 4]
    assert store.pending_count() == 3
    store.close()


def test_bounded_capacity_evicts_oldest_by_byte_budget(tmp_path: Path):
    # Each payload ~40+ bytes; keep max_bytes tight so eviction triggers.
    store = EventSpool(tmp_path / "bytes.db", max_entries=100, max_bytes=120)
    store.enqueue("event", {"pad": "x" * 40, "n": 1})
    store.enqueue("event", {"pad": "x" * 40, "n": 2})
    store.enqueue("event", {"pad": "x" * 40, "n": 3})
    assert store.pending_count() < 3
    assert store.total_bytes() <= 120
    remaining = [i.payload["n"] for i in store.peek(limit=10)]
    # Oldest should be gone; newest retained.
    assert remaining[-1] == 3
    assert 1 not in remaining
    store.close()


def test_partial_failure_retries_without_losing_remaining(spool: EventSpool):
    """First failure stops drain; failed + unsent items stay queued for retry."""
    spool.enqueue("alert", {"n": 1})
    spool.enqueue("alert", {"n": 2})
    spool.enqueue("alert", {"n": 3})

    calls = {"count": 0}

    def flaky(msg):
        calls["count"] += 1
        if calls["count"] == 2:
            raise ConnectionError("WAN down")
        return None

    first = drain_with_sender(flaky, spool=spool, batch_size=50)
    assert first["sent"] == 1
    assert first["failed"] == 1
    assert first["remaining"] == 2

    pending = spool.peek(limit=10)
    assert [p.payload["n"] for p in pending] == [2, 3]
    assert pending[0].attempts == 1
    assert "WAN down" in (pending[0].last_error or "")

    # Retry succeeds for the rest.
    second = drain_with_sender(lambda m: None, spool=spool, batch_size=50)
    assert second == {"sent": 2, "failed": 0, "remaining": 0}


def test_async_flush_partial_failure(spool: EventSpool):
    spool.enqueue("event", {"n": 1})
    spool.enqueue("event", {"n": 2})

    sent = []

    async def send(msg):
        if msg["data"]["n"] == 2:
            raise RuntimeError("backend 503")
        sent.append(msg)

    async def run():
        return await flush_to_sender(send, spool=spool, batch_size=10)

    result = asyncio.run(run())
    assert result["sent"] == 1
    assert result["failed"] == 1
    assert result["remaining"] == 1
    assert spool.peek(1)[0].payload["n"] == 2


def test_reject_oversized_single_payload(tmp_path: Path):
    store = EventSpool(tmp_path / "tiny.db", max_entries=10, max_bytes=64)
    with pytest.raises(ValueError, match="exceeds spool max_bytes"):
        store.enqueue("event", {"blob": "y" * 200})
    assert store.pending_count() == 0
    store.close()


def test_unsupported_kind_rejected(spool: EventSpool):
    with pytest.raises(ValueError, match="unsupported"):
        spool.enqueue("heartbeat", {"cpu": 1})
    assert ALLOWED_KINDS == frozenset({"event", "alert", "clip_meta"})


def test_sanitize_strips_secrets_from_payload(spool: EventSpool):
    raw = {
        "camera": "cam1",
        "password": "super-secret",
        "token": "abc",
        "nested": {"api_key": "k", "ok": True},
        "rtsp_url": "rtsp://user:pass@192.168.1.5/stream",
        "note": "keep-me",
    }
    item_id = spool.enqueue("alert", raw)
    item = spool.peek(1)[0]
    assert item.id == item_id
    assert item.payload == {"camera": "cam1", "nested": {"ok": True}, "note": "keep-me"}
    assert "password" not in json.dumps(item.payload)
    assert "super-secret" not in json.dumps(item.payload)
    assert "rtsp_url" not in item.payload


def test_sanitize_payload_helper_and_wire_message():
    cleaned = sanitize_payload({"Authorization": "Bearer x", "code": 1})
    assert cleaned == {"code": 1}
    msg = build_wire_message("clip_meta", {"clip_id": "z", "secret": "nope"})
    assert msg["type"] == "clip_meta"
    assert msg["data"] == {"clip_id": "z"}
    assert "ts" in msg


def test_stats_and_mark_delivered(spool: EventSpool):
    a = spool.enqueue("alert", {"x": 1})
    spool.enqueue("event", {"x": 2})
    stats = spool.stats()
    assert stats["pending"] == 2
    assert stats["by_kind"]["alert"] == 1
    assert stats["by_kind"]["event"] == 1
    assert spool.mark_delivered(a) is True
    assert spool.pending_count() == 1
    assert spool.mark_delivered(a) is False


def test_publish_outbound_queues_when_disconnected(monkeypatch, tmp_path: Path):
    """ws_client.publish_outbound must spool when no active WebSocket."""
    from agent import spool as spool_mod
    from agent import ws_client

    store = EventSpool(tmp_path / "ws.db", max_entries=20, max_bytes=10_000)
    monkeypatch.setattr(spool_mod, "_default_spool", store)
    monkeypatch.setattr(ws_client, "_active_ws", None)

    result = ws_client.publish_outbound("alert", {"camera": "cam9", "password": "no"})
    assert result["status"] == "queued"
    assert result["spool_id"] is not None
    items = store.peek(5)
    assert len(items) == 1
    assert items[0].payload == {"camera": "cam9"}
    store.close()


def test_publish_outbound_async_send_then_spool_on_failure(monkeypatch, tmp_path: Path):
    from agent import spool as spool_mod
    from agent import ws_client

    store = EventSpool(tmp_path / "ws2.db", max_entries=20, max_bytes=10_000)
    monkeypatch.setattr(spool_mod, "_default_spool", store)

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.fail = False

        async def send(self, data: str):
            if self.fail:
                raise OSError("broken pipe")
            self.sent.append(json.loads(data))

    fake = FakeWS()
    monkeypatch.setattr(ws_client, "_active_ws", fake)

    async def run():
        ok = await ws_client.publish_outbound_async("event", {"n": 1})
        assert ok["status"] == "sent"
        assert store.pending_count() == 0
        assert fake.sent[0]["type"] == "event"

        fake.fail = True
        queued = await ws_client.publish_outbound_async("event", {"n": 2})
        assert queued["status"] == "queued"
        assert store.pending_count() == 1
        assert store.peek(1)[0].payload["n"] == 2

    asyncio.run(run())
    store.close()


def test_ws_flush_spool_helper(monkeypatch, tmp_path: Path):
    from agent import spool as spool_mod
    from agent import ws_client

    store = EventSpool(tmp_path / "flush.db", max_entries=20, max_bytes=10_000)
    monkeypatch.setattr(spool_mod, "_default_spool", store)
    store.enqueue("alert", {"n": 1})
    store.enqueue("clip_meta", {"clip_id": "c"})

    class FakeWS:
        def __init__(self):
            self.messages = []

        async def send(self, data: str):
            self.messages.append(json.loads(data))

    fake = FakeWS()
    result = asyncio.run(ws_client._flush_spool(fake))
    assert result["sent"] == 2
    assert result["remaining"] == 0
    assert [m["type"] for m in fake.messages] == ["alert", "clip_meta"]
    store.close()
