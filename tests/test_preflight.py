from agent.preflight import (
    CheckResult,
    check_binary,
    check_cloud_url,
    check_disk_space,
    check_network,
    run_preflight,
)


def test_check_network_pass(monkeypatch):
    monkeypatch.setattr(
        "agent.preflight.check_basic_network",
        lambda timeout=3.0: (True, "Outbound TCP connectivity OK"),
    )
    result = check_network()
    assert result.status == "pass"


def test_check_network_fail(monkeypatch):
    monkeypatch.setattr(
        "agent.preflight.check_basic_network",
        lambda timeout=3.0: (False, "Network connectivity check failed: timeout"),
    )
    result = check_network()
    assert result.status == "fail"


def test_check_cloud_url_invalid():
    result = check_cloud_url("ftp://bad.example")
    assert result.status == "fail"
    assert "scheme" in result.message.lower() or "http" in result.message.lower()


def test_check_cloud_url_unreachable_can_warn(monkeypatch):
    monkeypatch.setattr(
        "agent.preflight.check_cloud_url_reachable",
        lambda cloud, timeout=5.0: type(
            "R",
            (),
            {"ok": False, "url": "https://cloud.ively.ai/", "status_code": None, "error": "down"},
        )(),
    )
    warn = check_cloud_url("https://cloud.ively.ai", require_reachable=False)
    fail = check_cloud_url("https://cloud.ively.ai", require_reachable=True)
    assert warn.status == "warn"
    assert fail.status == "fail"


def test_check_binary_finds_executable(tmp_path, monkeypatch):
    binary = tmp_path / "wg"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr("agent.preflight.shutil.which", lambda _: None)
    result = check_binary("wireguard", (str(binary),), required=True)
    assert result.status == "pass"
    assert result.details["path"] == str(binary)


def test_check_binary_missing_warns_when_optional(monkeypatch):
    monkeypatch.setattr("agent.preflight.shutil.which", lambda _: None)
    result = check_binary("wireguard", ("/no/such/wg",), required=False)
    assert result.status == "warn"


def test_disk_space_thresholds(monkeypatch):
    monkeypatch.setattr("agent.preflight._disk_free_gb", lambda path="/": 1.0)
    assert check_disk_space(min_free_gb=2.0).status == "fail"

    monkeypatch.setattr("agent.preflight._disk_free_gb", lambda path="/": 3.0)
    assert check_disk_space(min_free_gb=2.0, warn_free_gb=5.0).status == "warn"

    monkeypatch.setattr("agent.preflight._disk_free_gb", lambda path="/": 20.0)
    assert check_disk_space(min_free_gb=2.0, warn_free_gb=5.0).status == "pass"


def test_run_preflight_overall_status(monkeypatch):
    monkeypatch.setattr(
        "agent.preflight.check_network",
        lambda timeout=3.0: CheckResult("network", "pass", "ok"),
    )
    monkeypatch.setattr(
        "agent.preflight.check_wireguard",
        lambda required=False: CheckResult("wireguard", "warn", "missing"),
    )
    monkeypatch.setattr(
        "agent.preflight.check_mediamtx",
        lambda required=True: CheckResult("mediamtx", "pass", "ok"),
    )
    monkeypatch.setattr(
        "agent.preflight.check_disk_space",
        lambda path="/", min_free_gb=2.0, warn_free_gb=5.0: CheckResult(
            "disk_space", "pass", "ok"
        ),
    )
    monkeypatch.setattr(
        "agent.preflight.check_cloud_url",
        lambda cloud_url, timeout=5.0, require_reachable=True: CheckResult(
            "cloud_url", "pass", "ok"
        ),
    )

    report = run_preflight(cloud_url="https://cloud.ively.ai")
    assert report["ok"] is True
    assert report["status"] == "warn"
    names = [c["name"] for c in report["checks"]]
    assert names == ["network", "cloud_url", "wireguard", "mediamtx", "disk_space"]
