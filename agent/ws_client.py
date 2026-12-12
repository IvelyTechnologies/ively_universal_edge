# websocket client — cloud connection + command dispatch + enhanced heartbeat
#
# Heartbeat includes per-stream health (EDGE-02), VPN status, system metrics,
# and legacy camera summary for backward compatibility.
#
# Outbound alerts/events/clip metadata use the local EventSpool when the
# WebSocket is down or a send fails; queued items replay FIFO on reconnect.

import asyncio
import inspect
import json
import os
import time
from typing import Any, Dict

import websockets
from dotenv import load_dotenv

load_dotenv("/opt/ively/agent/.env")

DEVICE = os.getenv("DEVICE_ID")
CLOUD_URL = (os.getenv("CLOUD_URL") or "cloud.ively.ai").strip().replace("https://", "").replace("http://", "").strip("/")

from agent.config import HEARTBEAT_INTERVAL_SEC, SPOOL_FLUSH_BATCH
from agent.spool import (
    ALLOWED_KINDS,
    build_wire_message,
    enqueue_outbound,
    flush_to_sender,
    get_default_spool,
)

try:
    from agent.ota.version import VERSION as EDGE_VERSION
except ImportError:
    EDGE_VERSION = "0.0.0"

try:
    from agent.commands import handle as handle_command
except ImportError:
    handle_command = None

# WireGuard status (optional)
try:
    from agent.wireguard.client import get_status as wg_get_status, load_state as wg_load_state
    HAS_WIREGUARD = True
except ImportError:
    HAS_WIREGUARD = False

# Camera worker manager (injected from main.py)
_worker_manager = None

# Active cloud WebSocket (set while connected). Used by publish_outbound.
_active_ws = None


def set_worker_manager(manager) -> None:
    """Called by main.py to inject the CameraWorkerManager instance."""
    global _worker_manager
    _worker_manager = manager


def is_cloud_connected() -> bool:
    """True while a cloud WebSocket session is active."""
    return _active_ws is not None


def publish_outbound(kind: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Send an alert/event/clip_meta message to the cloud, or spool it if offline.

    Backwards-compatible entry point for producers. Returns a small status dict:
      {"status": "sent"|"queued", "spool_id": optional int}
    Never accepts or persists camera credentials — spool sanitizes the payload.
    """
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"unsupported outbound kind: {kind!r}")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")

    ws = _active_ws
    if ws is None:
        spool_id = enqueue_outbound(kind, payload)
        return {"status": "queued", "spool_id": spool_id}

    message = build_wire_message(kind, payload)
    try:
        # websockets sync send is not available on all versions; schedule on loop.
        loop = asyncio.get_event_loop()
        if loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(ws.send(json.dumps(message)), loop)
            fut.result(timeout=15)
        else:
            loop.run_until_complete(ws.send(json.dumps(message)))
        return {"status": "sent", "spool_id": None}
    except Exception:
        spool_id = enqueue_outbound(kind, payload)
        return {"status": "queued", "spool_id": spool_id}


async def publish_outbound_async(kind: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Async variant of publish_outbound for callers already on the WS event loop."""
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"unsupported outbound kind: {kind!r}")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")

    ws = _active_ws
    if ws is None:
        spool_id = enqueue_outbound(kind, payload)
        return {"status": "queued", "spool_id": spool_id}

    message = build_wire_message(kind, payload)
    try:
        await ws.send(json.dumps(message))
        return {"status": "sent", "spool_id": None}
    except Exception:
        spool_id = enqueue_outbound(kind, payload)
        return {"status": "queued", "spool_id": spool_id}


def _vpn_info() -> dict:
    """Collect VPN status for heartbeat (spec field: vpn_status)."""
    if not HAS_WIREGUARD:
        return {"vpn": "not_installed", "vpn_status": "not_installed"}
    state = wg_load_state()
    if state is None:
        return {"vpn": "not_configured", "vpn_status": "not_configured"}
    try:
        status = wg_get_status()
        connected = bool(status.get("interface_up"))
        vpn_state = "connected" if connected else "disconnected"
        return {
            "vpn": vpn_state,
            "vpn_status": vpn_state,
            "vpn_ip": status.get("vpn_ip") or state.get("vpn_ip"),
        }
    except Exception:
        return {"vpn": "error", "vpn_status": "error"}


