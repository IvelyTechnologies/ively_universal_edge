from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.unified import archive_api


def test_archive_requires_token_before_source_lookup(monkeypatch):
    app = FastAPI()
    app.include_router(archive_api.router)
    client = TestClient(app)
    monkeypatch.setenv("IVELY_ARCHIVE_TOKEN", "test-token")

    def unexpected_lookup():
        raise AssertionError("Unauthorized request looked up a recorder")

    monkeypatch.setattr(archive_api, "load_config", unexpected_lookup)
    assert client.post("/archive/dahua/search", json={
        "path": "camera",
        "start_time": "2026-12-10T03:56:00Z",
        "end_time": "2026-12-10T03:57:00Z",
    }).status_code == 401


def test_playback_uses_recorder_local_time_and_configured_channel(monkeypatch):
    monkeypatch.setattr(archive_api, "load_credential", lambda _: ("user", "pass"))
    # Fixed offset keeps the fixture independent of OS timezone database.
    from datetime import timezone, timedelta

    monkeypatch.setattr(archive_api, "ZoneInfo", lambda _: timezone(timedelta(hours=5, minutes=30)))
    source = {"dvr": {
        "host": "192.0.2.1", "port": 554, "channel": 3,
        "archive_timezone": "Asia/Kolkata", "credential_id": "test",
    }}
    payload = archive_api.ArchiveRange(
        path="camera", start_time="2026-12-10T03:56:00Z",
        end_time="2026-12-10T03:57:00Z",
    )
    assert parse_qs(urlsplit(archive_api._playback_url(source, payload)).query) == {
        "channel": ["3"],
        "starttime": ["2026_12_10_09_26_00"],
        "endtime": ["2026_12_10_09_27_00"],
    }
