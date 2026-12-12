"""
STQC-ready camera inventory: hardware metadata, default-credential warnings,
and edge→backend serialization (additive optional fields).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Optional, Sequence

from agent.camera.default_credentials import (
    WARNING_CODE_DEFAULT_PASSWORD,
    check_configured_credentials,
)
from agent.camera.device_info import (
    DEVICE_METADATA_FIELDS,
    extract_device_information,
    fallback_device_metadata,
    merge_device_metadata,
)
from agent.config import CAMS_JSON_PATH, VAULT_PATH

logger = logging.getLogger(__name__)

# Local STQC keys that may be set on cams.json / site config and are passed through.
STQC_PASSTHROUGH_KEYS = (
    "stqc_status",
    "stqc_certified",
    "stqc_certificate_id",
    "stqc_compliance_level",
    "stqc_metadata",
)


CredentialLoader = Callable[[], tuple[Optional[str], Optional[str]]]
DeviceInfoFetcher = Callable[[str, str, str], Optional[Mapping[str, Any]]]


def _load_shared_camera_credentials(
    vault_path: Path | str = VAULT_PATH,
) -> tuple[Optional[str], Optional[str]]:
    """Decrypt shared NVR/camera vault credentials. Never logs secret values."""
    path = Path(vault_path)
    if not path.is_file():
        return None, None
    try:
        from agent.security.vault import decrypt

        with open(path, encoding="utf-8") as f:
            vault = json.load(f)
        if not isinstance(vault, dict):
            return None, None
        user = decrypt(vault["user"]) if vault.get("user") is not None else None
        password = (
            decrypt(vault["password"]) if vault.get("password") is not None else None
        )
        return user, password
    except Exception:
        # Do not log exception details that might include vault contents.
        logger.warning("camera credential vault unavailable for inventory check")
        return None, None


def _load_cams(path: Path | str = CAMS_JSON_PATH) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [c for c in data if isinstance(c, dict)]
    except Exception:
        pass
    return []


def _save_cams(cams: Sequence[Mapping[str, Any]], path: Path | str = CAMS_JSON_PATH) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(list(cams), f, indent=2)
    temporary.replace(destination)


def _stqc_passthrough(cam: Mapping[str, Any]) -> dict[str, Any]:
    """Copy locally configured STQC fields when present (additive optional)."""
    out: dict[str, Any] = {}
    for key in STQC_PASSTHROUGH_KEYS:
        if key in cam and cam[key] is not None:
            out[key] = cam[key]
    # Also pass through any additional stqc_* keys configured locally.
    for key, value in cam.items():
        if (
            isinstance(key, str)
            and key.startswith("stqc_")
            and key not in out
            and value is not None
        ):
            out[key] = value
    return out


def fetch_onvif_device_information(
    ip: str,
    username: str,
    password: str,
    *,
    ports: Sequence[int] = (80, 8899, 8080, 2020),
) -> Optional[dict[str, Optional[str]]]:
    """
    Best-effort ONVIF GetDeviceInformation for one camera IP.

    Returns normalized metadata dict or None. Never logs credentials.
    """
    try:
        from onvif import ONVIFCamera
    except ImportError:
        return None

    import socket

    for port in ports:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex((ip, port)) != 0:
                    continue
        except Exception:
            continue
        try:
            cam = ONVIFCamera(ip, port, username or "", password or "")
            info = cam.devicemgmt.GetDeviceInformation()
            return extract_device_information(info)
        except Exception:
            continue
    return None


def enrich_camera_entry(
    cam: MutableMapping[str, Any],
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    fetcher: Optional[DeviceInfoFetcher] = None,
    force_fetch: bool = False,
) -> bool:
    """
    Fill make/model/firmware_version/serial_number on a camera dict when missing.

    Uses ONVIF when credentials + fetcher/network allow; otherwise local fallbacks.
    Returns True if the entry changed.
    """
    changed = False
    missing = any(not cam.get(field) for field in DEVICE_METADATA_FIELDS)
    ip = str(cam.get("ip") or cam.get("rtsp_host") or "").strip()

    if missing and ip and username is not None and password is not None:
        needs_fetch = force_fetch or missing
        if needs_fetch:
            fetch = fetcher or (
                lambda host, user, pwd: fetch_onvif_device_information(host, user, pwd)
            )
            try:
                metadata = fetch(ip, username, password)
            except Exception:
                metadata = None
            if metadata:
                changed = merge_device_metadata(cam, metadata) or changed

    # Always apply local fallbacks for fields still missing (e.g. manufacturer alias).
    changed = merge_device_metadata(cam, fallback_device_metadata(cam)) or changed
    return changed


def sync_inventory_metadata(
    cams: Optional[list[dict]] = None,
    *,
    cams_path: Path | str = CAMS_JSON_PATH,
    credential_loader: Optional[CredentialLoader] = None,
    fetcher: Optional[DeviceInfoFetcher] = None,
    persist: bool = True,
) -> list[dict]:
    """
    Periodic inventory sync: enrich camera hardware metadata and persist cams.json.

    Safe to call from discovery/watchdog. Does not wipe selected_channels or
    other provisioned fields.
    """
    if cams is None:
        cams = _load_cams(cams_path)
    if not cams:
        return []

    loader = credential_loader or _load_shared_camera_credentials
    username, password = loader()

    changed_any = False
    for cam in cams:
        if enrich_camera_entry(
            cam,
            username=username,
            password=password,
            fetcher=fetcher,
        ):
            changed_any = True

    if persist and changed_any:
        _save_cams(cams, cams_path)
        logger.info("camera inventory metadata updated for %s camera(s)", len(cams))
    return cams


def build_camera_inventory_entry(
    cam: Mapping[str, Any],
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    credential_check: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Build one edge→backend inventory object (additive optional fields).

    Never includes username, password, or other secrets.
    """
    meta = fallback_device_metadata(cam)
    entry: dict[str, Any] = {}

    ip = str(cam.get("ip") or "").strip()
    if ip:
        entry["ip"] = ip

    for field in DEVICE_METADATA_FIELDS:
        value = meta.get(field)
        if value is not None:
            entry[field] = value

    if credential_check is None:
        credential_check = check_configured_credentials(username, password)
    entry["default_password_detected"] = bool(
        credential_check.get("default_password_detected")
    )
    warning_code = credential_check.get("warning_code")
    if entry["default_password_detected"] and warning_code:
        entry["warning_code"] = warning_code
    elif entry["default_password_detected"]:
        entry["warning_code"] = WARNING_CODE_DEFAULT_PASSWORD

    # Optional channel hints for backend correlation (additive, non-secret).
    if "channels" in cam and cam["channels"] is not None:
        entry["channels"] = cam["channels"]
    if cam.get("selected_channels") is not None:
        entry["selected_channels"] = cam["selected_channels"]

    entry.update(_stqc_passthrough(cam))
    return entry


