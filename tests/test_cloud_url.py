import pytest
import requests

from agent.cloud_url import (
    CloudURLError,
    check_cloud_url_reachable,
    parse_and_validate_cloud_url,
)


@pytest.mark.parametrize(
    "raw,scheme,host,port",
    [
        ("https://cloud.ively.ai", "https", "cloud.ively.ai", None),
        ("http://api.example.com:8443/path", "http", "api.example.com", 8443),
        ("209.74.93.16", "https", "209.74.93.16", None),
        ("cloud.ively.ai:443", "https", "cloud.ively.ai", 443),
        ("https://192.168.1.10", "https", "192.168.1.10", None),
    ],
)
def test_parse_accepts_valid_urls(raw, scheme, host, port):
    parsed = parse_and_validate_cloud_url(raw)
    assert parsed.scheme == scheme
    assert parsed.host == host
    assert parsed.port == port
    assert parsed.host_header == (f"{host}:{port}" if port else host)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://cloud.ively.ai",
        "javascript:alert(1)",
        "https://",
        "http:///nohost",
        "://missing-scheme-host",
        "bad host.com",
        "cloud.ively.ai/with/path",
        "not_a_valid_host!!!",
    ],
)
def test_parse_rejects_invalid_urls(raw):
    with pytest.raises(CloudURLError):
        parse_and_validate_cloud_url(raw)


def test_reachability_treats_http_error_as_reachable(monkeypatch):
    class FakeResponse:
        status_code = 404

    class FakeSession:
        def get(self, url, timeout=None, allow_redirects=True):
            assert url.startswith("https://cloud.ively.ai")
            return FakeResponse()

    result = check_cloud_url_reachable(
        "https://cloud.ively.ai",
        timeout=1,
        session=FakeSession(),
    )
    assert result.ok is True
    assert result.status_code == 404


def test_reachability_fails_on_connection_error(monkeypatch):
    class FakeSession:
        def get(self, url, timeout=None, allow_redirects=True):
            raise requests.ConnectionError("down")

    result = check_cloud_url_reachable(
        "https://cloud.ively.ai",
        timeout=1,
        session=FakeSession(),
    )
    assert result.ok is False
    assert "down" in (result.error or "")


def test_bare_ip_defaults_to_https_for_probe():
    parsed = parse_and_validate_cloud_url("10.0.0.5")
    assert parsed.scheme == "https"
    assert parsed.base_url == "https://10.0.0.5"
