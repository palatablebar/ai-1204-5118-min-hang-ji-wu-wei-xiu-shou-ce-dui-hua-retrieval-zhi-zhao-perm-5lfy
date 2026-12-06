"""Unit tests for M0 query_caliber (dual-caliber guard and idempotency key derivation)."""

from __future__ import annotations

import unittest

from aviation_rag_guard.query_caliber import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
    QueryCaliberError,
    build_idempotency_key,
    describe_caliber_policy,
    resolve_query_instant,
    validate_caliber_request,
)


class TestQueryCaliberGuard(unittest.TestCase):
    NOW = "2026-12-06T08:00:00Z"

    def test_live_caliber_is_pinned_to_wall_clock_and_ignores_explicit_instant(self) -> None:
        resolved = validate_caliber_request(
            CALIBER_LIVE_TROUBLESHOOT, explicit_as_of_utc=None, now_utc=self.NOW
        )
        self.assertEqual(resolved, self.NOW)

    def test_live_caliber_rejects_explicit_historical_as_of(self) -> None:
        with self.assertRaises(QueryCaliberError) as ctx:
            validate_caliber_request(
                CALIBER_LIVE_TROUBLESHOOT,
                explicit_as_of_utc="2026-05-01T00:00:00Z",
                now_utc=self.NOW,
            )
        self.assertEqual(ctx.exception.code, "HISTORICAL_BYPASS_FORBIDDEN")

    def test_historical_caliber_requires_explicit_as_of(self) -> None:
        with self.assertRaises(QueryCaliberError) as ctx:
            validate_caliber_request(
                CALIBER_HISTORICAL_AUDIT, explicit_as_of_utc=None, now_utc=self.NOW
            )
        self.assertEqual(ctx.exception.code, "HISTORICAL_AS_OF_REQUIRED")

    def test_historical_caliber_rejects_future_instant(self) -> None:
        with self.assertRaises(QueryCaliberError) as ctx:
            validate_caliber_request(
                CALIBER_HISTORICAL_AUDIT,
                explicit_as_of_utc="2027-01-01T00:00:00Z",
                now_utc=self.NOW,
            )
        self.assertEqual(ctx.exception.code, "FUTURE_REPLAY_INSTANT_FORBIDDEN")

    def test_historical_caliber_accepts_past_instant_unchanged(self) -> None:
        resolved = validate_caliber_request(
            CALIBER_HISTORICAL_AUDIT,
            explicit_as_of_utc="2026-05-20T09:00:00Z",
            now_utc=self.NOW,
        )
        self.assertEqual(resolved, "2026-05-20T09:00:00Z")

    def test_invalid_caliber_string_rejected(self) -> None:
        with self.assertRaises(QueryCaliberError) as ctx:
            validate_caliber_request("TIME_TRAVEL", None, now_utc=self.NOW)
        self.assertEqual(ctx.exception.code, "INVALID_QUERY_CALIBER")

    def test_resolve_query_instant_reports_explicit_flag_and_clock_anchor(self) -> None:
        resolved, anchor, explicit = resolve_query_instant(
            CALIBER_HISTORICAL_AUDIT,
            "2026-05-20T09:00:00Z",
            clock=lambda: self.NOW,
        )
        self.assertEqual(resolved, "2026-05-20T09:00:00Z")
        self.assertEqual(anchor, self.NOW)
        self.assertTrue(explicit)

        resolved_live, _, explicit_live = resolve_query_instant(
            CALIBER_LIVE_TROUBLESHOOT, None, clock=lambda: self.NOW
        )
        self.assertEqual(resolved_live, self.NOW)
        self.assertFalse(explicit_live)

    def test_idempotency_key_is_deterministic_for_identical_logical_request(self) -> None:
        common = dict(
            caliber=CALIBER_HISTORICAL_AUDIT,
            mechanic_id="MECH-A320-01",
            session_id="SESS-R1",
            as_of_utc="2026-05-20T09:00:00Z",
            query_rewritten="A320 ATA 29-11-00 PTU",
            epoch=7,
            config_hash="hash-abc",
        )
        key_a = build_idempotency_key(**common)
        key_b = build_idempotency_key(**common)
        self.assertEqual(key_a, key_b)
        self.assertTrue(key_a.startswith("IDEM-"))

    def test_idempotency_key_changes_when_any_dimension_changes(self) -> None:
        base = dict(
            caliber=CALIBER_HISTORICAL_AUDIT,
            mechanic_id="MECH-A320-01",
            session_id="SESS-R1",
            as_of_utc="2026-05-20T09:00:00Z",
            query_rewritten="A320 ATA 29-11-00 PTU",
            epoch=7,
            config_hash="hash-abc",
        )
        baseline = build_idempotency_key(**base)
        self.assertNotEqual(
            baseline, build_idempotency_key(**{**base, "as_of_utc": "2026-05-21T09:00:00Z"})
        )
        self.assertNotEqual(baseline, build_idempotency_key(**{**base, "epoch": 8}))
        self.assertNotEqual(
            baseline,
            build_idempotency_key(**{**base, "caliber": CALIBER_LIVE_TROUBLESHOOT}),
        )

    def test_client_supplied_idempotency_key_is_namespaced_and_stable(self) -> None:
        key_a = build_idempotency_key(
            caliber=CALIBER_HISTORICAL_AUDIT,
            mechanic_id="M1",
            session_id="S1",
            as_of_utc="2026-05-20T09:00:00Z",
            query_rewritten="q",
            epoch=1,
            config_hash="h",
            client_key="client-ticket-42",
        )
        key_b = build_idempotency_key(
            caliber=CALIBER_HISTORICAL_AUDIT,
            mechanic_id="M2",
            session_id="S2",
            as_of_utc="2026-01-01T00:00:00Z",
            query_rewritten="different",
            epoch=9,
            config_hash="h2",
            client_key="client-ticket-42",
        )
        self.assertEqual(key_a, key_b)

    def test_caliber_policy_descriptions_are_mutually_exclusive(self) -> None:
        live = describe_caliber_policy(CALIBER_LIVE_TROUBLESHOOT)
        historical = describe_caliber_policy(CALIBER_HISTORICAL_AUDIT)
        self.assertTrue(live["clock_pinned"])
        self.assertFalse(live["explicit_as_of_allowed"])
        self.assertTrue(live["superseded_always_refused"])
        self.assertFalse(historical["clock_pinned"])
        self.assertTrue(historical["explicit_as_of_required"])
        self.assertFalse(historical["future_revision_leak_allowed"])


if __name__ == "__main__":
    unittest.main()
