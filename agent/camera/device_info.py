"""Parse and normalize camera hardware metadata from ONVIF / local config."""

from __future__ import annotations

from typing import Any, Mapping, MutableMapping, Optional


DEVICE_METADATA_FIELDS = (
    "make",
    "model",
    "firmware_version",
    "serial_number",
)


def _as_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _attr_or_key(source: Any, *names: str) -> Any:
    """Read the first present attribute or mapping key (case-insensitive for keys)."""
    if source is None:
        return None
    if isinstance(source, Mapping):
        lower_map = {str(k).lower(): v for k, v in source.items()}
        for name in names:
            if name in source and source[name] is not None:
                return source[name]
            lowered = name.lower()
            if lowered in lower_map and lower_map[lowered] is not None:
                return lower_map[lowered]
        return None
    for name in names:
        if hasattr(source, name):
            value = getattr(source, name)
            if value is not None:
                return value
    return None


def extract_device_information(info: Any) -> dict[str, Optional[str]]:
    """
    Normalize ONVIF GetDeviceInformation (object or dict) into inventory fields.

    Safe fallbacks: missing attributes become None; never raises on partial data.
    """
    make = _as_optional_str(
        _attr_or_key(info, "Manufacturer", "manufacturer", "make", "Make")
    )
    model = _as_optional_str(_attr_or_key(info, "Model", "model"))
    firmware_version = _as_optional_str(
        _attr_or_key(
            info,
            "FirmwareVersion",
            "firmware_version",
            "Firmware",
            "firmware",
        )
    )
    serial_number = _as_optional_str(
        _attr_or_key(
            info,
            "SerialNumber",
            "serial_number",
            "Serial",
            "serial",
        )
    )
    return {
        "make": make,
        "model": model,
        "firmware_version": firmware_version,
        "serial_number": serial_number,
    }


def fallback_device_metadata(cam: Mapping[str, Any]) -> dict[str, Optional[str]]:
    """
    Derive best-effort metadata from an existing camera config entry
    when ONVIF enrichment is unavailable.
    """
    make = _as_optional_str(
        cam.get("make")
        or cam.get("manufacturer")
        or cam.get("Manufacturer")
    )
    model = _as_optional_str(cam.get("model") or cam.get("Model"))
    # Manual entries often use model="manual" — treat as unknown hardware model.
    if model and model.lower() == "manual":
        model = None
    firmware_version = _as_optional_str(
        cam.get("firmware_version") or cam.get("FirmwareVersion")
    )
    serial_number = _as_optional_str(
        cam.get("serial_number") or cam.get("SerialNumber")
    )
    return {
        "make": make,
        "model": model,
        "firmware_version": firmware_version,
        "serial_number": serial_number,
    }


def merge_device_metadata(
    cam: MutableMapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    overwrite: bool = False,
) -> bool:
    """
    Merge hardware metadata into a camera dict.

    Returns True if the camera dict changed. Empty/None values never overwrite
    existing non-empty fields unless overwrite=True.
    """
    changed = False
    for field in DEVICE_METADATA_FIELDS:
        incoming = _as_optional_str(metadata.get(field))
        if incoming is None:
            continue
        current = _as_optional_str(cam.get(field))
        # Allow replacing the provision-UI placeholder "manual" with a real model.
        replaceable_placeholder = (
            field == "model" and current is not None and current.lower() == "manual"
        )
        if overwrite or current is None or replaceable_placeholder:
            if current != incoming:
                cam[field] = incoming
                changed = True
    return changed