def _system_uptime() -> float:
    """System uptime in seconds."""
    try:
        with open("/proc/uptime", "r") as f:
            return float(f.readline().split()[0])
    except Exception:
        return 0.0


def _system_metrics() -> dict:
    """Collect CPU, memory, disk for heartbeat."""
    try:
        import psutil
        return {
            "cpu_percent": round(psutil.cpu_percent(interval=0), 1),
            "memory_percent": round(psutil.virtual_memory().percent, 1),
            "disk_percent": round(psutil.disk_usage("/").percent, 1),
        }
    except Exception:
        return {}


def _camera_summary() -> dict:
    """Legacy aggregate camera summary (kept for dashboards that read it)."""
    if _worker_manager is None:
        return {}
    try:
        return _worker_manager.get_summary()
    except Exception:
        return {}


def _camera_streams() -> list[dict]:
    """Per-stream health array required by se_backend EDGE-02."""
    if _worker_manager is None:
        return []
    try:
        return _worker_manager.get_heartbeat_streams()
    except Exception:
        return []


def _camera_inventory() -> list[dict]:
    """STQC camera inventory (hardware metadata + default-credential warning)."""
    try:
        from agent.camera.inventory import build_camera_inventory

        return build_camera_inventory()
    except Exception:
        return []


def build_heartbeat_payload() -> dict:
    """Build full heartbeat JSON for cloud."""
    heartbeat = {
        "type": "heartbeat",
        "version": EDGE_VERSION,
        "uptime": round(_system_uptime(), 0),
    }
    heartbeat.update(_vpn_info())
    heartbeat.update(_system_metrics())

    streams = _camera_streams()
    summary = _camera_summary()
    inventory = _camera_inventory()
    cameras_payload: dict = {}
    if summary:
        cameras_payload.update(summary)
    if streams:
        cameras_payload["streams"] = streams
    if inventory:
        # Additive optional field — older backends ignore unknown keys.
        cameras_payload["inventory"] = inventory
    if cameras_payload:
        heartbeat["cameras"] = cameras_payload
    return heartbeat


async def _heartbeat(ws):
    """Send periodic heartbeat so cloud can read device + per-stream health."""
    while True:
        try:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
            await ws.send(json.dumps(build_heartbeat_payload()))
            # Opportunistic spool drain between heartbeats while still connected.
            await _flush_spool(ws)
        except Exception:
            break


async def _flush_spool(ws) -> Dict[str, int]:
    """Replay queued alerts/events/clip metadata FIFO; stop on first send failure."""

    async def _send(message: Dict[str, Any]) -> None:
        await ws.send(json.dumps(message))

    result = await flush_to_sender(
        _send,
        spool=get_default_spool(),
        batch_size=SPOOL_FLUSH_BATCH,
    )
    if result["sent"]:
        print(
            f"[spool] flushed sent={result['sent']} "
            f"failed={result['failed']} remaining={result['remaining']}"
        )
    return result


async def run():
    global _active_ws
    while True:
        try:
            # Provisioning already stores TOKEN in the agent environment.
            # Support both the new and legacy websockets client APIs.
            token = (os.getenv("TOKEN") or "").strip()
            options = {}
            if token:
                header_arg = ("additional_headers" if "additional_headers" in
                              inspect.signature(websockets.connect).parameters else "extra_headers")
                options[header_arg] = {"X-Edge-Token": token}
            async with websockets.connect(
                f"wss://{CLOUD_URL}/ws/{DEVICE}", **options
            ) as ws:
                _active_ws = ws
                try:
                    # Drain anything queued while we were offline, then heartbeat.
                    await _flush_spool(ws)
                    asyncio.create_task(_heartbeat(ws))
                    while True:
                        msg = await ws.recv()
                        print("CMD:", msg)
                        if handle_command:
                            # OTA and other handlers may block; run in executor to keep connection alive
                            loop = asyncio.get_event_loop()
                            response = await loop.run_in_executor(None, handle_command, msg)
                            if response:
                                await ws.send(response)
                finally:
                    _active_ws = None
        except Exception:
            _active_ws = None
            await asyncio.sleep(5)


def start_ws():
    asyncio.run(run())
