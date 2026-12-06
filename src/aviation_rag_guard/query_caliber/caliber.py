"""Core caliber validation logic for live troubleshooting vs historical audit replay."""

from __future__ import annotations

import hashlib
from typing import Any, Callable

from aviation_rag_guard.core.manual_wal_db import canonical_json_sha256, parse_iso_utc, utc_now_iso
from aviation_rag_guard.query_caliber.contracts import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
    VALID_QUERY_CALIBERS,
    QueryCaliberError,
)

ClockFn = Callable[[], str]


def validate_caliber_request(
    caliber: str,
    explicit_as_of_utc: str | None,
    *,
    now_utc: str | None = None,
) -> str:
    """Validate caliber vs explicit query instant and return the canonical query instant.

    LIVE_TROUBLESHOOT  : query instant is the wall-clock now; an explicit ``as_of`` is rejected
                         so historical points cannot bypass the on-site interception line.
    HISTORICAL_AUDIT   : an explicit historical ``as_of`` is mandatory; future-dated instants
                         (later than wall-clock now) are rejected.
    """
    normalized = str(caliber or "").strip().upper()
    if normalized not in VALID_QUERY_CALIBERS:
        raise QueryCaliberError(
            "INVALID_QUERY_CALIBER",
            f"caliber must be one of {list(VALID_QUERY_CALIBERS)}, got {caliber!r}",
        )

    current_now = now_utc or utc_now_iso()
    now_dt = parse_iso_utc(current_now)

    if normalized == CALIBER_LIVE_TROUBLESHOOT:
        if explicit_as_of_utc is not None and str(explicit_as_of_utc).strip():
            raise QueryCaliberError(
                "HISTORICAL_BYPASS_FORBIDDEN",
                "live troubleshooting caliber is pinned to wall-clock time and rejects explicit "
                f"historical as_of={explicit_as_of_utc!r}; use the historical audit replay entry instead",
            )
        return current_now

    # HISTORICAL_AUDIT
    if explicit_as_of_utc is None or not str(explicit_as_of_utc).strip():
        raise QueryCaliberError(
            "HISTORICAL_AS_OF_REQUIRED",
            "historical audit replay requires an explicit as_of_utc pointing inside the original "
            "validity window of the governing bulletin revision",
        )
    replay_dt = parse_iso_utc(str(explicit_as_of_utc).strip())
    if replay_dt > now_dt:
        raise QueryCaliberError(
            "FUTURE_REPLAY_INSTANT_FORBIDDEN",
            f"historical audit replay instant {explicit_as_of_utc} must not be later than "
            f"wall-clock now {current_now}",
        )
    return str(explicit_as_of_utc).strip()


def resolve_query_instant(
    caliber: str,
    explicit_as_of_utc: str | None = None,
    *,
    clock: ClockFn | None = None,
) -> tuple[str, str, bool]:
    """Return (resolved_as_of_utc, clock_anchor_iso, explicit_flag) for a caliber request."""
    current_now = clock() if clock is not None else utc_now_iso()
    resolved = validate_caliber_request(
        caliber=caliber,
        explicit_as_of_utc=explicit_as_of_utc,
        now_utc=current_now,
    )
    explicit = bool(explicit_as_of_utc and str(explicit_as_of_utc).strip())
    return resolved, current_now, explicit


def build_idempotency_key(
    *,
    caliber: str,
    mechanic_id: str,
    session_id: str,
    as_of_utc: str,
    query_rewritten: str,
    epoch: int,
    config_hash: str,
    client_key: str | None = None,
) -> str:
    """Deterministically derive the ledger idempotency key for one logical QA transaction.

    Re-running the same logical request (same caliber / mechanic / session / query instant /
    rewritten query / WAL fingerprint) yields the same key so replays never occupy a second
    ledger row. A caller-supplied ``client_key`` always wins when provided, but is still
    namespaced by caliber to keep the two calibers from colliding.
    """
    if client_key is not None and str(client_key).strip():
        raw = f"{caliber}|client|{str(client_key).strip()}"
        return f"IDEM-{hashlib.sha256(raw.encode('utf-8')).hexdigest().upper()[:24]}"
    payload = {
        "caliber": caliber,
        "mechanic_id": mechanic_id,
        "session_id": session_id,
        "as_of_utc": as_of_utc,
        "query_rewritten": query_rewritten,
        "epoch": epoch,
        "config_hash": config_hash,
    }
    return f"IDEM-{canonical_json_sha256(payload).upper()[:24]}"


def is_historical_caliber(caliber: str) -> bool:
    """Return True only for the sealed historical audit replay caliber."""
    return str(caliber or "").strip().upper() == CALIBER_HISTORICAL_AUDIT


def is_live_caliber(caliber: str) -> bool:
    """Return True only for the wall-clock-pinned live troubleshooting caliber."""
    return str(caliber or "").strip().upper() == CALIBER_LIVE_TROUBLESHOOT


def describe_caliber_policy(caliber: str) -> dict[str, Any]:
    """Return a machine-readable policy description embedded in audit artifacts."""
    normalized = str(caliber or "").strip().upper()
    if normalized == CALIBER_LIVE_TROUBLESHOOT:
        return {
            "caliber": normalized,
            "clock_pinned": True,
            "explicit_as_of_allowed": False,
            "superseded_always_refused": True,
            "historical_bypass_allowed": False,
            "governing_version_rule": "CURRENTLY_ACTIVE_AT_WALL_CLOCK",
        }
    if normalized == CALIBER_HISTORICAL_AUDIT:
        return {
            "caliber": normalized,
            "clock_pinned": False,
            "explicit_as_of_allowed": True,
            "explicit_as_of_required": True,
            "superseded_recallable_inside_original_window": True,
            "future_revision_leak_allowed": False,
            "governing_version_rule": "GOVERNING_REVISION_INSIDE_ORIGINAL_WINDOW",
        }
    raise QueryCaliberError("INVALID_QUERY_CALIBER", f"unknown caliber {caliber!r}")
