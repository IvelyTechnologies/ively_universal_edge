"""
Non-destructive check for known vendor-default camera credentials.

Compares already-configured username/password pairs against a static denylist.
Never probes cameras, never brute-forces, and never returns or logs secrets.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

# Generic warning code reported in inventory / health payloads (no secrets).
WARNING_CODE_DEFAULT_PASSWORD = "WARN_DEFAULT_CAMERA_CREDENTIALS"

# Static list of common vendor default username/password pairs.
# Kept lowercase for case-insensitive username matching; passwords compared exactly
# after stripping (vendor defaults are typically lowercase/numeric literals).
_KNOWN_DEFAULT_CREDENTIAL_PAIRS: tuple[tuple[str, str], ...] = (
    ("admin", ""),
    ("admin", "admin"),
    ("admin", "1234"),
    ("admin", "12345"),
    ("admin", "123456"),
    ("admin", "12345678"),
    ("admin", "1111"),
    ("admin", "4321"),
    ("admin", "666666"),
    ("admin", "888888"),
    ("admin", "password"),
    ("admin", "pass"),
    ("admin", "admin123"),
    ("admin", "admin1234"),
    ("admin", "abcd1234"),
    ("admin", "hik12345"),
    ("admin", "tlJwpbo6"),
    ("admin", "meinsm"),
    ("admin", "fliradmin"),
    ("admin", "jvc"),
    ("admin", "smcadmin"),
    ("admin", "motorola"),
    ("admin", "passw0rd"),
    ("root", "root"),
    ("root", "admin"),
    ("root", "pass"),
    ("root", "password"),
    ("root", "12345"),
    ("root", "ismart12"),
    ("root", "vizxv"),
    ("user", "user"),
    ("user", "password"),
    ("guest", "guest"),
    ("service", "service"),
    ("supervisor", "supervisor"),
    ("onvif", "onvif"),
    ("ubnt", "ubnt"),
    ("operator", "operator"),
)


def known_default_credential_pairs() -> tuple[tuple[str, str], ...]:
    """Return the static denylist (username, password) pairs."""
    return _KNOWN_DEFAULT_CREDENTIAL_PAIRS


def is_default_credential(
    username: Optional[str],
    password: Optional[str],
    *,
    known_pairs: Optional[Iterable[tuple[str, str]]] = None,
) -> bool:
    """
    True when (username, password) matches a known vendor default pattern.

    Matching rules:
    - Username compared case-insensitively after strip
    - Password compared exactly after strip (defaults are literal strings)
    - Missing username or password → False (cannot assert a default)
    """
    if username is None or password is None:
        return False
    user = str(username).strip().lower()
    # Preserve exact password bytes as text; only strip surrounding whitespace.
    pwd = str(password).strip()
    if not user:
        return False
    pairs = known_pairs if known_pairs is not None else _KNOWN_DEFAULT_CREDENTIAL_PAIRS
    for default_user, default_pwd in pairs:
        if user == default_user.strip().lower() and pwd == default_pwd.strip():
            return True
    return False


def check_configured_credentials(
    username: Optional[str],
    password: Optional[str],
    *,
    known_pairs: Optional[Iterable[tuple[str, str]]] = None,
) -> dict[str, Any]:
    """
    Return a safe warning payload for inventory/health reporting.

    Only exposes:
      - default_password_detected: bool
      - warning_code: str | None  (set only when detected)

    Never includes username or password values.
    """
    detected = is_default_credential(username, password, known_pairs=known_pairs)
    result: dict[str, Any] = {"default_password_detected": bool(detected)}
    if detected:
        result["warning_code"] = WARNING_CODE_DEFAULT_PASSWORD
    else:
        result["warning_code"] = None
    return result


def assert_no_secret_leak(payload: Any, secrets: Iterable[str]) -> None:
    """
    Raise AssertionError if any non-empty secret string appears in payload.

    Intended for unit tests; production code should not call this on hot paths.
    """
    import json

    blob = json.dumps(payload, default=str)
    for secret in secrets:
        if not secret:
            continue
        if secret in blob:
            raise AssertionError("secret value leaked into payload")
