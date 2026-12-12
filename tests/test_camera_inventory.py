"""STQC P0 #2 — camera hardware inventory, default-credential warnings, serialization."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from agent.camera.default_credentials import (
    WARNING_CODE_DEFAULT_PASSWORD,
    assert_no_secret_leak,
    check_configured_credentials,
    is_default_credential,
    known_default_credential_pairs,
)
from agent.camera.device_info import (
    extract_device_information,
    fallback_device_metadata,
    merge_device_metadata,
)
from agent.camera.inventory import (
    attach_inventory_to_cameras_payload,
    build_camera_inventory,
    build_camera_inventory_entry,
    enrich_camera_entry,
    sync_inventory_metadata,
)
from agent.camera.onvif_scan import _camera_record_from_device_info
from agent.ws_client import build_heartbeat_payload


class _MemoryLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


def test_extract_device_information_from_onvif_object():
    info = SimpleNamespace(
        Manufacturer="Hikvision",
        Model="DS-2CD2143G0-I",
        FirmwareVersion="V5.7.3 build 123",
        SerialNumber="DS-ABC123456",
    )
    meta = extract_device_information(info)
    assert meta == {
        "make": "Hikvision",
        "model": "DS-2CD2143G0-I",
        "firmware_version": "V5.7.3 build 123",
        "serial_number": "DS-ABC123456",
    }


def test_extract_device_information_from_dict_and_partial():
    meta = extract_device_information(
        {"manufacturer": "Dahua", "Model": "IPC-HFW1431S", "firmware": "2.800"}
    )
    assert meta["make"] == "Dahua"
    assert meta["model"] == "IPC-HFW1431S"
    assert meta["firmware_version"] == "2.800"
    assert meta["serial_number"] is None


def test_extract_device_information_tolerates_empty():
    assert extract_device_information(None) == {
        "make": None,
        "model": None,
        "firmware_version": None,
        "serial_number": None,
    }
    assert extract_device_information({})["make"] is None


def test_fallback_ignores_manual_placeholder():
    meta = fallback_device_metadata(
        {"ip": "10.0.0.1", "model": "manual", "make": "CP Plus"}
    )
    assert meta["make"] == "CP Plus"
    assert meta["model"] is None


def test_merge_device_metadata_replaces_manual_model():
    cam = {"ip": "10.0.0.2", "model": "manual", "channels": 4}
    changed = merge_device_metadata(
        cam,
        {
            "make": "Hikvision",
            "model": "DS-7608",
            "firmware_version": "4.1.0",
            "serial_number": "SN1",
        },
    )
    assert changed is True
    assert cam["make"] == "Hikvision"
    assert cam["model"] == "DS-7608"
    assert cam["firmware_version"] == "4.1.0"
    assert cam["serial_number"] == "SN1"
    assert cam["channels"] == 4


def test_onvif_scan_record_includes_hardware_fields():
    info = SimpleNamespace(
        Manufacturer="Axis",
        Model="P3245-LVE",
        FirmwareVersion="10.12.0",
        SerialNumber="B8A44F",
    )
    record = _camera_record_from_device_info("192.168.0.50", info, 1)
    assert record["ip"] == "192.168.0.50"
    assert record["make"] == "Axis"
    assert record["model"] == "P3245-LVE"
    assert record["firmware_version"] == "10.12.0"
    assert record["serial_number"] == "B8A44F"
    assert record["channels"] == 1


@pytest.mark.parametrize(
    "user,password,expected",
    [
        ("admin", "admin", True),
        ("Admin", "12345", True),
        ("admin", "tlJwpbo6", True),
        ("root", "ismart12", True),
        ("admin", "CorrectHorseBattery", False),
        ("siteops", "admin", False),
        (None, "admin", False),
        ("admin", None, False),
    ],
)
def test_is_default_credential(user, password, expected):
    assert is_default_credential(user, password) is expected


def test_known_default_list_is_non_empty():
    pairs = known_default_credential_pairs()
    assert ("admin", "admin") in pairs
    assert len(pairs) >= 10


def test_check_configured_credentials_payload_has_no_secrets():
    secret_user = "admin"
    secret_pass = "admin"
    result = check_configured_credentials(secret_user, secret_pass)
    assert result["default_password_detected"] is True
    assert result["warning_code"] == WARNING_CODE_DEFAULT_PASSWORD
    assert "password" not in result
    assert "username" not in result
    assert "user" not in result
    assert secret_pass not in json.dumps(result)
    assert_no_secret_leak(result, [secret_pass])


def test_check_configured_credentials_clean():
    result = check_configured_credentials("edge_ops", "S3cure!Value-9")
    assert result == {"default_password_detected": False, "warning_code": None}


def test_inventory_entry_serialization_and_stqc_passthrough():
    cam = {
        "ip": "192.168.0.10",
        "make": "Hikvision",
        "model": "DS-2CD",
        "firmware_version": "V5.5",
        "serial_number": "SN-99",
        "channels": 1,
        "selected_channels": [1],
        "stqc_status": "compliant",
        "stqc_certified": True,
        "stqc_certificate_id": "STQC-TEST-001",
    }
    secret = "admin"
    entry = build_camera_inventory_entry(cam, username="admin", password=secret)
    assert entry["default_password_detected"] is True
    assert entry["warning_code"] == WARNING_CODE_DEFAULT_PASSWORD
    assert entry["make"] == "Hikvision"
    assert entry["stqc_status"] == "compliant"
    assert entry["stqc_certified"] is True
    assert entry["stqc_certificate_id"] == "STQC-TEST-001"
    assert "password" not in entry
    assert secret not in json.dumps(entry)
    assert_no_secret_leak(entry, [secret])


def test_build_camera_inventory_uses_injected_credentials(tmp_path):
    cams_path = tmp_path / "cams.json"
    cams = [
        {
            "ip": "10.1.1.1",
            "make": "Dahua",
            "model": "NVR4108",
            "firmware_version": "4.0",
            "serial_number": "DH1",
        }
    ]
    cams_path.write_text(json.dumps(cams), encoding="utf-8")
    inventory = build_camera_inventory(
        cams_path=cams_path,
        username="admin",
        password="not-a-default-xyz",
    )
    assert len(inventory) == 1
    assert inventory[0]["ip"] == "10.1.1.1"
    assert inventory[0]["default_password_detected"] is False
    assert "warning_code" not in inventory[0]
    serialized = json.dumps(inventory)
    assert '"password"' not in serialized
    assert "not-a-default-xyz" not in serialized


def test_sync_inventory_metadata_persists_enrichment(tmp_path):
    cams_path = tmp_path / "cams.json"
    cams = [{"ip": "10.2.2.2", "model": "manual", "selected_channels": [1, 2]}]
    cams_path.write_text(json.dumps(cams), encoding="utf-8")

    def fake_fetch(ip, user, password):
        assert ip == "10.2.2.2"
        # Ensure test credentials are not written into cams.json
        return {
            "make": "CP Plus",
            "model": "CP-UNR-4K4082",
            "firmware_version": "1.0.1",
            "serial_number": "CP-SN-1",
        }

    updated = sync_inventory_metadata(
        cams,
        cams_path=cams_path,
        credential_loader=lambda: ("admin", "UniqueStrongPass!99"),
        fetcher=fake_fetch,
        persist=True,
    )
    assert updated[0]["make"] == "CP Plus"
    assert updated[0]["model"] == "CP-UNR-4K4082"
    assert updated[0]["selected_channels"] == [1, 2]
    saved = json.loads(cams_path.read_text(encoding="utf-8"))
    assert saved[0]["firmware_version"] == "1.0.1"
    assert "UniqueStrongPass!99" not in cams_path.read_text(encoding="utf-8")
    assert "password" not in cams_path.read_text(encoding="utf-8")


def test_enrich_without_network_uses_local_fields():
    cam = {
        "ip": "10.3.3.3",
        "manufacturer": "Uniview",
        "model": "IPC2122",
    }
    changed = enrich_camera_entry(cam, username=None, password=None, fetcher=None)
    assert changed is True
    assert cam["make"] == "Uniview"
    assert cam["model"] == "IPC2122"


def test_attach_inventory_is_additive():
    payload = {"total": 1, "active": 1, "streams": [{"stream_name": "a", "status": "ok"}]}
    out = attach_inventory_to_cameras_payload(
        payload,
        inventory=[
            {
                "ip": "10.0.0.9",
                "make": "Axis",
                "default_password_detected": False,
            }
        ],
    )
    assert out["total"] == 1
    assert out["streams"][0]["stream_name"] == "a"
    assert out["inventory"][0]["make"] == "Axis"


def test_heartbeat_includes_inventory_without_secrets(monkeypatch, tmp_path):
    cams_path = tmp_path / "cams.json"
    cams_path.write_text(
        json.dumps(
            [
                {
                    "ip": "192.168.1.20",
                    "make": "Hikvision",
                    "model": "DS-2",
                    "firmware_version": "5.0",
                    "serial_number": "X1",
                    "stqc_status": "pending_review",
                }
            ]
        ),
        encoding="utf-8",
    )
    # Use a unique default-list password so leak detection is unambiguous.
    secret_user = "admin"
    secret_pass = "tlJwpbo6"

    monkeypatch.setattr("agent.ws_client._system_uptime", lambda: 12.0)
    monkeypatch.setattr("agent.ws_client._vpn_info", lambda: {"vpn_status": "connected"})
    monkeypatch.setattr("agent.ws_client._system_metrics", lambda: {"cpu_percent": 1.0})
    monkeypatch.setattr("agent.ws_client._camera_summary", lambda: {"total": 1, "active": 1})
    monkeypatch.setattr("agent.ws_client._camera_streams", lambda: [])
    monkeypatch.setattr(
        "agent.ws_client._camera_inventory",
        lambda: build_camera_inventory(
            cams_path=cams_path,
            username=secret_user,
            password=secret_pass,
        ),
    )

    # Capture logs while building payload
    handler = _MemoryLogHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        payload = build_heartbeat_payload()
    finally:
        root_logger.removeHandler(handler)

    inv = payload["cameras"]["inventory"]
    assert inv[0]["make"] == "Hikvision"
    assert inv[0]["firmware_version"] == "5.0"
    assert inv[0]["serial_number"] == "X1"
    assert inv[0]["default_password_detected"] is True
    assert inv[0]["warning_code"] == WARNING_CODE_DEFAULT_PASSWORD
    assert inv[0]["stqc_status"] == "pending_review"
    assert payload["cameras"]["total"] == 1

    serialized = json.dumps(payload)
    assert secret_pass not in serialized
    assert '"password"' not in serialized
    assert '"username"' not in serialized
    assert_no_secret_leak(payload, [secret_pass])
    for line in handler.records:
        assert secret_pass not in line


def test_default_password_false_omits_warning_code_in_entry():
    entry = build_camera_inventory_entry(
        {"ip": "1.2.3.4", "model": "x"},
        username="deploy",
        password="Unique-Pass-42",
    )
    assert entry["default_password_detected"] is False
    assert "warning_code" not in entry


def test_assert_no_secret_leak_detects_leak():
    with pytest.raises(AssertionError):
        assert_no_secret_leak({"note": "pw=s3cret"}, ["s3cret"])
