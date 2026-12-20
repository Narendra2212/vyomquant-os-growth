"""Story verification workflow and editorial safety rules.

CRITICAL SAFETY INVARIANT:
- Multiple syndicated copies of the same original report NEVER count as independent confirmation.
- Automated verification NEVER marks a story as ``verified`` solely from publisher repetition.
- Disputed or unverified stories cannot bypass review gates.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from ..auth import audit
from ..db import one, q
from . import clustering, config
from .utils import safe_external_url

VALID_STATUSES = frozenset({
    "unverified",
    "needs_review",
    "corroborated",
    "disputed",
    "verified",
    "archived",
})

_AFFIRMATIVE_RE = re.compile(
    r"\b(?:confirms?|confirmed|approves?|approved|hacked|breached|halts?|halted|launches?|launched|acquires?|acquired)\b",
    re.IGNORECASE,
)
_REFUTATION_RE = re.compile(
    r"\b(?:denies|denied|refutes?|refuted|debunks?|debunked|false|fake|hoax|rumou?r|unconfirmed|not\s+hacked|not\s+approved|no\s+plans|rejects?|rejected|scam\s+alert)\b",
    re.IGNORECASE,
)

#: Official/primary domains favored as stronger evidence.
_PRIMARY_DOMAIN_HINTS = (
    "sec.gov", "cftc.gov", "fiuindia.gov.in", "rbi.org.in", "sebi.gov.in",
    "binance.com", "coinbase.com", "kraken.com", "bybit.com", "okx.com",
    "coincenter.org", "ethereum.org", "bitcoin.org", "blackrock.com",
    "status.", "blog.", "ir.", "investor.",
)


@dataclass(slots=True)
class VerificationCheck:
    recommended_status: str
    confidence_score: float
    independent_publishers: int
    primary_source_present: bool
    has_conflict: bool
    evidence_urls: list[str]
    notes: str


def _is_primary_url(url: str) -> bool:
    u = (url or "").lower()
    return any(hint in u for hint in _PRIMARY_DOMAIN_HINTS)


def evaluate_story(story: dict[str, Any], provenance: list[dict[str, Any]]) -> VerificationCheck:
    """Run deterministic verification checks over a story's article provenance.

    Never returns ``'verified'`` — human editorial review owns final verification.
    """
    independent_pubs: dict[str, float] = {}
    evidence_urls: list[str] = []
    primary_present = False
    has_affirm = False
    has_refute = False

    for art in provenance:
        rel = art.get("publisher_relationship") or "independent"
        pub = (art.get("publisher") or art.get("source_name") or "").strip().lower()
        weight = float(art.get("reliability_weight") or 0.70)
        url = art.get("canonical_url") or ""

        if url and url not in evidence_urls:
            evidence_urls.append(url)
        if art.get("is_primary_source") or _is_primary_url(url):
            primary_present = True
            if url in evidence_urls:
                evidence_urls.remove(url)
                evidence_urls.insert(0, url)

        # Only primary & independent articles count toward independent confirmation!
        if rel in ("primary", "independent") and pub:
            independent_pubs[pub] = max(independent_pubs.get(pub, 0.0), weight)

        title = art.get("title") or ""
        if _AFFIRMATIVE_RE.search(title):
            has_affirm = True
        if _REFUTATION_RE.search(title):
            has_refute = True

    indep_count = len(independent_pubs)
    avg_rel = (sum(independent_pubs.values()) / indep_count) if indep_count else 0.0
    has_conflict = bool(has_affirm and has_refute)

    # Confidence score 0..100 (conservative; penalized on conflicts).
    conf = min(50.0, indep_count * 18.0) + (avg_rel * 30.0) + (15.0 if primary_present else 0.0)
    if has_conflict:
        conf = max(10.0, conf - 35.0)
    conf = round(max(0.0, min(100.0, conf)), 2)

    if has_conflict:
        rec = "disputed"
        note = "Conflicting affirmative and refuting reports detected across linked articles; manual review required."
    elif indep_count >= 2 and avg_rel >= 0.75:
        rec = "corroborated"
        note = (
            f"Corroborated by {indep_count} distinct independent publisher(s) "
            f"(avg reliability {avg_rel:.2f})."
            + (" Primary source present." if primary_present else " Confirm primary source before publishing.")
        )
    elif primary_present or story.get("breaking") or float(story.get("importance_score") or 0) >= 70.0:
        rec = "needs_review"
        note = "High-importance or single-source report requires editorial review before publication."
    else:
        rec = "unverified"
        note = f"Only {indep_count} independent publisher(s); syndicated copies excluded from confirmation count."

    return VerificationCheck(
        recommended_status=rec,
        confidence_score=conf,
        independent_publishers=indep_count,
        primary_source_present=primary_present,
        has_conflict=has_conflict,
        evidence_urls=evidence_urls[:12],
        notes=note,
    )


def verify_stories_batch(org_id: int, *, limit: int = 200) -> dict[str, Any]:
    """Run deterministic verification checks on active, non-manually-finalized stories."""
    stories = q(
        """SELECT * FROM crypto_news_stories
            WHERE org_id = %s AND status = 'active'
              AND verification_status NOT IN ('verified', 'archived')
            ORDER BY trend_score DESC, latest_seen_at DESC
            LIMIT %s""",
        (org_id, max(1, int(limit))),
    )
    checked = 0
    for story in stories:
        prov = clustering.story_provenance(story["id"], org_id)
        res = evaluate_story(story, prov)
        current = story.get("verification_status") or "unverified"
        # Preserve an existing human 'disputed' status unless explicitly resolved by an editor.
        next_status = current if current == "disputed" else res.recommended_status
        merged_evidence = list(dict.fromkeys([*(story.get("evidence_urls") or []), *res.evidence_urls]))[:15]
        # Never set verified=true automatically.
        q(
            """UPDATE crypto_news_stories
                  SET verification_status = %s,
                      confidence_score = %s,
                      independent_source_count = %s,
                      evidence_urls = %s,
                      verification_notes = CASE
                        WHEN verified_by IS NULL THEN %s
                        ELSE verification_notes
                      END,
                      updated_at = now()
                WHERE id = %s AND org_id = %s""",
            (
                next_status,
                res.confidence_score,
                max(1, res.independent_publishers) if prov else 0,
                merged_evidence,
                res.notes,
                story["id"],
                org_id,
            ),
        )
        checked += 1
    return {"org_id": org_id, "checked": checked}


def set_verification_status(
    story_id: int,
    org_id: int,
    *,
    status: str,
    user: dict[str, Any],
    notes: str = "",
    evidence_urls: list[str] | None = None,
    supporting_claims: list[str] | None = None,
    contradictory_claims: list[str] | None = None,
) -> dict[str, Any] | None:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid verification status: {status!r}")
    story = one("SELECT * FROM crypto_news_stories WHERE id = %s AND org_id = %s",
                (story_id, org_id))
    if story is None:
        return None

    clean_urls = []
    for u in (evidence_urls or []):
        safe = safe_external_url(u)
        if safe:
            clean_urls.append(safe)
    merged_urls = list(dict.fromkeys([*(story.get("evidence_urls") or []), *clean_urls]))[:20]

    sup_claims = supporting_claims if supporting_claims is not None else (story.get("supporting_claims") or [])
    con_claims = contradictory_claims if contradictory_claims is not None else (story.get("contradictory_claims") or [])
    is_verified = status == "verified"
    row_status = "archived" if status == "archived" else story["status"]

    updated = one(
        """UPDATE crypto_news_stories
              SET verification_status = %s,
                  verified = %s,
                  status = %s,
                  evidence_urls = %s,
                  supporting_claims = %s::jsonb,
                  contradictory_claims = %s::jsonb,
                  verification_notes = CASE WHEN %s <> '' THEN %s ELSE verification_notes END,
                  reviewed_by = %s,
                  reviewed_at = now(),
                  verified_by = CASE WHEN %s THEN %s ELSE verified_by END,
                  verified_at = CASE WHEN %s THEN now() ELSE verified_at END,
                  updated_at = now()
            WHERE id = %s AND org_id = %s
        RETURNING *""",
        (
            status, is_verified, row_status, merged_urls,
            json.dumps(sup_claims), json.dumps(con_claims),
            notes.strip(), notes.strip()[:4000],
            user["id"],
            is_verified, user["id"],
            is_verified,
            story_id, org_id,
        ),
    )
    audit("crypto_news_verify", f"story #{story_id}", f"status={status}", user=user)
    return updated


def add_editorial_note(
    story_id: int,
    org_id: int,
    *,
    user: dict[str, Any],
    notes: str,
    verification_status: str | None = "needs_review",
) -> dict[str, Any] | None:
    if verification_status and verification_status not in VALID_STATUSES:
        raise ValueError(f"Invalid verification status: {verification_status!r}")
    updated = one(
        """UPDATE crypto_news_stories
              SET editorial_notes = %s,
                  verification_status = COALESCE(%s, verification_status),
                  reviewed_by = %s,
                  reviewed_at = now(),
                  updated_at = now()
            WHERE id = %s AND org_id = %s
        RETURNING *""",
        (notes.strip()[:4000], verification_status, user["id"], story_id, org_id),
    )
    if updated:
        audit("crypto_news_review", f"story #{story_id}",
              f"status={verification_status or 'unchanged'}", user=user)
    return updated


def can_auto_publish(story: dict[str, Any]) -> tuple[bool, str]:
    """Never allow unverified or disputed financial news to be auto-published."""
    st = story.get("verification_status") or "unverified"
    if st == "disputed":
        return False, "Story is disputed and cannot bypass editorial review."
    if st == "archived":
        return False, "Story is archived."
    if config.require_review() and st not in ("verified", "corroborated"):
        return False, f"Story status is '{st}'; verification or corroboration is required before publishing."
    return True, ""
