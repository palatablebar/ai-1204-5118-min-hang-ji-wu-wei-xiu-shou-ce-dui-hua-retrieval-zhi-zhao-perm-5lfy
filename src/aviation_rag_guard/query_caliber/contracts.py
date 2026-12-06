"""Public contracts and exceptions for the dual query-caliber guard (M0)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CALIBER_LIVE_TROUBLESHOOT = "LIVE_TROUBLESHOOT"
CALIBER_HISTORICAL_AUDIT = "HISTORICAL_AUDIT"
VALID_QUERY_CALIBERS: tuple[str, ...] = (
    CALIBER_LIVE_TROUBLESHOOT,
    CALIBER_HISTORICAL_AUDIT,
)


class QueryCaliberError(ValueError):
    """Raised when a query-caliber / query-instant combination violates the guard rails."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class CaliberResolution:
    """Resolved query caliber and the single authoritative query instant it is bound to."""

    caliber: str
    as_of_utc: str
    clock_anchor: str
    explicit_as_of: bool
    idempotency_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "caliber": self.caliber,
            "as_of_utc": self.as_of_utc,
            "clock_anchor": self.clock_anchor,
            "explicit_as_of": self.explicit_as_of,
            "idempotency_key": self.idempotency_key,
        }
