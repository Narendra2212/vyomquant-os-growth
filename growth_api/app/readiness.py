"""Readiness: per-product probe results, cached in process with bounded staleness.

Requirement 4. Two rules shape this module.

First, the sidebar renders on every admin page, and probing seven products at up to four
seconds each would be charged to every request. So reading is split in two: get_cached never
touches the network (R2.9), while get_or_refresh may probe and is called only from the
admin-guarded product and readiness pages (R4.14).

Second, nothing here is persisted. Readiness is reconstructible by probing again, so a table
would turn a cache into a durability concern and buy nothing. The cache, its lock and the
staleness bound are private to this module, so relocating them later touches one file.

The cache is per process. At the recorded worker count of one that is the whole deployment;
above one, two requests can report different ages for the same product. See the resolution of
Open Question 8 in the design.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse

from . import integrations, registry
from .common import require_admin

log = logging.getLogger("growth.readiness")

#: Age past which a cached record is re-probed, in seconds (R4.12).
STALENESS_BOUND = 60

#: Deadline for a full concurrent refresh, in seconds (R4.15).
REFRESH_BUDGET = 6.0

#: Upper bound on concurrent probes. Each probe is network-bound, not CPU-bound.
MAX_WORKERS = 8

#: The eight Readiness_State values. Nothing outside this set may be stored.
STATES: frozenset[str] = frozenset(
    {
        "not_configured",
        "configuration_error",
        "connected",
        "auth_error",
        "endpoint_mismatch",
        "http_error",
        "unreachable",
        "probe_error",
    }
)

#: integrations._probe still emits "error" from its catch-all. Task 7.2 renames it at source;
#: until then this normalises it, after which the mapping becomes a no-op rather than a lie.
_STATE_ALIASES: dict[str, str] = {"error": "probe_error"}

#: Indirection so tests can drive staleness from a controlled clock instead of wall time.
_CLOCK = time.monotonic


@dataclass(frozen=True, slots=True)
class Readiness:
    """One probe outcome. age_seconds is derived on read, so a record cannot carry a stale age."""

    key: str
    state: str
    http_status: int | None
    detail: str
    checked_at: float

    @property
    def age_seconds(self) -> int:
        """Whole seconds since the probe (R4.13). Never negative."""
        return int(max(0.0, _CLOCK() - self.checked_at))

    @property
    def stale(self) -> bool:
        return self.age_seconds >= STALENESS_BOUND

    @property
    def connected(self) -> bool:
        return self.state == "connected"


_CACHE: dict[str, Readiness] = {}
_LOCK = threading.Lock()


def probeable_keys() -> tuple[str, ...]:
    """Keys that have a probe: registry entries at native or linked tier.

    Falls back to the connector table while the registry is unpopulated. Task 4.3 authors the
    nineteen entries and is blocked on unresolved pinned versions, so without the fallback this
    module would report nothing at all and the readiness page would look healthy by vacancy.
    """
    keys = tuple(entry.key for entry in registry.PROBEABLE)
    if keys:
        return keys
    return tuple(connector.key for connector in integrations.CONNECTORS)


def _normalise(state: str) -> str:
    state = _STATE_ALIASES.get(state, state)
    return state if state in STATES else "probe_error"


def _run_probe(key: str) -> Readiness:
    """Probe one product. Never raises: an unexpected failure becomes probe_error (R4.10)."""
    started = _CLOCK()
    connector = integrations._BY_KEY.get(key)
    if connector is None:
        return Readiness(
            key=key,
            state="not_configured",
            http_status=None,
            detail="No connector is registered for this product.",
            checked_at=_CLOCK(),
        )
    try:
        raw = integrations._probe(connector)
        state = _normalise(str(raw.get("status", "probe_error")))
        http_status = raw.get("http_status")
        detail = str(raw.get("detail") or "")
    except Exception as exc:
        state, http_status, detail = "probe_error", None, type(exc).__name__
    record = Readiness(
        key=key,
        state=state,
        http_status=http_status if isinstance(http_status, int) else None,
        detail=detail,
        checked_at=_CLOCK(),
    )
    duration_ms = int((_CLOCK() - started) * 1000)
    log.info(
        "probe key=%s state=%s http_status=%s duration_ms=%s",
        record.key,
        record.state,
        record.http_status,
        duration_ms,
    )
    return record


def _store(record: Readiness) -> Readiness:
    """Replace the cached record, auditing a fall out of connected (R9.7)."""
    with _LOCK:
        previous = _CACHE.get(record.key)
        _CACHE[record.key] = record
    if previous is not None and previous.connected and not record.connected:
        _audit_transition(record.key, previous.state, record.state)
    return record


def _audit_transition(key: str, before: str, after: str) -> None:
    """Record a readiness regression. Guarded: the database must not break a probe."""
    try:
        from .auth import audit

        audit("readiness_changed", key, before + " -> " + after)
    except Exception:
        log.warning("could not audit readiness change for key=%s", key)


def get_cached(key: str) -> Readiness | None:
    """The stored record, or None. Issues no outbound request, ever (R2.9).

    This is what the sidebar calls. It deliberately does not refresh on a miss: the sidebar
    renders on every page, so a refresh here would put a probe on the critical path of every
    request. A miss renders as unknown instead.
    """
    with _LOCK:
        return _CACHE.get(key)


def get_or_refresh(key: str) -> Readiness:
    """The stored record if fresh, otherwise a new probe (R4.12, R4.14)."""
    cached = get_cached(key)
    if cached is not None and not cached.stale:
        return cached
    return _store(_run_probe(key))


def refresh_one(key: str) -> Readiness:
    """Force a probe and replace the cached record. Backs the Test connection control (R4.14)."""
    return _store(_run_probe(key))


def refresh_all(keys: tuple[str, ...] | None = None) -> tuple[Readiness, ...]:
    """Probe every product concurrently and return within REFRESH_BUDGET seconds (R4.15).

    Probes that overrun the budget are not cancelled: each worker stores its own result when it
    finishes, so a slow product lands in the cache late rather than being lost. The caller just
    does not wait for it.
    """
    targets = keys if keys is not None else probeable_keys()
    if not targets:
        return ()
    results: list[Readiness] = []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(targets))) as pool:
        futures = {pool.submit(lambda k=k: _store(_run_probe(k))): k for k in targets}
        done, _pending = wait(futures, timeout=REFRESH_BUDGET)
        for future in done:
            try:
                results.append(future.result())
            except Exception:
                log.warning("probe worker failed for key=%s", futures[future])
    return tuple(sorted(results, key=lambda r: r.key))


def summary() -> dict[str, int]:
    """Counts per Readiness_State across probeable products, plus totals (R12.4)."""
    keys = probeable_keys()
    counts = {state: 0 for state in sorted(STATES)}
    known = 0
    for key in keys:
        record = get_cached(key)
        if record is None:
            continue
        known += 1
        counts[record.state] = counts.get(record.state, 0) + 1
    counts["total"] = len(keys)
    counts["known"] = known
    return counts


def clear() -> None:
    """Drop every cached record. For tests only."""
    with _LOCK:
        _CACHE.clear()


def refresh_stale(keys: tuple[str, ...] | None = None) -> tuple[Readiness, ...]:
    """Probe only the keys whose record is missing or past the staleness bound.

    What the readiness page uses on a plain GET. A full refresh_all on every page view would
    re-probe healthy products for no reason; this respects R4.12 while still honouring R4.14
    for anything stale, and it probes concurrently so a slow product does not serialise.
    """
    targets = keys if keys is not None else probeable_keys()
    stale = tuple(k for k in targets if (lambda r: r is None or r.stale)(get_cached(k)))
    if stale:
        refresh_all(stale)
    return tuple(r for r in (get_cached(k) for k in targets) if r is not None)


# ---------------------------------------------------------------------------------------------
# HTTP surface. ui is imported inside each handler: ui imports nav, and nav reaches this module,
# so a module-level import would close a cycle.
# ---------------------------------------------------------------------------------------------

router = APIRouter(tags=["readiness"])


def _pill(record: Readiness) -> str:
    from .ui import esc

    style = "ok" if record.connected else ("warn" if record.state == "not_configured" else "bad")
    label = record.state.replace("_", " ").title()
    return f'<span class="pill {style}">{esc(label)}</span>'


@router.get("/readiness/status", dependencies=[Depends(require_admin)])
def readiness_status() -> dict:
    """Machine-readable readiness. Carries no base URL and no credential (R8.5)."""
    records = refresh_stale()
    return {
        "products": [
            {
                "key": r.key,
                "state": r.state,
                "http_status": r.http_status,
                "age_seconds": r.age_seconds,
                "detail": r.detail,
            }
            for r in records
        ],
        "summary": summary(),
    }


@router.post("/readiness/{key}/test", dependencies=[Depends(require_admin)])
def test_one(key: str) -> dict:
    """Force a probe for one product, replacing the cached record (R4.14)."""
    if key not in probeable_keys():
        raise HTTPException(status_code=404, detail="Unknown product")
    record = refresh_one(key)
    return {
        "key": record.key,
        "state": record.state,
        "http_status": record.http_status,
        "age_seconds": record.age_seconds,
        "detail": record.detail,
    }


@router.post("/readiness/refresh", dependencies=[Depends(require_admin)])
def refresh_everything() -> dict:
    """Force a probe of every product, concurrently, within the refresh budget (R4.15)."""
    records = refresh_all()
    return {"probed": len(records), "summary": summary()}


@router.get("/admin/readiness", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def readiness_page() -> str:
    from .ui import admin_page, esc

    records = refresh_stale()
    counts = summary()
    rows = []
    for record in records:
        entry = registry.get(record.key)
        label = entry.label if entry is not None else record.key
        tier = entry.tier_text if entry is not None else "Connector"
        rows.append(
            "<tr><td>" + esc(label) + "</td><td>" + esc(tier) + "</td><td>" + _pill(record) + "</td>"
            + "<td>" + esc(record.http_status if record.http_status is not None else "-") + "</td>"
            + "<td>" + esc(record.age_seconds) + "s</td>"
            + "<td class=muted>" + esc(record.detail) + "</td>"
            + '<td><form method=post action="/readiness/' + esc(record.key) + '/test" style="margin:0">'
            + '<button class=ghost style="padding:4px 9px">Test</button></form></td></tr>'
        )

    governance = (
        '<div class="warnbox">Growth OS governs only the sends it initiates. A person signed in '
        'directly to listmonk, Mautic, Novu, Postiz or Postmill can send a message that the '
        "compliance gate has not examined. Restricting who holds those credentials is the only "
        "control over that path.</div>"
    )

    body = (
        "<h1>Product readiness</h1>"
        + '<p class="muted">Configuration and reachability per product. Base URLs and '
        + "credentials are never shown here, only the variable names to check.</p>"
        + governance
        + '<div class="grid">'
        + '<div class="card"><div class="muted">Known</div><h2>' + esc(counts["known"]) + "/" + esc(counts["total"]) + "</h2></div>"
        + '<div class="card"><div class="muted">Connected</div><h2>' + esc(counts.get("connected", 0)) + "</h2></div>"
        + '<div class="card"><div class="muted">Not configured</div><h2>' + esc(counts.get("not_configured", 0)) + "</h2></div>"
        + "</div>"
        + '<form method=post action="/readiness/refresh" style="margin:12px 0">'
        + "<button class=ghost>Refresh all</button></form>"
        + '<div class="card"><table><tr><th>Product</th><th>Depth</th><th>State</th>'
        + "<th>HTTP</th><th>Age</th><th>Detail</th><th></th></tr>"
        + "".join(rows)
        + "</table></div>"
    )
    return admin_page("Readiness", body, "readiness")
