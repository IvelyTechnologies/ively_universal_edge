from urllib.parse import parse_qsl

import pytest
import requests

from agent.unified.archive import ArchiveSearchError
from agent.unified.dahua_archive import search_dahua_recordings


class Response:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class Session:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self.closed = False

    def get(self, url, params, timeout):
        self.calls.append(params)
        if isinstance(params, str):
            params = dict(parse_qsl(params))
        action = params["action"]
        if action == "factory.create":
            return Response("result=42\n")
        if action == "findNextFile":
            if self.fail:
                raise requests.ConnectionError("offline")
            return Response("found=1\nitems[0].StartTime=2026-12-09 10:00:00\n"
                            "items[0].EndTime=2026-12-09 10:30:00\n"
                            "items[0].FilePath=/private/video.dav\n")
        return Response("OK\n")

    def close(self):
        self.closed = True


def source():
    return {"dvr": {"host": "192.0.2.1", "channel": 2,
                    "credential_id": "test", "archive_timezone": "UTC"}}


@pytest.mark.parametrize("fail", [False, True])
def test_search_cleans_up_and_does_not_return_private_paths(monkeypatch, fail):
    session = Session(fail)
    monkeypatch.setattr("agent.unified.dahua_archive.requests.Session", lambda: session)
    monkeypatch.setattr("agent.unified.dahua_archive.load_credential", lambda _: ("user", "password"))
    if fail:
        with pytest.raises(ArchiveSearchError):
            search_dahua_recordings(source(), "2026-12-09T10:00:00Z", "2026-12-09T11:00:00Z")
    else:
        results = search_dahua_recordings(source(), "2026-12-09T10:00:00Z", "2026-12-09T11:00:00Z")
        assert results == [{"start_time": "2026-12-09T10:00:00+00:00", "end_time": "2026-12-09T10:30:00+00:00"}]
        assert dict(parse_qsl(session.calls[1]))["condition.Channel"] == "2"
        assert "condition.StartTime=2026-12-09%2010%3A00%3A00" in session.calls[1]
        assert "condition.EndTime=2026-12-09%2011%3A00%3A00" in session.calls[1]
    assert [call["action"] for call in session.calls[-2:]] == ["close", "destroy"]
    assert session.closed


def test_rejects_naive_times_without_contacting_recorder():
    with pytest.raises(ArchiveSearchError):
        search_dahua_recordings(source(), "2026-12-09T10:00:00", "2026-12-09T11:00:00")


def test_search_reports_out_of_range_recorder_results(monkeypatch):
    session = Session()
    monkeypatch.setattr("agent.unified.dahua_archive.requests.Session", lambda: session)
    monkeypatch.setattr("agent.unified.dahua_archive.load_credential", lambda _: ("user", "password"))

    with pytest.raises(ArchiveSearchError, match="outside the requested range"):
        search_dahua_recordings(source(), "2026-12-09T11:00:00Z", "2026-12-09T12:00:00Z")

    assert session.closed
