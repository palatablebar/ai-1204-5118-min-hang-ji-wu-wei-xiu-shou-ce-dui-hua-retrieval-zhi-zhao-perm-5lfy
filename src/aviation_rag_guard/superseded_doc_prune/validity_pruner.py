"""Query-time validity engine pruning superseded, revoked, draft, and expired bulletins."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any, Mapping

from aviation_rag_guard.bulletin_epoch_index.contracts import BulletinRecord, EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import parse_iso_utc
from aviation_rag_guard.manual_hybrid_fetch.contracts import HybridRetrievalResult
from aviation_rag_guard.query_caliber import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
)
from aviation_rag_guard.superseded_doc_prune.contracts import (
    PrunedCandidateRecord,
    PrunedEvidenceBundle,
    RetainedEvidenceItem,
)


def is_within_effective_window(bulletin: BulletinRecord, as_of_dt: datetime) -> tuple[bool, str]:
    """Check whether as_of_dt lies inside half-open [effective_from, effective_until)."""
    start_dt = parse_iso_utc(bulletin.effective_from)
    if as_of_dt < start_dt:
        return (False, "NOT_YET_EFFECTIVE")
    if bulletin.effective_until is not None:
        end_dt = parse_iso_utc(bulletin.effective_until)
        if as_of_dt >= end_dt:
            return (False, "EXPIRED_EFFECTIVE_WINDOW")
    return (True, "IN_EFFECTIVE_WINDOW")


def resolve_active_replacement(
    bulletin_id: str,
    snapshot: EpochSnapshot,
    as_of_dt: datetime,
) -> str | None:
    """Traverse supersede edges (BFS with cycle guard) to locate the effective replacement AD."""
    by_id = snapshot.by_id()
    queue: deque[str] = deque(snapshot.supersede_map.get(bulletin_id, ()))
    visited: set[str] = {bulletin_id}
    candidates: list[BulletinRecord] = []

    while queue:
        nxt_id = queue.popleft()
        if nxt_id in visited:
            continue
        visited.add(nxt_id)
        rec = by_id.get(nxt_id)
        if rec is None:
            continue
        in_window, _ = is_within_effective_window(rec, as_of_dt)
        if rec.status == "ACTIVE" and in_window:
            candidates.append(rec)
        for deeper in snapshot.supersede_map.get(nxt_id, ()):
            if deeper not in visited:
                queue.append(deeper)

    if not candidates:
        return None
    candidates.sort(key=lambda r: (-r.revision_no, r.bulletin_id))
    return candidates[0].bulletin_id


def check_bulletin_validity(
    bulletin: BulletinRecord,
    snapshot: EpochSnapshot,
    as_of_dt: datetime,
    pruning_policy: Mapping[str, Any] | None = None,
    query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
) -> tuple[bool, str, str | None, str]:
    """Evaluate if a bulletin is eligible to enter synthesis context at as_of_dt.

    Caliber semantics:
      * LIVE_TROUBLESHOOT — any non-ACTIVE (SUPERSEDED / DRAFT / REVOKED) or out-of-window
        bulletin is refused regardless of whether it used to govern in the past.
      * HISTORICAL_AUDIT — a bulletin is recallable solely when it was the governing revision
        inside its own original effective window at ``as_of_dt``. Revisions whose window opens
        strictly after the replay instant (NOT_YET_EFFECTIVE) never leak in, and REVOKED /
        DRAFT records remain sealed.
    """
    policy = pruning_policy or {}
    allow_draft = bool(policy.get("allow_draft", False))
    allow_revoked = bool(policy.get("allow_revoked", False))
    allow_superseded = bool(policy.get("allow_superseded", False))
    strict_window = bool(policy.get("strict_effective_window", True))

    replacement = resolve_active_replacement(bulletin.bulletin_id, snapshot, as_of_dt)
    historical = query_caliber == CALIBER_HISTORICAL_AUDIT

    if bulletin.status == "REVOKED" and not allow_revoked:
        return (
            False,
            "STATUS_REVOKED",
            replacement,
            f"bulletin {bulletin.bulletin_id} was revoked and cannot be cited",
        )

    if bulletin.status == "DRAFT" and not allow_draft:
        return (
            False,
            "STATUS_DRAFT",
            replacement,
            f"bulletin {bulletin.bulletin_id} is still in DRAFT state",
        )

    if historical:
        # Historical replay: sealed revisions may be recalled only inside their original window.
        in_window, window_code = is_within_effective_window(bulletin, as_of_dt)
        if not in_window:
            return (
                False,
                window_code,
                replacement,
                f"bulletin {bulletin.bulletin_id} window [{bulletin.effective_from}, "
                f"{bulletin.effective_until or 'INF'}) excludes replay instant {as_of_dt.isoformat()}",
            )
        if bulletin.status == "SUPERSEDED":
            # Governing version at the replay instant: recallable even though it is sealed today.
            return (True, "HISTORICAL_GOVERNING_REVISION", None, "governing revision inside original window")
        if bulletin.status == "ACTIVE":
            return (True, "HISTORICAL_ACTIVE_WINDOW", None, "active and inside original effective window")
        return (
            False,
            f"STATUS_{bulletin.status}",
            replacement,
            f"bulletin {bulletin.bulletin_id} status {bulletin.status} is not replayable",
        )

    # LIVE_TROUBLESHOOT caliber (default hard interception line).
    if bulletin.status == "SUPERSEDED" and not allow_superseded:
        return (
            False,
            "STATUS_SUPERSEDED",
            replacement,
            f"bulletin {bulletin.bulletin_id} is superseded"
            + (f" by {replacement}" if replacement else ""),
        )

    if replacement is not None and not allow_superseded:
        return (
            False,
            "SUPERSEDED_BY_ACTIVE_REVISION",
            replacement,
            f"bulletin {bulletin.bulletin_id} is superseded at query time by active {replacement}",
        )

    if strict_window:
        in_window, window_code = is_within_effective_window(bulletin, as_of_dt)
        if not in_window:
            return (
                False,
                window_code,
                replacement,
                f"bulletin {bulletin.bulletin_id} window [{bulletin.effective_from}, "
                f"{bulletin.effective_until or 'INF'}) excludes {as_of_dt.isoformat()}",
            )

    return (True, "ACTIVE_EFFECTIVE", None, "active and within effective window")


def collect_obsolete_bulletin_ids(
    snapshot: EpochSnapshot,
    as_of_utc: str,
    pruning_policy: Mapping[str, Any] | None = None,
    query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
) -> tuple[str, ...]:
    """Enumerate all bulletin IDs in snapshot that are invalid/obsolete at as_of_utc."""
    as_of_dt = parse_iso_utc(as_of_utc)
    obsolete: list[str] = []
    for rec in sorted(snapshot.bulletins, key=lambda b: b.bulletin_id):
        valid, _, _, _ = check_bulletin_validity(
            rec, snapshot, as_of_dt, pruning_policy, query_caliber=query_caliber
        )
        if not valid:
            obsolete.append(rec.bulletin_id)
    return tuple(obsolete)


def prune_hybrid_candidates(
    retrieval: HybridRetrievalResult,
    snapshot: EpochSnapshot,
    as_of_utc: str,
    pruning_policy: Mapping[str, Any] | None = None,
    query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
) -> PrunedEvidenceBundle:
    """Filter out all superseded, revoked, draft, and out-of-window retrieved chunks."""
    if retrieval.epoch != snapshot.epoch or retrieval.config_hash != snapshot.config_hash:
        raise ValueError(
            f"Stale retrieval epoch/config_hash ({retrieval.epoch}/{retrieval.config_hash[:8]}) "
            f"vs WAL snapshot ({snapshot.epoch}/{snapshot.config_hash[:8]})"
        )

    as_of_dt = parse_iso_utc(as_of_utc)
    by_id = snapshot.by_id()
    historical = query_caliber == CALIBER_HISTORICAL_AUDIT

    preliminary_retained: list[RetainedEvidenceItem] = []
    pruned: list[PrunedCandidateRecord] = []
    replacement_map: dict[str, str] = {}

    for hit in retrieval.hits:
        rec = by_id.get(hit.doc_id)
        if rec is None:
            pruned.append(
                PrunedCandidateRecord(
                    doc_id=hit.doc_id,
                    chunk_id=hit.chunk_id,
                    doc_family="UNKNOWN",
                    revision_no=0,
                    status="MISSING",
                    prune_reason="MISSING_FROM_EPOCH_SNAPSHOT",
                    replacement_bulletin_id=None,
                    detail=f"doc_id {hit.doc_id} does not exist in epoch {snapshot.epoch}",
                )
            )
            continue

        valid, verdict, replacement, detail = check_bulletin_validity(
            rec, snapshot, as_of_dt, pruning_policy, query_caliber=query_caliber
        )
        if valid:
            preliminary_retained.append(
                RetainedEvidenceItem(hit=hit, bulletin=rec, validity_verdict=verdict)
            )
        else:
            if replacement:
                replacement_map[rec.bulletin_id] = replacement
            pruned.append(
                PrunedCandidateRecord(
                    doc_id=rec.bulletin_id,
                    chunk_id=hit.chunk_id,
                    doc_family=rec.doc_family,
                    revision_no=rec.revision_no,
                    status=rec.status,
                    prune_reason=verdict,
                    replacement_bulletin_id=replacement,
                    detail=detail,
                )
            )

    final_retained: list[RetainedEvidenceItem] = []
    if historical:
        # Historical replay trusts the original effective window as the sole governing-version
        # selector. Window overlap is rejected at commit time, so at most one revision per family
        # is inside its window at any replay instant; cross-revision downgrade is intentionally
        # disabled to avoid evicting the then-governing sealed revision.
        final_retained = preliminary_retained
    else:
        # LIVE caliber secondary safety guard: within any doc_family retain only the highest
        # active revision_no so a superseded lower revision can never reach synthesis.
        max_rev_by_family: dict[str, int] = {}
        best_id_by_family: dict[str, str] = {}
        for item in preliminary_retained:
            fam = item.bulletin.doc_family
            if fam not in max_rev_by_family or item.bulletin.revision_no > max_rev_by_family[fam]:
                max_rev_by_family[fam] = item.bulletin.revision_no
                best_id_by_family[fam] = item.bulletin.bulletin_id

        for item in preliminary_retained:
            fam = item.bulletin.doc_family
            if item.bulletin.revision_no < max_rev_by_family[fam]:
                rep_id = best_id_by_family[fam]
                replacement_map[item.bulletin.bulletin_id] = rep_id
                pruned.append(
                    PrunedCandidateRecord(
                        doc_id=item.bulletin.bulletin_id,
                        chunk_id=item.hit.chunk_id,
                        doc_family=fam,
                        revision_no=item.bulletin.revision_no,
                        status=item.bulletin.status,
                        prune_reason="LOWER_REVISION_IN_FAMILY",
                        replacement_bulletin_id=rep_id,
                        detail=f"dropped revision {item.bulletin.revision_no} in favor of {rep_id}",
                    )
                )
            else:
                final_retained.append(item)

    obsolete_ids = tuple(sorted({rec.doc_id for rec in pruned}))
    conserved = (len(final_retained) + len(pruned)) == len(retrieval.hits)

    return PrunedEvidenceBundle(
        mechanic_id=retrieval.mechanic_id,
        as_of_utc=as_of_utc,
        epoch=snapshot.epoch,
        acl_edition=snapshot.acl_edition,
        config_hash=snapshot.config_hash,
        input_count=len(retrieval.hits),
        retained=tuple(final_retained),
        pruned=tuple(pruned),
        superseded_doc_ids=obsolete_ids,
        active_replacement_map=replacement_map,
        accounting_conserved=conserved,
        query_caliber=query_caliber,
    )