def build_camera_inventory(
    cams: Optional[Iterable[Mapping[str, Any]]] = None,
    *,
    cams_path: Path | str = CAMS_JSON_PATH,
    username: Optional[str] = None,
    password: Optional[str] = None,
    credential_loader: Optional[CredentialLoader] = None,
) -> list[dict[str, Any]]:
    """
    Build the full inventory list for heartbeat / health payloads.

    Credentials are loaded once (shared vault) and used only for the
    default-password boolean check — never included in the returned payload.
    """
    if cams is None:
        cams = _load_cams(cams_path)

    if username is None and password is None and credential_loader is not None:
        username, password = credential_loader()
    elif username is None and password is None:
        username, password = _load_shared_camera_credentials()

    check = check_configured_credentials(username, password)
    inventory = [
        build_camera_inventory_entry(
            cam,
            username=username,
            password=password,
            credential_check=check,
        )
        for cam in cams
        if isinstance(cam, Mapping)
    ]
    return inventory


def attach_inventory_to_cameras_payload(
    cameras_payload: MutableMapping[str, Any],
    inventory: Optional[Sequence[Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Attach inventory under cameras.inventory without removing existing fields.
    """
    if inventory is None:
        inventory = build_camera_inventory()
    if inventory:
        cameras_payload["inventory"] = list(inventory)
    return dict(cameras_payload)
