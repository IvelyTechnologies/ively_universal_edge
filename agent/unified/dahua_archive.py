"""Internal Dahua recording search. This module does not expose a playback API."""

from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from requests.auth import HTTPDigestAuth

from agent.unified.archive import ArchiveSearchError
from agent.unified.credentials import load_credential


def _fields(text):
    result = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            result[key.strip()] = value.strip()
    return result


def search_dahua_recordings(source, start_time, end_time, max_results=32):
    """Search a configured recorder; timestamps must carry an explicit offset.

    The recorder's configured time zone is required because Dahua's search API
    uses local wall-clock times. Returned metadata contains no recorder paths.
    """
    try:
        start = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("timezone required")
        if not 0 < (end.timestamp() - start.timestamp()) <= 86400:
            raise ValueError("invalid range")
        config = source["dvr"]
        zone = ZoneInfo(config["archive_timezone"])
        channel = int(config["channel"])
        count = max(1, min(int(max_results), 64))
        if channel < 1:
            raise ValueError("invalid channel")
    except (KeyError, TypeError, ValueError, AttributeError, ZoneInfoNotFoundError) as exc:
        raise ArchiveSearchError("invalid recorder configuration or archive time range") from exc

    username, password = load_credential(config["credential_id"])
    url = f"http://{config['host']}/cgi-bin/mediaFileFind.cgi"
    session = requests.Session()
    session.trust_env = False
    session.auth = HTTPDigestAuth(username, password)
    object_id = None

    def request(params):
        # Some Dahua recorders require %20 in search timestamps.
        if params.get("action") == "findFile":
            params = urlencode(params, quote_via=quote)
        response = session.get(url, params=params, timeout=20)
        response.raise_for_status()
        return _fields(response.text)

    try:
        created = request({"action": "factory.create"})
        object_id = created.get("result")
        if not object_id or not object_id.isdecimal():
            raise ArchiveSearchError("recorder did not create an archive search")
        request({
            "action": "findFile",
            "object": object_id,
            "condition.Channel": channel,
            "condition.StartTime": start.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S"),
            "condition.EndTime": end.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S"),
        })
        fields = request({"action": "findNextFile", "object": object_id, "count": count})
        try:
            found = int(fields["found"])
            if not 0 <= found <= count:
                raise ValueError("invalid result count")
            results = []
            for index in range(found):
                prefix = f"items[{index}]."
                start_value = datetime.strptime(
                    fields[prefix + "StartTime"], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=zone)
                end_value = datetime.strptime(
                    fields[prefix + "EndTime"], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=zone)
                clip_start, clip_end = start_value.timestamp(), end_value.timestamp()
                if clip_end <= clip_start:
                    raise ValueError("invalid recording duration")
                if clip_end <= start.timestamp() or clip_start >= end.timestamp():
                    continue
                results.append({
                    "start_time": start_value.isoformat(),
                    "end_time": end_value.isoformat(),
                })
            if found and not results:
                raise ArchiveSearchError(
                    "recorder returned only clips outside the requested range; verify recorder clock and timezone"
                )
            return results
        except (KeyError, ValueError) as exc:
            raise ArchiveSearchError("recorder returned an invalid archive response") from exc
    except requests.RequestException as exc:
        raise ArchiveSearchError("recorder archive request failed") from exc
    finally:
        if object_id and object_id.isdecimal():
            for action in ("close", "destroy"):
                try:
                    request({"action": action, "object": object_id})
                except requests.RequestException:
                    pass
        session.close()
