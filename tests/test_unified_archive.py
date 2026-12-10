from xml.etree import ElementTree
from uuid import UUID

import pytest

from agent.unified.archive import ArchiveSearchError, _request_xml, search_recordings


def test_archive_search_request_uses_dvr_track_id_and_utc_times():
    payload = _request_xml(1, "2026-09-28T18:30:00Z", "2026-09-28T19:30:00Z", 99)
    root = ElementTree.fromstring(payload)

    assert root.findtext("trackList/trackID") == "101"
    assert root.findtext("timeSpanList/timeSpan/startTime") == "2026-09-28T18:30:00Z"
    assert root.findtext("maxResults") == "64"


@pytest.mark.parametrize("channel,track", [(1, "101"), (2, "201"), (5, "501"), (12, "1201")])
def test_hikvision_track_follows_channel_number(channel, track):
    root = ElementTree.fromstring(_request_xml(channel, "2026-09-28T18:30:00Z", "2026-09-28T19:30:00Z", 5))
    assert root.findtext("trackList/trackID") == track
    assert UUID(root.findtext("searchID"))


@pytest.mark.parametrize("start,end", [
    ("2026-09-28T19:30:00Z", "2026-09-28T18:30:00Z"),
    ("2026-09-28T00:00:00Z", "2026-09-30T00:00:00Z"),
    ("2026-09-28T00:00:00", "2026-09-28T01:00:00"),
])
def test_invalid_ranges_are_rejected_before_contacting_dvr(start, end):
    with pytest.raises(ArchiveSearchError):
        search_recordings({"type": "dvr"}, start, end)
