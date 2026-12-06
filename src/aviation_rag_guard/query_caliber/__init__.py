"""M0: Dual query-caliber guard separating live troubleshooting from historical audit replay.

Two mutually exclusive calibers are supported:

* ``LIVE_TROUBLESHOOT``  — on-ramp maintenance troubleshooting. The query instant is pinned to
  wall-clock time; superseded / revoked / draft / out-of-window bulletins are always refused and
  an explicit historical ``as_of`` cannot be used to bypass the interception line.
* ``HISTORICAL_AUDIT`` — historical audit replay. An explicit historical ``as_of`` is mandatory;
  only the governing revision inside its original effective window is recalled, and revisions
  that became effective strictly after the replay instant must never leak into the evidence set.
"""

from aviation_rag_guard.query_caliber.caliber import (
    build_idempotency_key,
    describe_caliber_policy,
    is_historical_caliber,
    is_live_caliber,
    resolve_query_instant,
    validate_caliber_request,
)
from aviation_rag_guard.query_caliber.contracts import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
    VALID_QUERY_CALIBERS,
    CaliberResolution,
    QueryCaliberError,
)

__all__ = [
    "CALIBER_LIVE_TROUBLESHOOT",
    "CALIBER_HISTORICAL_AUDIT",
    "VALID_QUERY_CALIBERS",
    "CaliberResolution",
    "QueryCaliberError",
    "build_idempotency_key",
    "describe_caliber_policy",
    "is_historical_caliber",
    "is_live_caliber",
    "resolve_query_instant",
    "validate_caliber_request",
]
