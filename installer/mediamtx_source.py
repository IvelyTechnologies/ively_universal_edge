"""
Resolve MediaMTX install source for online and offline installs.

Used by unit tests and can be imported by tooling. The bash installer
(`base_install.sh`) implements the same precedence with env vars:

  1. Existing executable at IVELY_MEDIAMTX_DIR/mediamtx (reuse)
  2. IVELY_MEDIAMTX_BIN — local executable to copy
  3. IVELY_MEDIAMTX_TGZ / IVELY_MEDIAMTX_ARCHIVE — local .tar.gz
  4. Bundled installer/vendor/mediamtx_*.tar.gz (newest match)
  5. Network download (unless IVELY_MEDIAMTX_OFFLINE / IVELY_OFFLINE_INSTALL)
"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class MediaMTXSource:
    kind: str  # "existing" | "binary" | "archive" | "download" | "missing"
    path: Optional[str] = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.kind in ("existing", "binary", "archive", "download")


def _truthy(value: Optional[str]) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on", "offline"}


def _first_existing_file(paths: list[str]) -> Optional[str]:
    for path in paths:
        if path and Path(path).is_file():
            return path
    return None


def find_bundled_archive(vendor_dir: str | Path) -> Optional[str]:
    pattern = str(Path(vendor_dir) / "mediamtx_*.tar.gz")
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


def resolve_mediamtx_source(
    *,
    mediamtx_dir: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    vendor_dir: Optional[str] = None,
    allow_download: Optional[bool] = None,
) -> MediaMTXSource:
    """
    Decide how MediaMTX should be obtained.

    ``allow_download`` defaults to False when offline env flags are set.
    """
    environ = env if env is not None else os.environ
    install_dir = mediamtx_dir or environ.get("IVELY_MEDIAMTX_DIR", "/opt/ively/mediamtx")
    existing = Path(install_dir) / "mediamtx"
    if existing.is_file() and os.access(existing, os.X_OK):
        return MediaMTXSource(
            kind="existing",
            path=str(existing),
            message=f"Reusing existing MediaMTX at {existing}",
        )

    offline = _truthy(environ.get("IVELY_MEDIAMTX_OFFLINE")) or _truthy(
        environ.get("IVELY_OFFLINE_INSTALL")
    )
    if allow_download is None:
        allow_download = not offline

    bin_path = (environ.get("IVELY_MEDIAMTX_BIN") or "").strip()
    if bin_path:
        if Path(bin_path).is_file():
            return MediaMTXSource(
                kind="binary",
                path=bin_path,
                message=f"Using local MediaMTX binary from IVELY_MEDIAMTX_BIN={bin_path}",
            )
        return MediaMTXSource(
            kind="missing",
            path=bin_path,
            message=f"IVELY_MEDIAMTX_BIN is set but not a file: {bin_path}",
        )

    archive_candidates = [
        (environ.get("IVELY_MEDIAMTX_TGZ") or "").strip(),
        (environ.get("IVELY_MEDIAMTX_ARCHIVE") or "").strip(),
    ]
    archive = _first_existing_file(archive_candidates)
    if archive:
        return MediaMTXSource(
            kind="archive",
            path=archive,
            message=f"Using local MediaMTX archive {archive}",
        )
    for missing in archive_candidates:
        if missing:
            return MediaMTXSource(
                kind="missing",
                path=missing,
                message=f"Local MediaMTX archive not found: {missing}",
            )

    if vendor_dir is None:
        vendor_dir = str(Path(__file__).resolve().parent / "vendor")
    bundled = find_bundled_archive(vendor_dir)
    if bundled:
        return MediaMTXSource(
            kind="archive",
            path=bundled,
            message=f"Using bundled MediaMTX archive {bundled}",
        )

    if allow_download:
        return MediaMTXSource(
            kind="download",
            path=None,
            message="Will download MediaMTX from GitHub releases",
        )

    return MediaMTXSource(
        kind="missing",
        path=None,
        message=(
            "MediaMTX offline install requested but no local binary/archive found. "
            "Set IVELY_MEDIAMTX_BIN, IVELY_MEDIAMTX_TGZ, or place "
            "installer/vendor/mediamtx_*.tar.gz"
        ),
    )
