"""Edge pre-flight readiness checks for installers and provisioning UI."""

from __future__ import annotations

import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from agent.cloud_url import (
    CloudURLError,
    check_basic_network,
    check_cloud_url_reachable,
    parse_and_validate_cloud_url,
)

Status = str  # "pass" | "warn" | "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    message: str
    details: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if data.get("details") is None:
            data.pop("details", None)
        return data


def _disk_free_gb(path: str = "/") -> float:
    try:
        usage = shutil.disk_usage(path)
        return usage.free / (1024**3)
    except OSError:
        try:
            stat = os.statvfs(path)
            return (stat.f_bavail * stat.f_frsize) / (1024**3)
        except (AttributeError, OSError):
            return 0.0


def check_network(*, timeout: float = 3.0) -> CheckResult:
    ok, message = check_basic_network(timeout=timeout)
    return CheckResult(
        name="network",
        status="pass" if ok else "fail",
        message=message,
    )


def check_cloud_url(
    cloud_url: str,
    *,
    timeout: float = 5.0,
    require_reachable: bool = True,
) -> CheckResult:
    try:
        parsed = parse_and_validate_cloud_url(cloud_url)
    except CloudURLError as exc:
        return CheckResult(
            name="cloud_url",
            status="fail",
            message=str(exc),
            details={"raw": cloud_url},
        )

    reach = check_cloud_url_reachable(parsed, timeout=timeout)
    details = {
        "scheme": parsed.scheme,
        "host": parsed.host_header,
        "probe_url": reach.url,
        "status_code": reach.status_code,
    }
    if reach.ok:
        return CheckResult(
            name="cloud_url",
            status="pass",
            message=f"Cloud reachable at {reach.url} (HTTP {reach.status_code})",
            details=details,
        )
    status: Status = "fail" if require_reachable else "warn"
    return CheckResult(
        name="cloud_url",
        status=status,
        message=f"Cloud URL valid but unreachable: {reach.error}",
        details={**details, "error": reach.error},
    )


def check_binary(
    name: str,
    candidates: Iterable[str],
    *,
    required: bool = True,
) -> CheckResult:
    found: Optional[str] = None
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            found = str(path)
            break
        which = shutil.which(candidate)
        if which:
            found = which
            break

    if found:
        return CheckResult(
            name=name,
            status="pass",
            message=f"{name} available at {found}",
            details={"path": found},
        )
    status: Status = "fail" if required else "warn"
    return CheckResult(
        name=name,
        status=status,
        message=f"{name} binary not found",
        details={"searched": list(candidates)},
    )


def check_wireguard(*, required: bool = False) -> CheckResult:
    return check_binary(
        "wireguard",
        ("wg", "wg-quick", "/usr/bin/wg", "/usr/bin/wg-quick"),
        required=required,
    )


def check_mediamtx(*, required: bool = True) -> CheckResult:
    mediamtx_dir = os.environ.get("IVELY_MEDIAMTX_DIR", "/opt/ively/mediamtx")
    return check_binary(
        "mediamtx",
        (
            os.path.join(mediamtx_dir, "mediamtx"),
            "mediamtx",
            "/usr/local/bin/mediamtx",
        ),
        required=required,
    )


def check_disk_space(
    path: str = "/",
    *,
    min_free_gb: float = 2.0,
    warn_free_gb: float = 5.0,
) -> CheckResult:
    free = _disk_free_gb(path)
    details = {"path": path, "free_gb": round(free, 2), "min_free_gb": min_free_gb}
    if free < min_free_gb:
        return CheckResult(
            name="disk_space",
            status="fail",
            message=f"Only {free:.2f} GiB free on {path} (need >= {min_free_gb:g} GiB)",
            details=details,
        )
    if free < warn_free_gb:
        return CheckResult(
            name="disk_space",
            status="warn",
            message=f"{free:.2f} GiB free on {path} (recommended >= {warn_free_gb:g} GiB)",
            details=details,
        )
    return CheckResult(
        name="disk_space",
        status="pass",
        message=f"{free:.2f} GiB free on {path}",
        details=details,
    )


def run_preflight(
    *,
    cloud_url: Optional[str] = None,
    require_cloud_reachable: bool = True,
    require_wireguard: bool = False,
    require_mediamtx: bool = True,
    min_disk_gb: float = 2.0,
    network_timeout: float = 3.0,
    cloud_timeout: float = 5.0,
    disk_path: str = "/",
) -> dict[str, Any]:
    """
    Run readiness checks and return a structured report.

    Overall status is the worst individual status: fail > warn > pass.
    """
    checks: list[CheckResult] = [
        check_network(timeout=network_timeout),
        check_wireguard(required=require_wireguard),
        check_mediamtx(required=require_mediamtx),
        check_disk_space(disk_path, min_free_gb=min_disk_gb),
    ]
    if cloud_url is not None and str(cloud_url).strip():
        checks.insert(
            1,
            check_cloud_url(
                str(cloud_url),
                timeout=cloud_timeout,
                require_reachable=require_cloud_reachable,
            ),
        )

    rank = {"pass": 0, "warn": 1, "fail": 2}
    overall = "pass"
    for result in checks:
        if rank.get(result.status, 2) > rank[overall]:
            overall = result.status

    return {
        "ok": overall != "fail",
        "status": overall,
        "checks": [c.to_dict() for c in checks],
    }


def preflight_as_json(
    report: dict[str, Any],
    *,
    dumps: Callable[..., str] | None = None,
) -> str:
    import json

    serializer = dumps or (lambda obj: json.dumps(obj, indent=2, sort_keys=True))
    return serializer(report)
