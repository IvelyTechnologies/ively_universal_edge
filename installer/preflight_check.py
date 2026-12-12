#!/usr/bin/env python3
"""CLI entrypoint for edge pre-flight readiness checks.

Usage:
  python3 installer/preflight_check.py [--cloud-url URL] [--json]

Exit codes:
  0 — overall status pass or warn
  1 — overall status fail
  2 — usage / unexpected error
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.preflight import run_preflight  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ively edge pre-flight checks")
    parser.add_argument(
        "--cloud-url",
        default="",
        help="Cloud URL to validate and probe (optional)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON (default)",
    )
    parser.add_argument(
        "--min-disk-gb",
        type=float,
        default=2.0,
        help="Fail when free disk is below this many GiB (default: 2)",
    )
    parser.add_argument(
        "--allow-unreachable-cloud",
        action="store_true",
        help="Treat unreachable-but-valid cloud URL as warn instead of fail",
    )
    parser.add_argument(
        "--require-wireguard",
        action="store_true",
        help="Fail when WireGuard tools are missing (default: warn)",
    )
    parser.add_argument(
        "--optional-mediamtx",
        action="store_true",
        help="Warn instead of fail when MediaMTX binary is missing",
    )
    args = parser.parse_args(argv)

    report = run_preflight(
        cloud_url=args.cloud_url or None,
        require_cloud_reachable=not args.allow_unreachable_cloud,
        require_wireguard=args.require_wireguard,
        require_mediamtx=not args.optional_mediamtx,
        min_disk_gb=args.min_disk_gb,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # pragma: no cover - CLI safety net
        print(json.dumps({"ok": False, "status": "fail", "error": str(exc)}), file=sys.stderr)
        raise SystemExit(2) from exc
