"""Creative Production Studio: the dashboard, the Vizard job chain, cost, and asset provenance.

This module owns the rows, the jobs and the admin pages for the creative providers.
`vizard.py` and `adobe_express.py` own their providers and know nothing about either.
`obsdevice.py` owns the OBS device surface. The split is the one `storage.py`/`media.py` and
`veo.py`/`veostudio.py` already make, and it is what lets every provider rule be tested without
a database and every orchestration rule be tested without a provider.

WHAT THIS ADDS TO THE EXISTING PIPELINE, AND WHAT IT REFUSES TO ADD.

Four creative tools become four more *sources of media*. They do not become a second library, a
second renderer, a second approval queue or a second publishing path:

- A clip, a recording and an imported design are `media_assets` rows written through
  `storage.save_path`, so `/admin/media` lists them and `media.plan_variants` can target them.
- Composition is `video.py`'s existing FFmpeg stage. `ready_clips_for_project` hands it storage
  keys and the filter chain never learns where they came from -- the same property that let Veo
  be added without an FFmpeg implementation.
- Publication is `publishing.create_item`, which runs `compliance.check` and opens the existing
  approval queue. Nothing in this module calls a social platform, and no route in it writes
  `social_platform_targets`.

THE JOB CHAIN, AND WHY IT IS THREE JOBS AND NOT ONE.

`jobs.LEASE_MINUTES` is 15 and `reap()` returns any claim older than that to the queue. A Vizard
project takes minutes and may take tens of minutes; the provider's own guidance is to poll every
thirty seconds. A handler that submitted and then polled in a loop would lose its lease
mid-flight, be reaped, be claimed by another tick, and submit the same video a second time -- and
a second submission consumes the account's upload minutes again. So nothing blocks:

    vizard_submit   claim 'queued' -> 'submitted', sign a source URL, POST /create,
                    persist the project id, -> 'processing', queue the first poll
    vizard_poll     GET /query; still processing -> bump poll_count, queue the next poll;
                    clips reported -> 'retrieving', queue retrieval
    vizard_fetch    download each clip, store it, register a media_asset, insert vizard_clips,
                    -> 'completed' or 'partially_completed'

Each step is seconds of wall time. The state that survives between them is
`vizard_projects.external_project_id`, which is why a worker crash, a deploy or an expired lease
costs a poll interval rather than a submission.

THREE GUARDS AGAINST PAYING TWICE, BECAUSE ONE IS NOT ENOUGH.

1. `jobs.enqueue(idempotency_key=...)` returns the existing row instead of queueing a second
   job. Keys are derived, never random: `vizard:project:{id}:submit` and, for polls,
   `vizard:project:{id}:poll:{poll_count}` -- the counter is a column, so a repeated tick
   re-derives the key it already used and enqueues nothing.
2. The claim is a conditional UPDATE: `SET status='submitted' WHERE status='queued'`. Two
   workers racing past guard 1 cannot both get a row back, because only one UPDATE matches.
3. `uq_vizard_projects_external` makes one provider project per row, so no retrieval bug can
   register two sets of clips for one submission.

AND ONE CASE NO GUARD CAN FIX, HANDLED BY SAYING SO. A worker that dies after calling the
provider but before writing the project id leaves a row in `submitted` whose minutes may already
be spent and whose project cannot be found. `vizard_sweep` moves it to `failed` with that written
in the error, rather than to `queued` where it would be charged again. An operator reconciles it
against the Vizard workspace; the application will not guess.

GIVING A PRIVATE ASSET TO A PUBLIC PROVIDER.

Vizard pulls the source over HTTP, and library media is private: S3 objects carry no public ACL
and the only read path is an authenticated route. Proxying several hundred megabytes through a
2 GB web host is not an option, so the source is a narrow, expiring grant -- an S3 presigned GET
where S3 is the backend, and otherwise an HMAC-signed single-asset route defined at the bottom of
this module. Both are equivalent in power to each other and strictly weaker than the credential
this process already holds. Neither is logged, rendered or stored: `ClipRequest.redacted()`
exists precisely so the stored configuration cannot carry one.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from . import (adobe_express, jobs, localclip, media, notify, obsdevice, publishing, storage,
               veo, video, videostudio, vizard)
from .auth import audit, current_user
from .common import require_admin, require_editor, require_key, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["creative"])

#: Statuses with worker work still to do.
ACTIVE_VIZARD = ("queued", "submitted", "processing", "retrieving")
#: Statuses nothing will move without an operator.
TERMINAL_VIZARD = ("completed", "partially_completed", "failed", "blocked", "cancelled")

STATUS_PILL = {
    "draft": "", "queued": "", "submitted": "warn", "processing": "warn", "retrieving": "warn",
    "completed": "ok", "partially_completed": "warn", "failed": "bad", "blocked": "bad",
    "cancelled": "", "stored": "ok", "uploading": "warn", "recording": "warn",
    "paused": "warn", "stopped": "ok", "pending": "", "approved": "ok", "offline": "warn",
    "revoked": "bad", "imported": "ok", "exported": "ok", "editing": "warn",
}

#: How a clipping project's provider is named in the listing. Separate from
#: `media.PROVIDER_LABELS`, which labels *assets*: there "Vizard clip" is right for a stored
#: clip and wrong for the project that produced it.
CLIP_PROVIDER_LABELS: dict[str, str] = {
    "vizard": "Vizard (paid)",
    "localclip": "Local (free)",
}

VIZARD_STATUS_HELP = {
    "draft": "Created, nothing sent. Nothing is billable.",
    "queued": "Authorised for submission; a worker will send it.",
    "submitted": "Being sent to Vizard now. Account minutes may be consumed in this window.",
    "processing": "Vizard is clipping. Progress is polled on the job tick.",
    "retrieving": "Clips are ready and are being copied into media storage.",
    "completed": "Every clip is in the media library.",
    "partially_completed": "Some clips are stored and some could not be retrieved. The stored "
                           "ones were paid for and are usable.",
    "failed": "Retries are exhausted or the provider failed. See the error.",
    "blocked": "Needs a person: configuration, instruction content, or budget.",
    "cancelled": "Stopped by an operator.",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------------------------
# provider readiness, for the dashboard
# ---------------------------------------------------------------------------------------------

def provider_states() -> dict[str, dict]:
    """Every creative provider's readiness, in one shape the dashboard can render uniformly.

    Each provider's own adapter answers for itself, so this function holds no knowledge of what
    any of them needs -- which is what keeps a new provider from requiring an edit here beyond
    one line. Explanations name configuration *variables* and never values, because this is
    rendered on a page.
    """
    states: dict[str, dict] = {}

    for key, label, caps, ready_fn in (
        ("obs", "OBS Studio", obsdevice.capabilities, None),
        ("veo", "Google Veo 3.1", veo.capabilities, veo.ready),
        ("vizard", "Vizard AI", vizard.capabilities, vizard.ready),
        ("adobe_express", "Adobe Express", adobe_express.capabilities, adobe_express.ready),
    ):
        try:
            capabilities = caps()
        except Exception as exc:  # noqa: BLE001 - one broken probe must not blank the dashboard
            log.exception("creative: capability probe failed for %s", key)
            states[key] = {
                "label": label, "connected": False, "configured": False,
                "capabilities": {},
                "problems": [f"The {label} status probe failed ({type(exc).__name__})."],
            }
            continue
        if ready_fn is not None:
            try:
                ok, problems = ready_fn()
            except Exception:  # noqa: BLE001
                ok, problems = False, [f"The {label} readiness probe failed."]
        else:
            ok = all(state for state, _ in capabilities.values())
            problems = [why for state, why in capabilities.values() if not state]
        states[key] = {
            "label": label,
            "connected": ok,
            "configured": any(state for state, _ in capabilities.values()),
            "capabilities": capabilities,
            "problems": problems,
        }
    return states


# ---------------------------------------------------------------------------------------------
# source URLs: the one place a private asset is exposed to a provider
# ---------------------------------------------------------------------------------------------

def _grant_signature(asset_id: int, expires_at: int) -> str:
    """HMAC over the asset and its expiry, keyed by the application secret.

    The expiry is *inside* the signature, which is what makes it a grant rather than a hint: a
    caller cannot extend it without the key. `GROWTH_SECRET` is the same secret the rest of the
    application signs with, and it is never rendered or logged.
    """
    secret = (os.getenv("GROWTH_SECRET", "") or "").encode()
    if not secret:
        raise HTTPException(500, "GROWTH_SECRET is not configured, so no signed media link "
                                 "can be issued.")
    message = f"creative-grant:{int(asset_id)}:{int(expires_at)}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def grant_url(asset_id: int, ttl_seconds: int) -> str:
    """An HMAC-signed, expiring, read-only URL for one asset.

    Used when S3 presigning is unavailable. Deliberately narrow: one asset id, an expiry bound
    into the signature, no range, no listing, no write. That makes it equivalent in power to the
    S3 presigned URL it stands in for, and strictly weaker than this process's own credential.
    """
    public = (os.getenv("GROWTH_PUBLIC_URL", "") or "").rstrip("/")
    if not public:
        raise HTTPException(400, "GROWTH_PUBLIC_URL is not set, so no externally reachable "
                                 "source link can be issued for this asset.")
    expires_at = int(_now().timestamp()) + max(60, int(ttl_seconds))
    signature = _grant_signature(asset_id, expires_at)
    return f"{public}/media/grant/{int(asset_id)}?exp={expires_at}&sig={signature}"


def source_url_for_asset(asset: dict, ttl_seconds: int) -> tuple[str, str]:
    """A URL a provider can fetch this asset from, and the mechanism used.

    S3 presigning first, because the bytes then go from S3 to the provider and never touch the
    web host -- which matters when the host is 2 GB and the file is a one-hour recording. The
    signed grant route is the fallback for the local backend.

    The returned URL is a bearer secret for its lifetime. Callers must not log, render or store
    it; `vizard.ClipRequest.redacted()` is what keeps it out of the stored configuration.
    """
    url, why = storage.signed_url(asset["storage_key"], ttl_seconds)
    if url:
        return url, why
    return grant_url(asset["id"], ttl_seconds), ("Signed grant route, valid for "
                                                 f"{ttl_seconds} seconds. {why}")


# ---------------------------------------------------------------------------------------------
# SSRF-guarded download: the one place a provider-supplied URL is fetched
# ---------------------------------------------------------------------------------------------

#: Hosts a provider URL may never resolve to. Checked against the *resolved addresses*, not the
#: hostname, because a name that resolves to 169.254.169.254 is the attack and the name itself
#: can be anything.
def _is_forbidden_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return True
    return (parsed.is_private or parsed.is_loopback or parsed.is_link_local
            or parsed.is_multicast or parsed.is_reserved or parsed.is_unspecified)


def _validate_remote_url(raw: str) -> str:
    """Refuse a URL that is not a plain HTTPS fetch of a public host.

    A clip URL comes from the provider's JSON, which makes it untrusted input pointed at our
    network. The three checks are the ones that matter: the scheme, so a `file://` or `gopher://`
    cannot be dereferenced; the absence of credentials and a port override, so the URL cannot
    smuggle an identity or reach an internal service on a high port; and every resolved address,
    so a public name pointing at link-local metadata is refused.
    """
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        raise HTTPException(400, "That media URL could not be parsed.") from None
    if parsed.scheme != "https":
        raise ValueError("Only HTTPS media URLs are fetched.")
    if parsed.username or parsed.password:
        raise ValueError("A media URL may not carry credentials.")
    host = parsed.hostname or ""
    if not host:
        raise ValueError("That media URL has no host.")
    if parsed.port not in (None, 443):
        raise ValueError("A media URL may only use the standard HTTPS port.")
    try:
        resolved = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("That media URL's host could not be resolved.") from None
    for entry in resolved:
        if _is_forbidden_address(entry[4][0]):
            # Named without the address, so a probe cannot use the error text to map the
            # network it was pointed at.
            raise ValueError("That media URL resolves to an address this system will not "
                             "fetch.")
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects outright rather than re-validating each hop.

    A redirect chain is where SSRF defences usually fail: the first URL passes every check and
    the third points at the metadata service. Vizard serves clips from a CDN with direct links,
    so refusing redirects costs nothing here and removes the whole class of bug. If a provider
    later needs them, the fix is a bounded loop that calls `_validate_remote_url` on every hop --
    not relaxing this.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise urllib.error.HTTPError(
            req.full_url, code,
            "This download refuses redirects; the provider returned one.", headers, fp)


def download_to(url: str, destination: Path, *, max_bytes: int, timeout: int = 300) -> int:
    """Fetch a validated remote URL to a local path, bounded. Returns the byte count.

    The ceiling is enforced **while streaming**, not from `Content-Length`: a header is a claim
    by the sender, and a response can declare one megabyte and deliver a gigabyte. The partial
    file is removed on breach, so a refused download leaves nothing behind.
    """
    try:
        _validate_remote_url(url)
    except ValueError as exc:
        raise vizard.VizardRefused(str(exc)) from None

    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "VyomQuant-GrowthOS/1.0"})
    total = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with opener.open(request, timeout=timeout) as response, destination.open("wb") as out:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > max_bytes:
                    raise vizard.VizardRefused(
                        f"That clip exceeds the {max_bytes // (1024 * 1024)} MB download "
                        f"ceiling (VIZARD_MAX_CLIP_BYTES).")
                out.write(block)
    except vizard.VizardError:
        destination.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        destination.unlink(missing_ok=True)
        raise vizard.VizardProviderError(
            f"The clip could not be downloaded ({type(exc).__name__}).") from None
    if total == 0:
        destination.unlink(missing_ok=True)
        raise vizard.VizardProviderError("The provider returned an empty clip.")
    return total


# ---------------------------------------------------------------------------------------------
# usage and budgets
# ---------------------------------------------------------------------------------------------

def record_usage(*, org_id: int, provider: str, operation_type: str,
                 campaign_id: int | None = None, session_id: int | None = None,
                 actor_id: int | None = None, model_or_service: str = "",
                 request_reference: str = "", units: float | None = None, unit: str = "",
                 estimated: float | None = None, metadata: dict | None = None) -> None:
    """Append one row to the usage ledger.

    `estimated` is passed through as given, including None. Nothing here substitutes zero for an
    unknown cost: a zero would tell an operator that a provider requiring a paid subscription
    was free, and that is the one thing this dashboard must never say.
    """
    q("""INSERT INTO creative_provider_usage
           (org_id, campaign_id, session_id, actor_id, provider, model_or_service,
            operation_type, request_reference, units_consumed, unit, estimated_cost,
            usage_metadata)
         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      (org_id, campaign_id, session_id, actor_id, provider, model_or_service[:120],
       operation_type[:60], request_reference[:200], units, unit[:30], estimated,
       json.dumps(metadata or {})))


def budget_for(org_id: int, provider: str, campaign_id: int | None) -> dict | None:
    """The ceiling that applies, campaign-specific first then organisation-wide.

    Two lookups rather than a COALESCE over one, because a campaign budget of zero is a real
    instruction ("spend nothing more on this campaign") and must not fall through to the
    organisation default.
    """
    if campaign_id is not None:
        row = one("""SELECT * FROM creative_budgets
                      WHERE org_id = %s AND provider = %s AND campaign_id = %s""",
                  (org_id, provider, campaign_id))
        if row is not None:
            return row
    return one("""SELECT * FROM creative_budgets
                   WHERE org_id = %s AND provider = %s AND campaign_id IS NULL""",
               (org_id, provider))


def month_to_date_estimate(org_id: int, provider: str, campaign_id: int | None = None) -> float:
    """Estimated spend this calendar month, for the budget check and the dashboard.

    Sums `estimated_cost` and ignores NULLs, which means an unpriced provider contributes
    nothing to a budget. That is the honest arithmetic -- an unknown cost cannot be summed -- and
    it is why `rate_status()` reports a missing rate on the dashboard: without it, a budget is
    not enforceable.
    """
    predicates = ["org_id = %s", "provider = %s",
                  "created_at >= date_trunc('month', now())"]
    params: list[object] = [org_id, provider]
    if campaign_id is not None:
        predicates.append("campaign_id = %s")
        params.append(campaign_id)
    # `creative_usage_all` rather than `creative_provider_usage`: the view adds Veo spend, which
    # lives in `veo_usage_events` because a Veo charge is a scene attempt measured in
    # video-seconds. Reading the bare table here meant a Veo budget could never be reached, so
    # setting one did nothing -- the ceiling was real and the spend it compared against was
    # always zero. Writes still go to the table; only the arithmetic reads the view.
    row = one(f"""SELECT coalesce(sum(estimated_cost), 0) AS total
                    FROM creative_usage_all WHERE {' AND '.join(predicates)}""",
              tuple(params))
    return float((row or {}).get("total") or 0)


def _rate(name: str) -> float | None:
    """A USD rate from the environment, or None when unset or unusable.

    None rather than 0.0, and the distinction carries the whole cost story: zero means "this is
    free" and None means nobody told this system what it costs. `_money()` renders the second as
    the word "unknown", which is the honest answer.
    """
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _transfer_cost(byte_count: int) -> float | None:
    """What moving these bytes is expected to cost, or None when no rate is configured.

    Egress pricing is per gigabyte and varies by host and region by an order of magnitude, so
    this application ships no default. An operator who wants transfer in the totals sets
    `CREATIVE_USD_PER_GB_TRANSFER` from their own bill.
    """
    rate = _rate("CREATIVE_USD_PER_GB_TRANSFER")
    if rate is None:
        return None
    return round(rate * (byte_count / (1024 ** 3)), 6)


def voice_cost(characters: int) -> float | None:
    """What synthesising this much speech is expected to cost, or None.

    None by default and deliberately so: the shipped voice is edge-tts, which is free and needs
    no key, so a default rate here would invent a charge that does not exist. A deployment that
    registers a paid speech provider sets `CREATIVE_USD_PER_1K_TTS_CHARS` to match its plan,
    which is also how the cost dashboard starts showing a `tts` line.
    """
    rate = _rate("CREATIVE_USD_PER_1K_TTS_CHARS")
    if rate is None:
        return None
    return round(rate * (characters / 1000.0), 6)


def record_voice_usage(*, org_id: int, campaign_id: int | None, characters: int,
                       provider_name: str, seconds: float | None = None) -> None:
    """Record one speech synthesis against the `tts` provider.

    Called from the voiceover stage, which is the only place that knows how much text was
    spoken. It lives here rather than in `video.py` because this module owns the usage ledger
    and `video.py` owns the pipeline; a second writer of `creative_provider_usage` would be a
    second place for the cost vocabulary to drift.
    """
    record_usage(org_id=org_id, provider="tts", operation_type="voiceover_synthesised",
                 campaign_id=campaign_id,
                 model_or_service=provider_name[:120],
                 request_reference=f"voiceover:{campaign_id or 'none'}:{characters}",
                 units=float(characters), unit="character",
                 estimated=voice_cost(characters),
                 metadata={"seconds": seconds, "provider": provider_name})


def already_clipped(org_id: int, limit: int = 20) -> list[dict]:
    """Sources that already have stored clips, newest first.

    WHY THIS IS SHOWN RATHER THAN ENFORCED. Clipping the same recording twice is the easiest way
    to spend provider minutes on nothing, and it is easy to do: the submit form lists every
    probed video in the library and says nothing about which ones have been through it already.

    But it must not be a refusal. An operator may legitimately re-clip with a different aspect
    ratio, a longer target length or a different template, and a guard that blocked that would
    be wrong more often than it was right. So the page says what exists and links to it, and the
    decision stays with the person spending the money.
    """
    return q("""SELECT p.source_media_asset_id AS asset_id, a.filename,
                       count(*) FILTER (WHERE k.status = 'stored') AS clips,
                       max(p.id) AS latest_project_id,
                       min(p.provider) AS provider
                  FROM vizard_projects p
                  JOIN vizard_clips k ON k.vizard_project_id = p.id
                  LEFT JOIN media_assets a ON a.id = p.source_media_asset_id
                 WHERE p.org_id = %s AND p.source_media_asset_id IS NOT NULL
                 GROUP BY p.source_media_asset_id, a.filename
                HAVING count(*) FILTER (WHERE k.status = 'stored') > 0
                 ORDER BY max(p.id) DESC LIMIT %s""", (org_id, max(1, min(int(limit), 100))))


def throttle_refusal(org_id: int) -> str | None:
    """The reason this organisation may not submit another clipping project now, or None.

    TWO LIMITS, BECAUSE ONE DOES NOT COVER BOTH RUNAWAYS. Concurrency catches the fast one -- a
    loop, a retried script, a double-clicked button -- which can spend a month's minutes in a
    minute without ever exceeding a monthly ceiling, so no budget refusal would fire. A rolling
    daily count catches the slow one: a scheduler submitting every ten minutes never has more
    than one in flight and still empties the account by evening.

    Counted from `vizard_projects` rather than from a counter table, so there is no second
    number to keep in step and a cancelled or failed project stops counting the moment its
    status changes. Local clipping is excluded: it spends no provider minutes, and throttling
    free work would be a limit with nothing behind it.
    """
    concurrent = vizard.max_concurrent_per_org()
    if concurrent:
        row = one("""SELECT count(*) AS n FROM vizard_projects
                      WHERE org_id = %s AND provider = 'vizard'
                        AND status = ANY(%s)""",
                  (org_id, list(ACTIVE_VIZARD))) or {}
        in_flight = int(row.get("n") or 0)
        if in_flight >= concurrent:
            return (f"{in_flight} clipping project(s) are already in flight and the limit is "
                    f"{concurrent}. Wait for one to finish or cancel it. Raise "
                    f"VIZARD_MAX_CONCURRENT_PER_ORG if this limit is wrong for your plan.")
    daily = vizard.max_per_day_per_org()
    if daily:
        row = one("""SELECT count(*) AS n FROM vizard_projects
                      WHERE org_id = %s AND provider = 'vizard'
                        AND created_at >= now() - interval '24 hours'""", (org_id,)) or {}
        today = int(row.get("n") or 0)
        if today >= daily:
            return (f"{today} clipping project(s) have been submitted in the last 24 hours and "
                    f"the limit is {daily}. This is a guard against a runaway loop rather than "
                    f"a provider limit. Raise VIZARD_MAX_PER_DAY_PER_ORG if it is wrong for "
                    f"your plan.")
    return None


def budget_refusal(org_id: int, provider: str, campaign_id: int | None,
                   this_request: float | None) -> str | None:
    """The reason this spend must be refused, or None.

    Checked where refusing is still free, which is before the provider call -- not at creation,
    because creation is not when money is spent and sibling submissions may have landed in
    between.

    An unpriced request is *not* refused for want of an estimate. Blocking every submission
    because no rate is configured would make an unconfigured price a global outage; the
    dashboard reports the gap instead, and the provider's own account limits remain the backstop.
    """
    budget = budget_for(org_id, provider, campaign_id)
    if budget is None:
        return None
    if not budget["enabled"]:
        return (f"{provider} is switched off for this "
                f"{'campaign' if budget['campaign_id'] else 'organisation'}. An admin can "
                f"re-enable it on the creative usage page.")
    if this_request is None:
        return None
    if budget["max_job_usd"] is not None and this_request > float(budget["max_job_usd"]):
        return (f"This request's estimated cost is ${this_request:.2f}, over the "
                f"${float(budget['max_job_usd']):.2f} per-job ceiling.")
    if budget["monthly_usd"] is not None:
        spent = month_to_date_estimate(org_id, provider, budget["campaign_id"])
        if spent + this_request > float(budget["monthly_usd"]):
            return (f"This request would take {provider} spend this month to "
                    f"${spent + this_request:.2f}, over the "
                    f"${float(budget['monthly_usd']):.2f} ceiling. Raise the budget or wait "
                    f"for the next month.")
    return None


# ---------------------------------------------------------------------------------------------
# creative sessions
# ---------------------------------------------------------------------------------------------

def open_session(*, org_id: int, source_type: str, provider: str, user_id: int | None,
                 campaign_id: int | None = None, configuration: dict | None = None,
                 reference_id: int | None = None, status: str = "queued") -> dict:
    """Record that an operator started creative work, for the history page."""
    return one("""INSERT INTO creative_sessions
                    (org_id, campaign_id, user_id, source_type, provider, status,
                     configuration, reference_id)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
               (org_id, campaign_id, user_id, source_type, provider, status,
                json.dumps(configuration or {}), reference_id))


def _close_session(session_id: int | None, status: str) -> None:
    if session_id:
        q("""UPDATE creative_sessions SET status = %s, updated_at = now() WHERE id = %s""",
          (status, session_id))


# ---------------------------------------------------------------------------------------------
# Vizard: creation and operator actions
# ---------------------------------------------------------------------------------------------

def get_project(project_id: int, org_id: int) -> dict | None:
    return one("""SELECT p.*, a.filename AS source_filename, a.duration_s AS source_duration,
                         a.storage_key AS source_key, u.name AS requester,
                         c.title AS campaign_title
                    FROM vizard_projects p
                    LEFT JOIN media_assets a ON a.id = p.source_media_asset_id
                    LEFT JOIN users u ON u.id = p.requested_by
                    LEFT JOIN video_projects c ON c.id = p.campaign_id
                   WHERE p.id = %s AND p.org_id = %s""", (project_id, org_id))


def list_projects(org_id: int, limit: int = 40) -> list[dict]:
    return q("""SELECT p.*, a.filename AS source_filename, c.title AS campaign_title,
                       (SELECT count(*) FROM vizard_clips k
                         WHERE k.vizard_project_id = p.id AND k.status = 'stored') AS stored
                  FROM vizard_projects p
                  LEFT JOIN media_assets a ON a.id = p.source_media_asset_id
                  LEFT JOIN video_projects c ON c.id = p.campaign_id
                 WHERE p.org_id = %s ORDER BY p.created_at DESC LIMIT %s""",
             (org_id, max(1, min(int(limit), 200))))


def project_clips(project_id: int, org_id: int) -> list[dict]:
    return q("""SELECT k.*, a.filename, a.bytes, a.width, a.height
                  FROM vizard_clips k
                  LEFT JOIN media_assets a ON a.id = k.media_asset_id
                 WHERE k.vizard_project_id = %s AND k.org_id = %s
                 ORDER BY k.id""", (project_id, org_id))


def create_vizard_project(*, org_id: int, asset_id: int, actor_id: int,
                          campaign_id: int | None, language: str,
                          prefer_lengths: list[int], aspect_ratio: int, clip_model: str,
                          subtitles: bool, headline: bool, remove_silence: bool,
                          auto_emoji: bool, highlight_keywords: bool, auto_broll: bool,
                          max_clip_number: int | None, keywords: str, project_name: str,
                          template_id: int | None, autostart: bool = True) -> dict:
    """Validate a submission and record it. Nothing billable happens here.

    Validation runs now, against a throwaway source URL, so an operator learns about a rejected
    container, a forbidden instruction or a cost ceiling on the form rather than from a failed
    job fifteen minutes later. The real source URL is signed at submission time, because a grant
    minted here would be most of an hour stale by the time a worker used it.
    """
    asset = one("""SELECT * FROM media_assets
                    WHERE id = %s AND org_id = %s AND kind = 'video'""", (asset_id, org_id))
    if asset is None:
        raise HTTPException(404, "No such video in this organisation's media library.")

    # The container boundary, named before validation reaches it so the operator is told what to
    # do rather than only what is wrong. An OBS recording is Matroska and Vizard does not accept
    # Matroska; `prepare_for_clipping` is the one-click remux that resolves it.
    if needs_remux_for_clipping(asset):
        raise HTTPException(
            400, f"Vizard does not accept this container. Use \"Prepare for clipping\" on "
                 f"asset #{asset_id} to make an MP4 copy by stream-copying it -- no re-encode "
                 f"and no quality loss -- then submit that copy.")

    # A placeholder HTTPS URL that satisfies the scheme rule without minting a real grant. Only
    # the filename's extension and the duration drive the checks that matter here.
    request = vizard.validate(
        source_url="https://example.invalid/validation-only",
        source_filename=asset["filename"],
        language=language,
        prefer_lengths=tuple(prefer_lengths),
        aspect_ratio=aspect_ratio,
        clip_model=clip_model,
        subtitles=subtitles,
        headline=headline,
        remove_silence=remove_silence,
        auto_emoji=auto_emoji,
        highlight_keywords=highlight_keywords,
        auto_broll=auto_broll,
        max_clip_number=max_clip_number,
        keywords=keywords,
        project_name=project_name,
        template_id=template_id,
        source_duration_seconds=float(asset["duration_s"]) if asset["duration_s"] else None,
    )

    refusal = budget_refusal(org_id, "vizard", campaign_id, request.estimated_cost_usd)
    if refusal:
        raise HTTPException(400, refusal)
    # Checked after the budget and before anything is written, because it is the cheaper of the
    # two refusals and the one that catches a different failure: a budget stops the month's
    # spend exceeding a figure, and this stops one mistake spending that figure in a minute,
    # before any ceiling has been reached.
    throttled = throttle_refusal(org_id)
    if throttled:
        raise HTTPException(429, throttled)

    session = open_session(org_id=org_id, source_type="vizard_clipping", provider="vizard",
                           user_id=actor_id, campaign_id=campaign_id,
                           configuration=request.redacted())
    project = one("""INSERT INTO vizard_projects
                       (org_id, campaign_id, session_id, source_media_asset_id, requested_by,
                        status, mode, language, configuration, source_duration_seconds,
                        estimated_cost_usd)
                     VALUES (%s,%s,%s,%s,%s,%s,'clipping',%s,%s,%s,%s)
                     RETURNING *""",
                  (org_id, campaign_id, session["id"], asset_id, actor_id,
                   "queued" if autostart else "draft", request.language,
                   json.dumps(request.redacted()),
                   float(asset["duration_s"]) if asset["duration_s"] else None,
                   request.estimated_cost_usd))
    q("UPDATE creative_sessions SET reference_id = %s WHERE id = %s",
      (project["id"], session["id"]))
    audit("vizard_project_created", f"vizard project #{project['id']}",
          f"asset #{asset_id}, {len(request.prefer_lengths)} length preference(s)")
    if autostart:
        start_project(project["id"], org_id)
    return get_project(project["id"], org_id)


def start_project(project_id: int, org_id: int) -> dict:
    """Authorise submission. The point at which spending becomes possible.

    Refuses before enqueueing anything when the provider is not ready, so a project cannot sit
    in `queued` with a job that fails three times and backs off for an hour against a missing
    environment variable.
    """
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such Vizard project.")
    if project["status"] not in ("draft", "queued"):
        raise HTTPException(400, f"This project is {project['status']} and cannot be "
                                 f"submitted again.")
    ok, problems = vizard.ready()
    if not ok:
        raise HTTPException(400, "Vizard is not ready on this deployment: " + " ".join(problems))

    q("""UPDATE vizard_projects SET status = 'queued', error = NULL, updated_at = now()
          WHERE id = %s AND org_id = %s""", (project_id, org_id))
    jobs.enqueue("vizard_submit", {"project_id": project_id}, org_id=org_id,
                 idempotency_key=f"vizard:project:{project_id}:submit", max_attempts=3)
    audit("vizard_project_started", f"vizard project #{project_id}")
    return {"project_id": project_id, "queued": True}


def retry_project(project_id: int, org_id: int) -> dict:
    """Resubmit a terminal project as a fresh submission.

    The old idempotency keys are nulled first, because a key makes a repeat enqueue a no-op and
    the operator is deliberately asking for the work to happen again. Scoped by prefix with a
    single `%` -- it is a bound value, not SQL text.

    A project that reached `submitted` or beyond is **not** retried in place. Its minutes may
    already be spent, so a retry creates a new row rather than reusing one whose provider state
    is unknown; that keeps the usage ledger's one-row-per-charge property true.
    """
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such Vizard project.")
    if project["status"] in ACTIVE_VIZARD:
        raise HTTPException(400, f"This project is {project['status']}; wait for it to finish "
                                 f"or cancel it first.")

    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key LIKE %s AND status IN ('done', 'failed', 'cancelled')""",
      (f"vizard:project:{project_id}:%",))
    q("""UPDATE vizard_projects
            SET status = 'queued', error = NULL, provider_code = NULL,
                external_project_id = NULL, poll_count = 0, submitted_at = NULL,
                completed_at = NULL, updated_at = now()
          WHERE id = %s AND org_id = %s""", (project_id, org_id))
    jobs.enqueue("vizard_submit", {"project_id": project_id}, org_id=org_id,
                 idempotency_key=f"vizard:project:{project_id}:submit:retry:{_now():%Y%m%d%H%M%S}",
                 max_attempts=3)
    audit("vizard_project_retried", f"vizard project #{project_id}")
    return {"project_id": project_id, "requeued": True}


def cancel_project(project_id: int, org_id: int) -> dict:
    """Stop a project and cancel its queued jobs.

    Vizard documents no cancellation endpoint, so this is local: the chain stops advancing and
    the row says cancelled. If the provider was already clipping, the minutes are spent and the
    message says so rather than implying a refund.
    """
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such Vizard project.")
    if project["status"] in TERMINAL_VIZARD:
        raise HTTPException(400, f"This project is already {project['status']}.")

    q("""UPDATE jobs SET status = 'cancelled', locked_at = NULL, locked_by = NULL,
                         updated_at = now()
          WHERE status = 'queued' AND idempotency_key LIKE %s""",
      (f"vizard:project:{project_id}:%",))
    q("""UPDATE vizard_projects
            SET status = 'cancelled', completed_at = now(), updated_at = now(),
                error = CASE WHEN status IN ('submitted', 'processing', 'retrieving')
                             THEN 'Cancelled after submission. Vizard may already have '
                                  'consumed account minutes for this project.'
                             ELSE 'Cancelled before submission. Nothing was billable.' END
          WHERE id = %s AND org_id = %s""", (project_id, org_id))
    _close_session(project["session_id"], "cancelled")
    audit("vizard_project_cancelled", f"vizard project #{project_id}")
    return {"project_id": project_id, "cancelled": True}


# ---------------------------------------------------------------------------------------------
# Vizard: the job chain
# ---------------------------------------------------------------------------------------------

def _queue_poll(project: dict) -> None:
    """Schedule the next status check.

    The key carries `poll_count`, so a repeated tick of the same poll job re-derives the key it
    already used and `jobs.enqueue` returns the existing row. A random key here would queue a
    second chain per tick and multiply status requests against the provider's rate limit.
    """
    jobs.enqueue("vizard_poll", {"project_id": project["id"]}, org_id=project["org_id"],
                 run_after_seconds=vizard.poll_seconds(),
                 idempotency_key=f"vizard:project:{project['id']}:poll:{project['poll_count']}",
                 max_attempts=3)


def _terminal(project: dict, status: str, error: str | None) -> None:
    q("""UPDATE vizard_projects
            SET status = %s, error = %s, completed_at = now(), updated_at = now()
          WHERE id = %s""", (status, (error or "")[:2000] or None, project["id"]))
    _close_session(project.get("session_id"),
                   "failed" if status in ("failed", "blocked") else status)


def _handle_provider_error(project: dict, exc: vizard.VizardError, step: str) -> dict:
    """Turn a typed provider failure into the right row state, or re-raise to retry.

    Retryable errors are raised so `jobs.fail` applies backoff; everything else is terminal
    here, because three attempts and an hour of backoff against an unsupported container buys
    nothing. The distinction is the type's, not a string match's -- which is the whole reason
    the taxonomy exists.
    """
    q("UPDATE vizard_projects SET provider_code = %s WHERE id = %s",
      (exc.code or None, project["id"]))
    if exc.retryable:
        q("UPDATE vizard_projects SET error = %s, updated_at = now() WHERE id = %s",
          (f"{step}: {exc}"[:2000], project["id"]))
        raise exc
    status = "blocked" if isinstance(
        exc, (vizard.VizardNotConfigured, vizard.VizardRequestInvalid,
              vizard.VizardPlanLimited, vizard.VizardAuthRejected)) else "failed"
    _terminal(project, status, f"{step}: {exc}")
    record_usage(org_id=project["org_id"], provider="vizard",
                 operation_type=f"{step}_{status}", campaign_id=project.get("campaign_id"),
                 session_id=project.get("session_id"), actor_id=project.get("requested_by"),
                 request_reference=f"vizard:project:{project['id']}",
                 metadata={"provider_code": exc.code})
    return {status: project["id"], "code": exc.code}


@jobs.handler("vizard_submit")
def submit_project_job(job: dict) -> dict:
    """Send one project to Vizard. The billable step, and the one with the strongest guard.

    The claim is `WHERE status = 'queued'`, so this returns without calling the provider when
    anything else already moved the row -- another worker, a cancellation, a retry that already
    ran. That conditional UPDATE is guard 2 of the three in the module docstring, and it is the
    one that holds when the other two have been bypassed.
    """
    project_id = int(job["payload"]["project_id"])
    claimed = one("""UPDATE vizard_projects
                        SET status = 'submitted', submitted_at = now(), error = NULL,
                            updated_at = now()
                      WHERE id = %s AND status = 'queued'
                      RETURNING *""", (project_id,))
    if claimed is None:
        current = one("SELECT status FROM vizard_projects WHERE id = %s", (project_id,))
        return {"skipped": f"project is {current['status'] if current else 'gone'}, not queued"}

    asset = one("""SELECT * FROM media_assets WHERE id = %s AND org_id = %s""",
                (claimed["source_media_asset_id"], claimed["org_id"]))
    if asset is None:
        _terminal(claimed, "failed",
                  "The source video is no longer in the media library, so there is nothing to "
                  "submit.")
        return {"failed": project_id, "reason": "source gone"}

    # Budget re-checked here, not only at creation: creation is not when money is spent, and
    # sibling submissions may have landed in between.
    refusal = budget_refusal(claimed["org_id"], "vizard", claimed.get("campaign_id"),
                             float(claimed["estimated_cost_usd"] or 0) or None)
    if refusal:
        _terminal(claimed, "blocked", refusal)
        return {"blocked": project_id, "reason": "budget"}

    stored_config = claimed["configuration"] or {}
    try:
        source_url, mechanism = source_url_for_asset(asset, vizard.source_url_ttl_seconds())
        request = vizard.validate(
            source_url=source_url,
            source_filename=asset["filename"],
            language=claimed["language"],
            prefer_lengths=tuple(stored_config.get("preferLength") or (0,)),
            aspect_ratio=int(stored_config.get("ratioOfClip") or vizard.DEFAULT_ASPECT_RATIO),
            clip_model=str(stored_config.get("clipModel") or vizard.DEFAULT_CLIP_MODEL),
            subtitles=bool(stored_config.get("subtitleSwitch", 1)),
            headline=bool(stored_config.get("headlineSwitch", 1)),
            remove_silence=bool(stored_config.get("removeSilenceSwitch", 0)),
            auto_emoji=bool(stored_config.get("emojiSwitch", 0)),
            highlight_keywords=bool(stored_config.get("highlightSwitch", 0)),
            auto_broll=bool(stored_config.get("autoBrollSwitch", 0)),
            max_clip_number=stored_config.get("maxClipNumber"),
            keywords=str(stored_config.get("keywords") or ""),
            project_name=str(stored_config.get("projectName") or ""),
            template_id=stored_config.get("templateId"),
            source_duration_seconds=(float(claimed["source_duration_seconds"])
                                     if claimed["source_duration_seconds"] else None),
        )
        submission = vizard.submit(request)
    except vizard.VizardError as exc:
        return _handle_provider_error(claimed, exc, "submit")

    q("""UPDATE vizard_projects
            SET status = 'processing', external_project_id = %s, poll_count = 0,
                submitted_duration_seconds = coalesce(%s, submitted_duration_seconds),
                estimated_cost_usd = coalesce(%s, estimated_cost_usd),
                usage_metadata = usage_metadata || %s::jsonb,
                error = NULL, updated_at = now()
          WHERE id = %s""",
      (submission.external_project_id, claimed["source_duration_seconds"],
       request.estimated_cost_usd,
       json.dumps({"source_url_mechanism": mechanism.split(",")[0],
                   "share_link": submission.share_link}),
       project_id))

    minutes = (float(claimed["source_duration_seconds"]) / 60.0
               if claimed["source_duration_seconds"] else None)
    record_usage(org_id=claimed["org_id"], provider="vizard", operation_type="submitted",
                 campaign_id=claimed.get("campaign_id"), session_id=claimed.get("session_id"),
                 actor_id=claimed["requested_by"], model_or_service=request.clip_model,
                 request_reference=f"vizard:project:{project_id}",
                 units=round(minutes, 4) if minutes else None,
                 unit="source_minutes" if minutes else "",
                 estimated=request.estimated_cost_usd,
                 metadata={"external_project_id": submission.external_project_id})

    _queue_poll(one("SELECT * FROM vizard_projects WHERE id = %s", (project_id,)))
    return {"project_id": project_id, "submitted": True,
            "external_project_id": submission.external_project_id,
            "estimated_cost_usd": request.estimated_cost_usd}


@jobs.handler("vizard_poll")
def poll_project_job(job: dict) -> dict:
    """Read one project's state; re-schedule, or move it on to retrieval."""
    project_id = int(job["payload"]["project_id"])
    project = one("SELECT * FROM vizard_projects WHERE id = %s", (project_id,))
    if project is None:
        return {"skipped": "project no longer exists"}
    if project["status"] != "processing":
        return {"skipped": f"project is {project['status']}, not processing"}

    # Timeout is measured against the submission, not against this poll, so a chain of polls
    # cannot extend the budget indefinitely.
    age = one("""SELECT extract(epoch FROM now() - submitted_at) AS seconds
                   FROM vizard_projects WHERE id = %s""", (project_id,))
    elapsed = float((age or {}).get("seconds") or 0)
    if elapsed > vizard.project_timeout_seconds():
        _terminal(project, "failed",
                  f"Vizard did not finish inside {vizard.project_timeout_seconds()}s "
                  f"({int(elapsed)}s elapsed). This project is not resubmitted automatically, "
                  f"because it may already have consumed account minutes. Check the Vizard "
                  f"workspace before retrying.")
        record_usage(org_id=project["org_id"], provider="vizard", operation_type="timeout",
                     campaign_id=project.get("campaign_id"),
                     session_id=project.get("session_id"),
                     request_reference=f"vizard:project:{project_id}")
        return {"failed": project_id, "reason": "timeout"}

    try:
        state = vizard.poll(project["external_project_id"] or "")
    except vizard.VizardError as exc:
        return _handle_provider_error(project, exc, "poll")

    if not state.done:
        q("UPDATE vizard_projects SET poll_count = poll_count + 1, updated_at = now() "
          "WHERE id = %s", (project_id,))
        _queue_poll(one("SELECT * FROM vizard_projects WHERE id = %s", (project_id,)))
        return {"project_id": project_id, "still_processing": True, "elapsed_s": int(elapsed)}

    # Record what the provider reported before fetching anything, so a failure during download
    # does not lose the knowledge that clips exist and how many.
    retrieving = one("""UPDATE vizard_projects
                           SET status = 'retrieving', clips_expected = %s, updated_at = now()
                         WHERE id = %s AND status = 'processing'
                         RETURNING *""", (len(state.clips), project_id))
    if retrieving is None:
        return {"skipped": "another worker already advanced this project"}

    for clip in state.clips:
        one("""INSERT INTO vizard_clips
                 (org_id, vizard_project_id, external_clip_id, title, duration_seconds,
                  aspect_ratio, captions_metadata, status)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'reported')
               ON CONFLICT (vizard_project_id, external_clip_id) DO NOTHING
               RETURNING id""",
            (project["org_id"], project_id, clip.external_clip_id, clip.title[:300],
             clip.duration_seconds,
             vizard.ASPECT_RATIOS.get(
                 int((project["configuration"] or {}).get("ratioOfClip")
                     or vizard.DEFAULT_ASPECT_RATIO), ""),
             json.dumps(clip.captions_metadata())))

    jobs.enqueue("vizard_fetch", {"project_id": project_id}, org_id=project["org_id"],
                 idempotency_key=f"vizard:project:{project_id}:fetch", max_attempts=3)
    return {"project_id": project_id, "clips_reported": len(state.clips)}


@jobs.handler("vizard_fetch")
def fetch_clips_job(job: dict) -> dict:
    """Download the reported clips, store them, and register media assets.

    The clip URLs are re-read from the provider rather than from our own rows, because a
    `videoUrl` is documented as valid for seven days and a retry a week later would otherwise
    fetch dead links. Re-querying is free and is the documented way to get a fresh URL.

    A clip that cannot be stored does not fail the others: the project ends
    `partially_completed`, which is a real outcome rather than an error, because the clips that
    did arrive were paid for and are usable.
    """
    project_id = int(job["payload"]["project_id"])
    project = one("SELECT * FROM vizard_projects WHERE id = %s", (project_id,))
    if project is None:
        return {"skipped": "project no longer exists"}
    if project["status"] != "retrieving":
        return {"skipped": f"project is {project['status']}, not retrieving"}

    try:
        state = vizard.poll(project["external_project_id"] or "")
    except vizard.VizardError as exc:
        return _handle_provider_error(project, exc, "fetch")
    if not state.done:
        # The provider changed its mind about being finished. Back to polling rather than
        # failing: nothing is lost and the chain already knows how to wait.
        q("UPDATE vizard_projects SET status = 'processing', updated_at = now() WHERE id = %s",
          (project_id,))
        _queue_poll(one("SELECT * FROM vizard_projects WHERE id = %s", (project_id,)))
        return {"project_id": project_id, "returned_to_polling": True}

    stored, failed, transferred = 0, 0, 0
    with tempfile.TemporaryDirectory() as tmp:
        for clip in state.clips:
            row = one("""SELECT * FROM vizard_clips
                           WHERE vizard_project_id = %s AND external_clip_id = %s""",
                      (project_id, clip.external_clip_id))
            if row is not None and row["status"] == "stored":
                stored += 1
                continue
            # Claim this clip, so two workers cannot both download and register it.
            claimed = one("""UPDATE vizard_clips SET status = 'downloading'
                              WHERE vizard_project_id = %s AND external_clip_id = %s
                                AND status IN ('reported', 'failed')
                              RETURNING *""", (project_id, clip.external_clip_id))
            if claimed is None:
                continue
            try:
                local = Path(tmp) / f"vizard-{project_id}-{clip.external_clip_id}.mp4"
                size = download_to(clip.url, local, max_bytes=vizard.max_clip_bytes())
                asset = _store_clip(project, clip, local)
                q("""UPDATE vizard_clips
                        SET status = 'stored', media_asset_id = %s, stored_at = now(),
                            last_error = NULL,
                            metadata = metadata || %s::jsonb
                      WHERE id = %s""",
                  (asset["id"], json.dumps({"bytes": size}), claimed["id"]))
                stored += 1
                transferred += size
            except Exception as exc:  # noqa: BLE001 - one clip must not cost the others
                log.warning("vizard clip %s of project %s could not be stored: %s",
                            clip.external_clip_id, project_id, type(exc).__name__)
                q("""UPDATE vizard_clips SET status = 'failed', last_error = %s WHERE id = %s""",
                  (f"{type(exc).__name__}: {exc}"[:1000], claimed["id"]))
                failed += 1

    final = "completed" if failed == 0 and stored > 0 else (
        "partially_completed" if stored > 0 else "failed")
    q("""UPDATE vizard_projects
            SET status = %s, clips_stored = %s, completed_at = now(), updated_at = now(),
                error = CASE WHEN %s > 0 THEN %s ELSE NULL END,
                usage_metadata = usage_metadata || %s::jsonb
          WHERE id = %s""",
      (final, stored, failed,
       f"{failed} of {stored + failed} clip(s) could not be copied into media storage."
       if failed else None,
       json.dumps({"clips_reported": len(state.clips), "clips_stored": stored,
                   "clips_failed": failed}),
       project_id))
    # Inbound transfer, recorded because it is a real cost that the provider ledger had no row
    # for: pulling clips out of Vizard is egress on their side and ingress plus storage on ours,
    # and on a metered host it is the line that surprises people. Measured from the bytes
    # actually written rather than from the provider's declared sizes, so a truncated download
    # is not counted as a whole file.
    #
    # `estimated` comes from a configured rate and is None when there is none. Never zero: this
    # host's bandwidth is not free, it is merely unmetered by this application, and those are
    # different claims.
    if transferred:
        record_usage(org_id=project["org_id"], provider="transfer",
                     operation_type="clips_downloaded",
                     campaign_id=project.get("campaign_id"),
                     session_id=project.get("session_id"),
                     actor_id=project.get("requested_by"),
                     request_reference=f"vizard:project:{project_id}:transfer",
                     units=round(transferred / (1024 ** 3), 6), unit="GB_in",
                     estimated=_transfer_cost(transferred),
                     metadata={"clips": stored, "bytes": transferred})
    _close_session(project.get("session_id"),
                   "completed" if final == "completed" else
                   ("partially_completed" if final == "partially_completed" else "failed"))

    record_usage(org_id=project["org_id"], provider="vizard", operation_type="clips_retrieved",
                 campaign_id=project.get("campaign_id"), session_id=project.get("session_id"),
                 actor_id=project.get("requested_by"),
                 request_reference=f"vizard:project:{project_id}",
                 units=float(stored), unit="clips",
                 metadata={"reported": len(state.clips), "failed": failed})
    audit("vizard_clips_stored", f"vizard project #{project_id}",
          f"{stored} stored, {failed} failed")
    return {"project_id": project_id, "stored": stored, "failed": failed, "status": final}


def _store_clip(project: dict, clip: vizard.Clip, local: Path) -> dict:
    """Store one downloaded clip and register it as a probed media asset.

    Every byte goes through `storage.save_path`, which derives the key, enforces the extension
    allow-list, checks the MP4 signature and computes the SHA-256 in the same pass. Nothing here
    talks to S3 directly, so a deployment that moves the media backend moves this too and the
    media library keeps one source of truth.
    """
    try:
        probe = video.probe_media(local)
    except Exception as exc:  # noqa: BLE001 - metadata is not worth the clip
        log.warning("ffprobe unavailable for vizard clip %s: %s", clip.external_clip_id,
                    type(exc).__name__)
        probe = {}

    stored = storage.save_path(
        local, org_id=project["org_id"], kind="clip",
        filename=f"vizard-{project['id']}-{clip.external_clip_id}.mp4")

    return one("""INSERT INTO media_assets
                    (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                     storage_key, width, height, duration_s, video_codec, audio_codec, probe,
                     uploaded_by)
                  VALUES (%s,'video','generated','vizard',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                  RETURNING *""",
               (project["org_id"], stored.filename, stored.mime, stored.bytes, stored.sha256,
                stored.key, probe.get("width"), probe.get("height"),
                probe.get("duration_s") or clip.duration_seconds,
                probe.get("video_codec"), probe.get("audio_codec"),
                json.dumps(probe.get("raw")) if probe.get("raw") else None,
                project.get("requested_by")))


# ---------------------------------------------------------------------------------------------
# preparing a recording for clipping
# ---------------------------------------------------------------------------------------------
#
# THE CONTAINER MISMATCH, AND WHY IT GETS A JOB RATHER THAN A WORKAROUND.
#
# OBS records Matroska by default and does so for a good reason: an `.mp4` truncated by a crash
# is unplayable, while an `.mkv` is readable up to the point it stopped. Vizard, meanwhile,
# documents `videoType=1` as accepting mp4, 3gp, avi and mov -- and not mkv.
#
# So the headline workflow, "record a walkthrough and clip it", crosses a container boundary.
# Three ways to deal with that, and only one of them is honest:
#
#   Tell the operator to reconfigure OBS to write mp4. This trades their crash safety for our
#   convenience, and requirement 2.9 forbids changing their OBS anyway.
#
#   Tell the operator to re-export by hand. That is a manual step in the middle of an
#   "integrated" pipeline, which is the thing this feature exists to remove.
#
#   Remux it ourselves. Matroska and MP4 can hold the same H.264/AAC streams, so this is a
#   container rewrite with `-c copy` -- no re-encode, no quality loss, seconds of CPU rather
#   than minutes. FFmpeg already lives on the media worker, so there is nowhere new to put it.
#
# It is a job and not an inline step because it needs FFmpeg, which the 2 GB API host
# deliberately does not have. The remux produces a *second* asset rather than replacing the
# first: the original recording is the master an operator may still want, and silently
# substituting a derived file for it would lose that.

#: Containers that can be stream-copied into MP4. Deliberately narrow: these are the ones whose
#: codecs are routinely MP4-compatible. A format outside this set needs a real transcode, which
#: is a different cost and a different conversation.
REMUXABLE_TO_MP4: tuple[str, ...] = (".mkv", ".mov", ".webm")


def needs_remux_for_clipping(asset: dict) -> bool:
    """Whether this asset must be remuxed before Vizard will accept it."""
    from pathlib import Path as _Path

    extension = _Path(asset.get("filename") or "").suffix.lower().lstrip(".")
    return bool(extension) and extension not in vizard.SUBMITTABLE_EXTENSIONS


def prepare_for_clipping(asset_id: int, org_id: int, actor_id: int | None = None) -> dict:
    """Queue a container remux so a recording can be submitted for clipping.

    Idempotent by asset, so pressing the button twice does not queue two FFmpeg runs.
    """
    asset = one("""SELECT * FROM media_assets
                    WHERE id = %s AND org_id = %s AND kind = 'video'""", (asset_id, org_id))
    if asset is None:
        raise HTTPException(404, "No such video in this organisation's media library.")
    if not needs_remux_for_clipping(asset):
        raise HTTPException(400, "This video is already in a container Vizard accepts.")
    from pathlib import Path as _Path

    extension = _Path(asset["filename"]).suffix.lower()
    if extension not in REMUXABLE_TO_MP4:
        raise HTTPException(
            400, f"{extension} cannot be stream-copied into MP4. Re-export this recording as "
                 f"H.264/AAC in an MP4 container.")

    existing = one("""SELECT * FROM media_assets
                       WHERE org_id = %s AND provider = %s
                         AND probe -> 'remuxed_from' = %s::jsonb""",
                   (org_id, asset["provider"], json.dumps(asset_id)))
    if existing is not None:
        return {"asset_id": existing["id"], "already_prepared": True}

    jobs.enqueue("creative_remux", {"asset_id": asset_id}, org_id=org_id,
                 idempotency_key=f"creative:remux:{asset_id}", max_attempts=3)
    audit("creative_remux_queued", f"asset #{asset_id}", asset["filename"])
    return {"asset_id": asset_id, "queued": True}


@jobs.handler("creative_remux")
def remux_job(job: dict) -> dict:
    """Rewrite a recording's container to MP4 without re-encoding it.

    `-c copy` is the whole point: the streams are carried across untouched, so there is no
    generation loss and the cost is proportional to the file size rather than to its duration.
    A re-encode here would be minutes of worker CPU and a visibly worse clip.
    """
    import subprocess
    import tempfile as _tempfile
    from pathlib import Path as _Path

    asset_id = int(job["payload"]["asset_id"])
    asset = one("SELECT * FROM media_assets WHERE id = %s", (asset_id,))
    if asset is None:
        return {"skipped": "asset is gone"}
    if not needs_remux_for_clipping(asset):
        return {"skipped": "already submittable"}

    ok, why = video.ffmpeg_available()
    if not ok:
        # Raised rather than returned, so the job retries on a host that has FFmpeg. On a
        # single-host deployment with no worker this fails visibly, which is the correct
        # outcome: the work genuinely cannot be done here.
        raise RuntimeError(f"This host cannot remux: {why}")

    with _tempfile.TemporaryDirectory() as tmp:
        source = storage.fetch_to(asset["storage_key"], _Path(tmp) / "source")
        target = _Path(tmp) / "remuxed.mp4"
        # `-movflags +faststart` so the provider can begin reading before the whole file lands,
        # which is what it is fetching the file over HTTP to do.
        subprocess.run(
            [video.shutil.which("ffmpeg"), "-nostdin", "-y", "-i", str(source),
             "-c", "copy", "-movflags", "+faststart", str(target)],
            check=True, capture_output=True, timeout=1800)
        try:
            probe = video.probe_media(target)
        except Exception:  # noqa: BLE001 - metadata is not worth the file
            probe = {}
        stored = storage.save_path(
            target, org_id=asset["org_id"], kind="clipsource",
            filename=_Path(asset["filename"]).with_suffix(".mp4").name)

    raw = probe.get("raw") or {}
    # `remuxed_from` is what makes `prepare_for_clipping` idempotent and what lets the library
    # show an operator where a derived file came from.
    raw["remuxed_from"] = asset_id
    new_asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key, width, height, duration_s, video_codec, audio_codec,
                          probe, uploaded_by)
                       VALUES (%s,'video','generated',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING *""",
                    (asset["org_id"], asset["provider"], stored.filename, stored.mime,
                     stored.bytes, stored.sha256, stored.key, probe.get("width"),
                     probe.get("height"), probe.get("duration_s") or asset["duration_s"],
                     probe.get("video_codec"), probe.get("audio_codec"), json.dumps(raw),
                     asset["uploaded_by"]))
    record_usage(org_id=asset["org_id"], provider="ffmpeg", operation_type="remux",
                 request_reference=f"creative:remux:{asset_id}",
                 units=round(stored.bytes / (1024 ** 3), 6), unit="GB_processed",
                 metadata={"from_asset": asset_id, "to_asset": new_asset["id"]})
    audit("creative_remuxed", f"asset #{asset_id}", f"to asset #{new_asset['id']}")
    return {"from_asset": asset_id, "asset_id": new_asset["id"], "bytes": stored.bytes}


# ---------------------------------------------------------------------------------------------
# local clip extraction -- the free provider, beside Vizard rather than instead of it
# ---------------------------------------------------------------------------------------------
#
# WHY THIS REUSES THE VIZARD TABLES RATHER THAN GETTING ITS OWN.
#
# `vizard_projects.provider` was declared `TEXT NOT NULL DEFAULT 'vizard'` with no CHECK, which
# was a bet that a second clipping provider would arrive. It has. A local run is the same row
# shape, the same status vocabulary and the same `vizard_clips` children, so the listing, the
# detail page, the clip-to-draft action and the composer all pick it up without being told a
# second provider exists. A parallel `localclip_projects` table would have duplicated every one
# of those surfaces to no purpose.
#
# ONE JOB, NOT A CHAIN. The Vizard chain is submit/poll/fetch because the work happens on
# somebody else's computer and the state between steps is the thing that survives a crash. Here
# the work is local and sequential, so a single job that transcribes, selects and cuts is both
# simpler and more honest about what is happening. It is `localclip_run`, it is a HEAVY kind,
# and a crash costs the run rather than money.
#
# NOTHING BILLABLE, AND THE LEDGER STILL GETS A ROW. Local clipping spends worker CPU, which is
# a real cost that is already paid for. It records against provider 'ffmpeg' -- already in the
# usage vocabulary for exactly this -- with an estimated cost of None rather than zero, because
# "we do not meter our own CPU" is not the same claim as "this was free".

def create_local_project(*, org_id: int, asset_id: int, actor_id: int,
                         campaign_id: int | None = None, aspect_ratio: str = "",
                         target_seconds: int | None = None, max_clip_number: int | None = None,
                         autostart: bool = True) -> dict:
    """Record a local clipping run and queue it. Nothing runs here.

    Validation happens now rather than in the job so an operator learns about an unprobed asset
    or an over-length recording on the form. The checks are different from Vizard's and
    deliberately so: there is no container restriction, because FFmpeg reads what OBS writes and
    this never uploads anywhere, so the remux that Vizard needs is simply not required.
    """
    asset = one("""SELECT * FROM media_assets
                    WHERE id = %s AND org_id = %s AND kind = 'video'""", (asset_id, org_id))
    if asset is None:
        raise HTTPException(404, "No such video in this organisation's media library.")
    if asset["probe"] is None or not asset["duration_s"]:
        raise HTTPException(
            400, "This video has not been probed yet, so its duration is unknown and the "
                 "selector cannot plan clips. The probe runs on the media worker shortly after "
                 "upload; try again once it has.")
    duration = float(asset["duration_s"])
    ceiling = localclip.max_source_seconds()
    if duration > ceiling:
        raise HTTPException(
            400, f"This recording is {duration / 60:.0f} minutes and the local selector accepts "
                 f"up to {ceiling / 60:.0f}. Transcription is roughly real time on the worker's "
                 f"CPU, so a longer source would hold it for hours. Raise "
                 f"LOCALCLIP_MAX_SOURCE_SECONDS or clip a shorter export.")
    aspect = aspect_ratio if aspect_ratio in localclip.ASPECTS else localclip.DEFAULT_ASPECT

    # `local_clipping`, added to the vocabulary by 024. Deliberately not 'vizard_clipping',
    # which would name a paid provider that was not used, and not 'ffmpeg_composition', which
    # means assembling a cut from several clips and is the composer's job rather than this one.
    # `["id"]` because `open_session` returns the whole row, not an id. Without it the dict
    # reaches psycopg as a parameter and the insert fails with "cannot adapt type 'dict'",
    # which is how this was found.
    session = open_session(org_id=org_id, source_type="local_clipping", provider="ffmpeg",
                           user_id=actor_id, campaign_id=campaign_id,
                           configuration={"selector": "localclip"})
    session_id = session["id"]
    project = one("""INSERT INTO vizard_projects
                       (org_id, campaign_id, session_id, source_media_asset_id, requested_by,
                        provider, status, mode, language, configuration,
                        source_duration_seconds, clips_expected)
                     VALUES (%s,%s,%s,%s,%s,'localclip','queued','clipping',%s,%s::jsonb,%s,%s)
                     RETURNING *""",
                  (org_id, campaign_id, session_id, asset_id, actor_id,
                   os.getenv("LOCALCLIP_LANGUAGE", "").strip() or "en",
                   json.dumps({
                       "provider": "localclip",
                       "aspect_ratio": aspect,
                       "target_seconds": int(target_seconds or localclip.target_seconds()),
                       "max_clips": int(max_clip_number or localclip.max_clips()),
                       "model": localclip.model_name(),
                       "selector": "heuristic/no-llm",
                   }),
                   duration, int(max_clip_number or localclip.max_clips())))
    # `user=` explicitly, from the actor this function was given, rather than letting `audit`
    # read the request contextvar. This function is called directly by jobs and by tests as well
    # as from a route, and the contextvar outlives the request that set it: in a long-lived
    # process it can still name a user who has since been deleted, which is a foreign-key
    # violation on `audit_log` that fails the whole operation.
    #
    # `draft_from_clip` has the same note for the same reason. An audit row attributed to
    # ambient state rather than to the actor the caller named is the wrong row anyway.
    audit("localclip_project_created", f"localclip project #{project['id']}",
          f"asset #{asset_id}, {duration:.0f}s, {aspect}", user={"id": actor_id})
    if autostart:
        jobs.enqueue("localclip_run", {"project_id": project["id"]}, org_id=org_id,
                     idempotency_key=f"localclip:project:{project['id']}:run",
                     max_attempts=2)
    return project


@jobs.handler("localclip_run")
def local_run_job(job: dict) -> dict:
    """Transcribe one recording, choose highlights, cut them, register them as media assets.

    THE CLAIM IS CONDITIONAL AND THE GUARD IS A CONDITIONAL UPDATE, the same shape the Vizard
    submit uses: `SET status='processing' WHERE status='queued'` means two workers racing past
    the idempotency key cannot both proceed, because only one UPDATE matches. There is no money
    at stake here, but there is an hour of a single worker's CPU, and two runs of it would
    starve everything else in the heavy queue.

    `max_attempts=2` rather than 3: a failure here is usually a missing model, a missing FFmpeg
    or a source FFmpeg cannot read, and none of those is fixed by trying again. The second
    attempt exists for the genuinely transient case of the worker being killed mid-run.
    """
    project_id = int(job["payload"]["project_id"])
    claimed = one("""UPDATE vizard_projects
                        SET status = 'processing', submitted_at = now(), updated_at = now()
                      WHERE id = %s AND status = 'queued' AND provider = 'localclip'
                      RETURNING *""", (project_id,))
    if claimed is None:
        return {"skipped": "not queued, or not a local project"}

    ok, problems = localclip.ready()
    if not ok:
        _terminal(claimed, "blocked", " ".join(problems)[:2000])
        return {"blocked": problems}

    asset = one("SELECT * FROM media_assets WHERE id = %s",
                (claimed["source_media_asset_id"],))
    if asset is None:
        _terminal(claimed, "failed",
                  "The source recording has been deleted, so there is nothing to clip.")
        return {"failed": "source asset gone"}

    config = claimed["configuration"] or {}
    aspect = str(config.get("aspect_ratio") or localclip.DEFAULT_ASPECT)
    stored_count = 0
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            source = storage.fetch_to(asset["storage_key"], tmpdir / asset["filename"])
            segments = localclip.transcribe(Path(source))
            if not segments:
                _terminal(claimed, "failed",
                          "No speech was transcribed from this recording, so there is nothing "
                          "to select clips from. A screen recording with no narration cannot be "
                          "clipped by this selector.")
                return {"failed": "no speech"}
            highlights = localclip.select_highlights(
                segments,
                target=int(config.get("target_seconds") or localclip.target_seconds()),
                limit=int(config.get("max_clips") or localclip.max_clips()))
            if not highlights:
                _terminal(claimed, "failed",
                          "Speech was transcribed but no passage reached the minimum clip "
                          "length. Lower LOCALCLIP_MIN_SECONDS or use a longer recording.")
                return {"failed": "no highlights"}
            q("UPDATE vizard_projects SET clips_expected = %s, status = 'retrieving', "
              "updated_at = now() WHERE id = %s", (len(highlights), project_id))
            for index, highlight in enumerate(highlights, start=1):
                destination = tmpdir / f"clip-{index:02d}.mp4"
                try:
                    localclip.cut(Path(source), destination, highlight, aspect)
                except Exception as exc:  # noqa: BLE001 - one clip must not lose the rest
                    log.warning("localclip: cut %s of project %s failed: %s", index,
                                project_id, exc)
                    _record_local_clip_failure(claimed, index, highlight, str(exc))
                    continue
                _store_local_clip(claimed, index, highlight, destination)
                stored_count += 1
    except Exception as exc:  # noqa: BLE001
        _terminal(claimed, "failed", f"{type(exc).__name__}: {exc}"[:2000])
        raise

    # Recorded with estimated=None, never 0. Worker CPU is a real cost that this system does not
    # meter, and a zero would state that the run was free.
    record_usage(org_id=claimed["org_id"], provider="ffmpeg",
                 operation_type="local_clips_extracted",
                 campaign_id=claimed["campaign_id"], session_id=claimed["session_id"],
                 actor_id=claimed["requested_by"],
                 model_or_service=f"localclip/{config.get('model') or 'base'}",
                 request_reference=f"localclip:project:{project_id}",
                 units=float(claimed["source_duration_seconds"] or 0), unit="source_second",
                 estimated=None,
                 metadata={"clips": stored_count, "aspect_ratio": aspect})

    expected = len(highlights)
    status = ("completed" if stored_count == expected
              else "partially_completed" if stored_count else "failed")
    q("""UPDATE vizard_projects
            SET status = %s, clips_stored = %s, completed_at = now(), updated_at = now(),
                error = CASE WHEN %s = 0 THEN 'Every clip failed to cut. The recording may be '
                                              'unreadable by FFmpeg.' ELSE error END
          WHERE id = %s""", (status, stored_count, stored_count, project_id))
    _close_session(claimed["session_id"], "completed" if stored_count else "failed")
    return {"project_id": project_id, "clips": stored_count, "expected": expected}


def _store_local_clip(project: dict, index: int, highlight, local: Path) -> dict:
    """Store one locally cut clip as a probed media asset and a `vizard_clips` row.

    `provider = 'localclip'`, which 024 added to the vocabulary. Specifically not 'vizard': that
    would claim a paid provider produced it and make the library's provenance filter lie about
    what was bought.

    `external_clip_id` is derived from the project and the index rather than random, so a
    re-run writes the row it already wrote instead of a duplicate -- the same reason the Vizard
    retrieval keys on the provider's clip id.
    """
    try:
        probe = video.probe_media(local)
    except Exception as exc:  # noqa: BLE001 - metadata is not worth the clip
        log.warning("ffprobe unavailable for local clip %s of project %s: %s", index,
                    project["id"], type(exc).__name__)
        probe = {}
    stored = storage.save_path(
        local, org_id=project["org_id"], kind="clip",
        filename=f"localclip-{project['id']}-{index:02d}.mp4")
    asset = one("""INSERT INTO media_assets
                     (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                      storage_key, width, height, duration_s, video_codec, audio_codec, probe,
                      uploaded_by)
                   VALUES (%s,'video','generated','localclip',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING *""",
                (project["org_id"], stored.filename, stored.mime, stored.bytes, stored.sha256,
                 stored.key, probe.get("width"), probe.get("height"),
                 probe.get("duration_s") or highlight.seconds,
                 probe.get("video_codec"), probe.get("audio_codec"),
                 json.dumps(probe.get("raw")) if probe.get("raw") else None,
                 project.get("requested_by")))
    config = project["configuration"] or {}
    return one("""INSERT INTO vizard_clips
                    (org_id, vizard_project_id, media_asset_id, external_clip_id, title,
                     duration_seconds, aspect_ratio, captions_metadata, status, metadata,
                     stored_at)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,'stored',%s::jsonb, now())
                  ON CONFLICT (vizard_project_id, external_clip_id) DO UPDATE
                    SET media_asset_id = EXCLUDED.media_asset_id, status = 'stored',
                        stored_at = now()
                  RETURNING *""",
               (project["org_id"], project["id"], asset["id"], f"local-{index:02d}",
                highlight.title[:300], round(highlight.seconds, 3),
                str(config.get("aspect_ratio") or localclip.DEFAULT_ASPECT),
                json.dumps(localclip.captions_metadata(highlight)),
                json.dumps({"start_seconds": highlight.start, "end_seconds": highlight.end,
                            "score": highlight.score})))


def _record_local_clip_failure(project: dict, index: int, highlight, error: str) -> None:
    """Record a clip that could not be cut, so a partial run says which part failed."""
    q("""INSERT INTO vizard_clips
           (org_id, vizard_project_id, external_clip_id, title, duration_seconds,
            aspect_ratio, status, last_error)
         VALUES (%s,%s,%s,%s,%s,%s,'failed',%s)
         ON CONFLICT (vizard_project_id, external_clip_id) DO UPDATE
           SET status = 'failed', last_error = EXCLUDED.last_error""",
      (project["org_id"], project["id"], f"local-{index:02d}", highlight.title[:300],
       round(highlight.seconds, 3),
       str((project["configuration"] or {}).get("aspect_ratio") or localclip.DEFAULT_ASPECT),
       error[:2000]))


@jobs.handler("vizard_sweep")
def vizard_sweep_job(_job: dict) -> dict:
    """Fail projects stranded mid-submission.

    A row in `submitted` older than the job lease is one whose worker died between calling the
    provider and recording the project id. It is moved to `failed` and **not** to `queued`,
    deliberately: the provider may already have consumed the account's minutes, and requeueing
    would spend them again to recover from our crash. The error says exactly that, so an operator
    reconciles against the Vizard workspace instead of the application guessing.
    """
    stranded = q("""UPDATE vizard_projects
                       SET status = 'failed', completed_at = now(), updated_at = now(),
                           error = 'A worker stopped between calling Vizard and recording the '
                                   'project id, so this submission cannot be tracked. It may '
                                   'already have consumed account minutes -- check the Vizard '
                                   'workspace before resubmitting.'
                     WHERE status = 'submitted'
                       AND submitted_at < now() - make_interval(mins => %s)
                 RETURNING id, session_id""", (max(2, jobs.LEASE_MINUTES),))
    for row in stranded:
        _close_session(row["session_id"], "failed")
    return {"stranded_failed": len(stranded)}


# ---------------------------------------------------------------------------------------------
# Adobe Express: the manual import path
# ---------------------------------------------------------------------------------------------

@jobs.handler("adobe_asset_import")
def adobe_import_job(job: dict) -> dict:
    """Probe an imported design and fold its dimensions onto the session row.

    A job rather than inline work for the same reason the OBS finalise step is: reading an
    image's dimensions needs ffprobe, which the API host deliberately does not have.
    """
    payload = job["payload"] or {}
    session_id = payload.get("session_id")
    asset_id = payload.get("asset_id")
    if not (session_id and asset_id):
        return {"skipped": "missing ids"}
    asset = one("SELECT id, org_id, width, height, bytes, probe FROM media_assets WHERE id = %s",
                (asset_id,))
    if asset is None:
        return {"skipped": "asset is gone"}
    q("""UPDATE adobe_express_sessions
            SET metadata = metadata || %s::jsonb, updated_at = now()
          WHERE id = %s AND org_id = %s""",
      (json.dumps({"width": asset["width"], "height": asset["height"],
                   "bytes": asset["bytes"]}), session_id, asset["org_id"]))
    return {"session_id": session_id, "asset_id": asset_id}


def brand_kit(org_id: int) -> dict:
    """The organisation's brand kit, normalised, creating the skeleton on first read.

    Created lazily rather than seeded by the migration, because a kit belongs to an
    organisation that may not exist when the migration runs and because an empty row is
    indistinguishable from no row for every reader.
    """
    row = one("SELECT * FROM adobe_brand_kits WHERE org_id = %s AND is_default", (org_id,))
    if row is None:
        row = one("""INSERT INTO adobe_brand_kits (org_id, kit) VALUES (%s, %s)
                     ON CONFLICT DO NOTHING RETURNING *""",
                  (org_id, json.dumps(adobe_express.DEFAULT_BRAND_KIT)))
        if row is None:
            row = one("SELECT * FROM adobe_brand_kits WHERE org_id = %s AND is_default",
                      (org_id,))
    normalised = adobe_express.normalise_kit((row or {}).get("kit"))
    return {"row": row, "kit": normalised, "gaps": adobe_express.brand_kit_gaps(normalised)}


# ---------------------------------------------------------------------------------------------
# usage rollup
# ---------------------------------------------------------------------------------------------

def budget_alerts(org_id: int) -> list[dict]:
    """Budgets at or over their alert threshold, with the numbers behind each one.

    Extracted from the usage page because the page was the only caller and a warning nobody is
    sent is a warning nobody sees. An operator who does not open `/admin/creative/usage` today
    learns about an overrun when the refusals start, which is the wrong order: the whole point
    of a threshold below the ceiling is to arrive before the work stops.

    Returns dicts rather than strings so `usage_sweep_job` can build a dedupe key from the parts
    and the page can render the message.
    """
    out: list[dict] = []
    for b in q("""SELECT b.*, c.title AS campaign_title FROM creative_budgets b
                    LEFT JOIN video_projects c ON c.id = b.campaign_id
                   WHERE b.org_id = %s ORDER BY b.provider, b.campaign_id NULLS FIRST""",
               (org_id,)):
        if b["monthly_usd"] is None or not b["enabled"]:
            continue
        ceiling = float(b["monthly_usd"])
        if ceiling <= 0:
            continue
        spent = month_to_date_estimate(org_id, b["provider"], b["campaign_id"])
        if spent < ceiling * float(b["alert_at"]):
            continue
        where = b["campaign_title"] or "organisation-wide"
        out.append({
            "provider": b["provider"],
            "campaign_id": b["campaign_id"],
            "where": where,
            "spent": spent,
            "ceiling": ceiling,
            "exceeded": spent >= ceiling,
            "message": (f"{b['provider']} ({where}) is at ${spent:.2f} of ${ceiling:.2f}."),
        })
    return out


def _budget_audience(org_id: int) -> set[int]:
    """Who hears about a budget. Admins and owners only.

    A cost ceiling is an administrative concern: an editor cannot change a budget, so telling
    them it is nearly spent is a notification they can do nothing with. The usage page stays
    readable by `viewer` -- seeing spend and being paged about it are different things.
    """
    return {r["id"] for r in q("""SELECT id FROM users
                                   WHERE org_id = %s AND active
                                     AND role IN ('admin', 'owner')""", (org_id,))}


@jobs.handler("creative_usage_alert")
def usage_alert_job(_job: dict) -> dict:
    """Notify administrators about budgets at their alert threshold.

    DEDUPED PER ORG, PROVIDER, CAMPAIGN, MONTH AND SIDE OF THE CEILING, which is what makes this
    bearable to receive. A sweep that ran daily and notified unconditionally would send the same
    sentence every morning until the month ended, and the fourth one is noise that teaches
    people to ignore the first.

    Crossing the ceiling sends a second notification even though the threshold already sent one,
    because "approaching" and "refusing new work" are different facts and the second is the one
    that explains why a job stopped.
    """
    sent = 0
    for org in q("SELECT id FROM organisations ORDER BY id"):
        alerts = budget_alerts(org["id"])
        if not alerts:
            continue
        audience = _budget_audience(org["id"])
        if not audience:
            continue
        for alert in alerts:
            stage = "exceeded" if alert["exceeded"] else "approaching"
            rows = notify.notify(
                sorted(audience),
                # `system` rather than `content`: this is an operational condition that only an
                # administrator can act on, not a piece of content to review. The audience is
                # already restricted to admins and owners for the same reason.
                category="system", kind="creative_budget",
                title=(f"{alert['provider']} budget {stage}: "
                       f"${alert['spent']:.2f} of ${alert['ceiling']:.2f}"),
                body=(f"{alert['message']} "
                      + ("New billable work for this provider is being refused."
                         if alert["exceeded"]
                         else "This is the alert threshold, not the ceiling; work continues.")),
                link="/admin/creative/usage",
                entity_type="creative_budget",
                entity_id=f"{alert['provider']}:{alert['campaign_id'] or 'org'}",
                dedupe_key=(f"creative_budget:{org['id']}:{alert['provider']}:"
                            f"{alert['campaign_id'] or 'org'}:{_now():%Y-%m}:{stage}"),
                org_id=org["id"])
            sent += len(rows)
    return {"notifications_sent": sent}


@jobs.handler("creative_usage_rollup")
def usage_rollup_job(_job: dict) -> dict:
    """Emit storage usage for the current month, which nothing else measures.

    The provider ledger records what providers charge for. Storage and transfer are ours, and
    nobody writes a row for them at the moment a file is stored -- so this sweep measures them
    from the library itself. One row per organisation per month, keyed by a reference that makes
    a second run of the same month an update rather than a duplicate.
    """
    emitted = 0
    for org in q("SELECT id FROM organisations ORDER BY id"):
        totals = one("""SELECT coalesce(sum(bytes), 0) AS bytes, count(*) AS assets
                          FROM media_assets WHERE org_id = %s""", (org["id"],)) or {}
        reference = f"storage:{org['id']}:{_now():%Y-%m}"
        existing = one("""SELECT id FROM creative_provider_usage
                           WHERE org_id = %s AND provider = 'storage'
                             AND request_reference = %s""", (org["id"], reference))
        gigabytes = round(float(totals.get("bytes") or 0) / (1024 ** 3), 4)
        if existing is not None:
            q("""UPDATE creative_provider_usage
                    SET units_consumed = %s,
                        usage_metadata = usage_metadata || %s::jsonb
                  WHERE id = %s""",
              (gigabytes, json.dumps({"assets": int(totals.get("assets") or 0)}),
               existing["id"]))
            continue
        record_usage(org_id=org["id"], provider="storage", operation_type="month_snapshot",
                     request_reference=reference, units=gigabytes, unit="GB_stored",
                     metadata={"assets": int(totals.get("assets") or 0)})
        emitted += 1
    return {"organisations_rolled_up": emitted}


@router.post("/creative/sweep", dependencies=[Depends(require_key)])
def sweep_route():
    """The periodic trigger n8n calls, in the shape `tasks.py`'s deadline sweep already uses.

    Enqueues rather than running inline: a sweep that ran here would do its work inside n8n's
    HTTP request, and the upload-staging cleanup touches the filesystem of whichever host
    answered rather than the worker that owns it.
    """
    # `creative_usage_alert` runs after the rollup rather than beside it, and the order is the
    # point: the rollup writes this month's storage figure into the ledger, and the alert reads
    # the ledger to decide whether a budget has been reached. Alerting first would compare
    # against yesterday's total. Both are cheap indexed reads, so neither is a heavy kind.
    kinds = ("obs_sweep", "vizard_sweep", "creative_usage_rollup", "creative_usage_alert")
    for kind in kinds:
        jobs.enqueue(kind, {}, org_id=1,
                     idempotency_key=f"creative:sweep:{kind}:{_now():%Y%m%d%H%M}",
                     max_attempts=1)
    return {"queued": len(kinds)}


# ---------------------------------------------------------------------------------------------
# feeding the FFmpeg stage
# ---------------------------------------------------------------------------------------------

# ---------------- a clip becomes a reviewable draft ----------------
#
# WHY THIS IS THE STEP THAT WAS MISSING.
#
# `vizard_fetch` stored clips as media assets and stopped. The clips sat in the library and
# nothing carried them towards an audience, so the chain ended one step short of the thing it
# exists for. This module even named the destination in a docstring -- `publishing.create_item`
# -- and never called it.
#
# THE COPY IS FREE, AND THAT IS A DELIBERATE CHOICE RATHER THAN A LIMITATION.
#
# Vizard already returns a headline and a transcript for every clip, paid for by the clipping
# submission that produced it. Asking a language model to rewrite them would spend credit per
# clip to restate text this system already has, on a draft a human is about to edit anyway.
# So the draft is assembled from the provider's own words: the headline as the opening line,
# the transcript as the body. No model call, no tokens, no per-clip cost.
#
# WHAT THAT MEANS FOR WHOEVER REVIEWS IT. The result is raw material, not finished copy -- a
# transcript is speech, and speech reads badly as a caption. That is acceptable precisely
# because of where it lands: `publishing.create_item` creates the item as `preparing`, and there
# is no code path from `preparing` to `published` that does not pass a person. The draft is a
# head start on editing, and the UI says so rather than implying the text is ready.
#
# THE COMPLIANCE GATE IS NOT BYPASSED. `create_item` runs `compliance.check()` over the body at
# creation and the approval step runs it again. Clip text is model-generated from a recording,
# which is exactly the material most likely to contain an unqualified performance claim, so it
# goes through the same fence as everything else.

#: How much transcript goes into the shared draft body. Generous, because `create_item` trims
#: per destination from `media.PLATFORM_SPECS` and a reviewer can cut but cannot invent: a body
#: that arrived pre-truncated to X's 280 characters would be useless for a Reddit post.
DRAFT_BODY_BUDGET = 1800

#: Destinations offered by default for a clip's shape. A 9:16 cut belongs on the vertical
#: surfaces and a 16:9 cut does not; offering every platform for every shape would make the
#: common case a chore and the wrong case easy.
DRAFT_DEFAULT_PLATFORMS: dict[str, tuple[str, ...]] = {
    "9:16": ("instagram", "youtube"),
    "1:1": ("instagram", "x"),
    "4:5": ("instagram",),
    "16:9": ("youtube", "x"),
}


def _sentence_trim(text: str, limit: int) -> str:
    """Trim to `limit` at a sentence boundary where there is one, otherwise at a word boundary.

    Mid-sentence truncation is what makes machine-assembled copy obviously machine-assembled,
    and a trailing half-sentence reads as a bug rather than as an editing task. Falling back to
    a word boundary matters for a transcript with no punctuation at all, which is common.
    """
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    window = flat[:limit]
    for mark in (". ", "! ", "? "):
        cut = window.rfind(mark)
        if cut >= limit // 2:
            return window[:cut + 1].strip()
    cut = window.rfind(" ")
    return (window[:cut] if cut >= limit // 2 else window).strip()


def draft_copy_from_clip(clip: dict, project: dict | None = None) -> tuple[str, str]:
    """A title and body for a clip's draft, from the provider's own text. No model call.

    Returns `(title, body)`. The title is Vizard's headline, which is written as a hook and is
    the closest thing to finished copy in the payload. The body opens with that same headline
    and continues into the transcript, because a caption that repeats the hook reads better
    than one that starts mid-thought.
    """
    captions = clip.get("captions_metadata") or {}
    headline = str(captions.get("title") or clip.get("title") or "").strip()
    transcript = str(captions.get("transcript") or "").strip()
    source = (project or {}).get("source_filename") or ""
    title = headline or (f"{source} clip {clip.get('external_clip_id')}".strip()
                         or f"Clip {clip.get('id')}")
    parts = [p for p in (headline, _sentence_trim(transcript, DRAFT_BODY_BUDGET)) if p]
    return title[:300], "\n\n".join(parts)


def draft_platforms_for(clip: dict) -> tuple[str, ...]:
    """The destinations to pre-select for this clip, filtered to ones this build knows."""
    wanted = DRAFT_DEFAULT_PLATFORMS.get(clip.get("aspect_ratio") or "", ("youtube",))
    return tuple(p for p in wanted if p in media.PLATFORM_SPECS)


def draft_from_clip(clip_id: int, org_id: int, *, platforms, actor) -> dict:
    """Turn one stored clip into a reviewable draft, at most once.

    Refuses rather than duplicating when the clip already has a draft. The duplicate guard is
    `uq_vizard_clips_content_item` in the database as well as the check here, because this is
    reached from a button: two clicks arriving together would both pass a read-then-write check
    and the second insert is what the unique index refuses. Two drafts of one clip could be
    separately approved and separately published, which is how one clip becomes two posts.
    """
    # `source_filename` comes from the source asset rather than from `vizard_projects`, which
    # holds `source_media_asset_id` and no filename. It is only a fallback for the draft title
    # when the provider returned no headline, so the join is LEFT: a submission whose source row
    # was deleted must still be draftable from its clips, which were paid for.
    clip = one("""SELECT k.*, s.filename AS source_filename, p.campaign_id,
                         p.id AS project_id
                    FROM vizard_clips k
                    JOIN vizard_projects p ON p.id = k.vizard_project_id
                    LEFT JOIN media_assets s ON s.id = p.source_media_asset_id
                   WHERE k.id = %s AND k.org_id = %s""", (clip_id, org_id))
    if clip is None:
        raise HTTPException(404, "No such clip.")
    if clip["status"] != "stored" or not clip["media_asset_id"]:
        raise HTTPException(
            400, "This clip is not stored yet, so there is nothing to attach to a draft. A clip "
                 "becomes storable when the retrieval job has downloaded it.")
    if clip["content_item_id"]:
        raise HTTPException(
            400, f"This clip already has draft #{clip['content_item_id']}. Edit that draft "
                 f"rather than creating a second one, or delete it to start again.")

    title, body = draft_copy_from_clip(clip, clip)
    # `asset_id` only, never also `video_project_id`. `social_content_items_one_source` permits
    # at most one of asset / video project / draft, and it is right to: the item's source is the
    # thing that publishes, and this item publishes the clip. Passing the campaign as well was
    # the first attempt and the constraint refused it, which is the constraint doing its job.
    #
    # Campaign attribution is not lost by this. It is reachable by join -- the clip knows its
    # Vizard project and that project knows its campaign -- and a join to the truth beats a
    # second copy of it on a row where it would also have broken an invariant.
    # The provenance goes on the approval trail rather than in the body, because the reviewer
    # needs to know the copy is unedited provider text and the *audience* must not be told how
    # the post was assembled. The body is what publishes; this note is not.
    #
    # Passed to `create_item` rather than inserted here, and that is not a style choice:
    # `publishing` is the only writer of `social_approvals`, because a module that could insert
    # a row there could insert one saying `approved`. The first version of this function wrote
    # the row directly and `test_no_creative_module_writes_a_publishing_target` caught it.
    item = publishing.create_item(
        org_id=org_id, creator=actor, title=title, body=body,
        platforms=list(platforms), asset_id=clip["media_asset_id"],
        note=(f"Drafted from Vizard clip {clip['external_clip_id']} using the provider's own "
              f"headline and transcript. No language model was used, so this copy is unedited "
              f"source text and needs an editor before approval."))

    updated = q("""UPDATE vizard_clips SET content_item_id = %s
                    WHERE id = %s AND content_item_id IS NULL""", (item["id"], clip_id))
    # `user=actor` explicitly rather than letting `audit` read the request contextvar. This
    # function already receives the actor, and depending on the contextvar instead would record
    # a NULL user whenever it is called from anywhere but a request -- a job, a shell, a test.
    # An audit row with no actor is the one shape an audit trail must not have.
    audit("creative.clip.drafted", str(clip_id),
          f"item #{item['id']} for {','.join(platforms)}", user=actor)
    return {"item_id": item["id"], "clip_id": clip_id, "claimed": bool(updated)}


def ready_clips_for_project(project_id: int) -> list[dict]:
    """Every stored creative clip for one campaign, in composition order.

    Order is deliberate and is the editorial point rather than an implementation detail: real
    product footage from OBS leads, because an explainer should open on the actual product;
    generated Veo scenes follow as atmosphere; Vizard cut-downs come last, because they are
    derived from material already in the cut and are the most expendable if the narration is
    shorter than the footage.

    Returns the `{"key": ..., "query": ...}` shape `video._visual_track` already consumes, so no
    FFmpeg code changes to accept a new source.
    """
    rows = q("""SELECT a.storage_key AS key, a.provider, a.duration_s,
                       coalesce(r.title, k.title, a.filename) AS label,
                       CASE a.provider WHEN 'obs' THEN 0 WHEN 'veo' THEN 1 ELSE 2 END AS rank,
                       coalesce(r.created_at, k.created_at, a.created_at) AS at
                  FROM media_assets a
                  LEFT JOIN obs_recordings r
                         ON r.media_asset_id = a.id AND r.campaign_id = %s
                  LEFT JOIN vizard_clips k ON k.media_asset_id = a.id
                  LEFT JOIN vizard_projects vp
                         ON vp.id = k.vizard_project_id AND vp.campaign_id = %s
                 WHERE a.kind = 'video'
                   AND a.provider IN ('obs', 'vizard')
                   AND (r.id IS NOT NULL OR vp.id IS NOT NULL)
                 ORDER BY rank, at, a.id""", (project_id, project_id))
    clips = [{"key": r["key"], "query": (r["label"] or "")[:120], "source": r["provider"]}
             for r in rows]

    # Veo scenes are owned by veostudio, which already answers this question for its own rows.
    # Imported inside the function for the reason `video._veo_clips` gives: a module-level
    # import would close a cycle, and a failure here must cost the Veo clips rather than the
    # whole list.
    try:
        from . import veostudio

        veo_clips = veostudio.ready_clips_for_project(project_id)
    except Exception:  # noqa: BLE001
        log.exception("creative: could not read Veo clips for project %s", project_id)
        veo_clips = []
    # OBS first, then Veo, then Vizard.
    obs = [c for c in clips if c.get("source") == "obs"]
    rest = [c for c in clips if c.get("source") != "obs"]
    return obs + list(veo_clips) + rest


# ---------------------------------------------------------------------------------------------
# the signed grant route
# ---------------------------------------------------------------------------------------------
#
# The one deliberately unauthenticated surface in this feature, and it is narrow by construction:
# one asset id, an expiry bound into an HMAC, a constant-time comparison, read-only, no listing
# and no range. It exists because a clipping provider fetches its source over HTTP and the
# alternative is proxying hundreds of megabytes through a 2 GB web host. Where S3 is the backend
# this route is never used -- `storage.signed_url` is preferred and the bytes never touch the
# application at all.

@router.get("/media/grant/{asset_id}")
def media_grant(asset_id: int, exp: int = 0, sig: str = ""):
    """Stream one asset to a bearer of a valid signature.

    Order matters: expiry before signature so an expired link is cheap to reject, and
    `compare_digest` for the signature so a timing side channel cannot be used to forge one. The
    response forbids sniffing, indexing and inline rendering, because the one consumer is a
    provider's fetcher and a browser that follows a leaked link should download rather than
    execute.
    """
    now = int(_now().timestamp())
    if not exp or exp < now:
        raise HTTPException(410, "This media link has expired.")
    if exp > now + 24 * 3600 + 60:
        # A signature valid for longer than any issuer here would mint. Refused rather than
        # honoured, so a key compromise cannot be turned into a permanent grant.
        raise HTTPException(400, "This media link's lifetime is longer than this system issues.")
    try:
        expected = _grant_signature(asset_id, exp)
    except HTTPException:
        raise HTTPException(404, "Not available.") from None
    if not sig or not hmac.compare_digest(expected, sig):
        # 404 rather than 403: an unauthenticated caller learns nothing about whether the asset
        # exists.
        raise HTTPException(404, "Not available.")

    asset = one("""SELECT id, org_id, filename, mime, bytes, storage_key
                     FROM media_assets WHERE id = %s""", (asset_id,))
    if asset is None:
        raise HTTPException(404, "Not available.")
    try:
        handle = storage.open_stream(asset["storage_key"])
    except storage.StorageError:
        raise HTTPException(410, "That file is no longer in storage.") from None

    audit("media_grant_served", f"asset #{asset_id}", f"{asset['bytes']} bytes")
    headers = {
        "Content-Disposition": f'attachment; filename="{asset["filename"].replace(chr(34), "")}"',
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex, nofollow",
        "Cache-Control": "private, no-store",
    }
    if asset["bytes"]:
        headers["Content-Length"] = str(asset["bytes"])

    def stream():
        try:
            while True:
                block = handle.read(1024 * 1024)
                if not block:
                    break
                yield block
        finally:
            handle.close()

    return StreamingResponse(stream(), media_type=asset["mime"], headers=headers)


# ---------------------------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------------------------

def _pill(status: str) -> str:
    return f'<span class="pill {STATUS_PILL.get(status, "")}">{esc(status)}</span>'


def _money(value, unknown: str = "unknown") -> str:
    """Render a cost, with None as the word and never as zero.

    The whole reason this helper exists: `f"${value or 0:.2f}"` is the bug it prevents, and it
    would have told an operator that a paid provider cost nothing.
    """
    if value is None:
        return f'<span class=muted>{unknown}</span>'
    return f"${float(value):.2f}"


def _provider_card(key: str, state: dict) -> str:
    rows = "".join(
        f'<tr><td class=muted>{esc(name)}</td>'
        f'<td>{"ok" if ok else "<b>missing</b>"}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc(why)}</td></tr>'
        for name, (ok, why) in state["capabilities"].items())
    status = ("ok" if state["connected"] else ("warn" if state["configured"] else ""))
    label = ("connected" if state["connected"]
             else ("not ready" if state["configured"] else "not configured"))
    return f"""<div class=card>
<div class=row><b>{esc(state['label'])}</b>
<span class="pill {status}">{esc(label)}</span></div>
<table>{rows}</table></div>"""


@router.get("/admin/creative", response_class=HTMLResponse)
def creative_overview(user=Depends(require_viewer), msg: str = "", error: str = ""):
    """The studio overview. `viewer`, so provider status and the spend trail are readable by
    anyone in the admin area -- a creative budget nobody can see is a budget nobody checks.
    Every billable action is gated on `editor` at its own route."""
    org_id = require_org()
    states = provider_states()

    projects = list_projects(org_id, 10)
    recordings = obsdevice.list_recordings(org_id, 10)
    designs = q("""SELECT s.*, a.filename, c.title AS campaign_title
                     FROM adobe_express_sessions s
                     LEFT JOIN media_assets a ON a.id = s.media_asset_id
                     LEFT JOIN video_projects c ON c.id = s.campaign_id
                    WHERE s.org_id = %s ORDER BY s.created_at DESC LIMIT 10""", (org_id,))
    sessions = q("""SELECT s.*, u.name AS who, c.title AS campaign_title
                      FROM creative_sessions s
                      LEFT JOIN users u ON u.id = s.user_id
                      LEFT JOIN video_projects c ON c.id = s.campaign_id
                     WHERE s.org_id = %s ORDER BY s.created_at DESC LIMIT 20""", (org_id,))
    running = one("""SELECT count(*) AS n FROM jobs
                      WHERE org_id = %s AND status IN ('queued', 'running')
                        AND kind LIKE 'vizard%%'""", (org_id,)) or {}
    failed = one("""SELECT count(*) AS n FROM jobs
                     WHERE org_id = %s AND status = 'failed'
                       AND (kind LIKE 'vizard%%' OR kind LIKE 'obs%%'
                            OR kind LIKE 'adobe%%')""", (org_id,)) or {}
    assets = one("""SELECT count(*) AS n FROM media_assets
                     WHERE org_id = %s AND provider IN ('obs','veo','vizard','adobe_express')""",
                 (org_id,)) or {}

    month = q("""SELECT provider, coalesce(sum(estimated_cost), 0) AS est,
                        count(*) FILTER (WHERE estimated_cost IS NULL) AS unpriced
                   FROM creative_usage_all
                  WHERE org_id = %s AND created_at >= date_trunc('month', now())
                  GROUP BY provider ORDER BY provider""", (org_id,))

    cards = "".join(_provider_card(k, states[k]) for k in
                    ("obs", "veo", "vizard", "adobe_express"))

    kpis = "".join(
        f'<div class="card kpi"><div class=l>{esc(label)}</div><div class=v>{value}</div></div>'
        for label, value in (
            ("Creative assets", int(assets.get("n") or 0)),
            ("Jobs in flight", int(running.get("n") or 0)),
            ("Failed jobs", int(failed.get("n") or 0)),
            ("Recordings", len(recordings)),
            ("Clip projects", len(projects)),
            ("Designs", len(designs)),
        ))

    project_rows = "".join(
        f'<tr><td>#{p["id"]}</td><td>{esc(p["source_filename"] or "")}</td>'
        f'<td>{_pill(p["status"])}</td>'
        f'<td class=muted>{p["clips_stored"]}/{p["clips_expected"] or "?"}</td>'
        f'<td class=muted>{_money(p["estimated_cost_usd"])}</td>'
        f'<td><a href="/admin/creative/vizard/{p["id"]}">open</a></td></tr>'
        for p in projects) or '<tr><td colspan=6 class=muted>No clipping projects yet.</td></tr>'

    recording_rows = "".join(
        f'<tr><td>#{r["id"]}</td><td>{esc(r["title"] or r["template_key"] or "untitled")}</td>'
        f'<td class=muted>{esc(r["device_name"] or "")}</td>'
        f'<td>{_pill(r["recording_status"])}'
        f'{" <span class=muted>" + esc(obsdevice.upload_progress(r)) + "</span>" if obsdevice.upload_progress(r) else ""}</td>'
        f'<td class=muted>{esc(str(r["duration_seconds"] or ""))}</td>'
        f'<td>{("<a href=/admin/media/" + str(r["media_asset_id"]) + ">asset</a>") if r["media_asset_id"] else "<span class=muted>-</span>"}</td></tr>'
        for r in recordings) or '<tr><td colspan=6 class=muted>No recordings yet.</td></tr>'

    design_rows = "".join(
        f'<tr><td>#{d["id"]}</td><td>{esc(d["design_kind"])}</td>'
        f'<td class=muted>{esc(d["origin_path"])}</td>'
        f'<td>{_pill(d["session_status"])}</td>'
        f'<td class=muted>{esc(d["campaign_title"] or "")}</td>'
        f'<td>{("<a href=/admin/media/" + str(d["media_asset_id"]) + ">asset</a>") if d["media_asset_id"] else "<span class=muted>-</span>"}</td></tr>'
        for d in designs) or '<tr><td colspan=6 class=muted>No designs imported yet.</td></tr>'

    history_rows = "".join(
        f'<tr><td class=muted>{esc(s["created_at"].strftime("%d %b %H:%M"))}</td>'
        f'<td>{esc(s["provider"])}</td><td>{esc(s["source_type"])}</td>'
        f'<td>{_pill(s["status"])}</td>'
        f'<td class=muted>{esc(s["who"] or "")}</td>'
        f'<td class=muted>{esc(s["campaign_title"] or "")}</td></tr>'
        for s in sessions) or '<tr><td colspan=6 class=muted>No creative activity yet.</td></tr>'

    month_rows = "".join(
        f'<tr><td>{esc(m["provider"])}</td><td>{_money(m["est"])}</td>'
        f'<td class=muted>{m["unpriced"]} unpriced operation(s)</td></tr>'
        for m in month) or '<tr><td colspan=3 class=muted>No usage this month.</td></tr>'

    flash = ""
    if msg:
        flash += f'<div class=flash>{esc(msg)}</div>'
    if error:
        flash += f'<div class=badbox>{esc(error)}</div>'

    body = f"""<h1>Creative production studio</h1>
{flash}
<p class=muted>Recording, generation, clipping and design, feeding the one media library and
the one approval queue this system already has. Nothing here publishes anything: a finished
asset goes to <a href="/admin/publishing">publishing approvals</a> like any other.</p>

<h2>Overview</h2>
<div class=grid>{kpis}</div>

<h2>Providers</h2>
<div class=two>{cards}</div>

<h2>Where to work</h2>
<div class=card><div class=row>
<a class=btn href="/admin/creative/obs">OBS recording</a>
<a class="btn ghost" href="/admin/video">AI footage (self-hosted, in the storyboard)</a>
<a class=btn href="/admin/creative/vizard">Vizard AI clipping</a>
<a class="btn ghost" href="/admin/creative/adobe">Adobe Express design</a>
<a class=btn href="/admin/creative/composer">FFmpeg composer</a>
<a class="btn ghost" href="/admin/video">Video pipeline</a>
<a class="btn ghost" href="/admin/media?provider=obs">Creative asset library</a>
<a class="btn ghost" href="/admin/creative/usage">Cost and usage</a>
</div>
<p class=muted>FFmpeg composition is a stage of the existing video pipeline rather than a
separate tool, and <a href="/admin/creative/composer">the composer</a> is where you see what
that stage would do: which recordings, scenes and clips are attached to a campaign, the order
they would be cut in, and what is missing. The cut itself runs on the media worker, which is the
host that has FFmpeg. Campaigns are started in <a href="/admin/video">the video pipeline</a>.</p>
</div>

<h2>Vizard clipping projects</h2>
<div class=card><table>
<tr><th>#</th><th>Source</th><th>Status</th><th>Clips</th><th>Est. cost</th><th></th></tr>
{project_rows}</table></div>

<h2>OBS recordings</h2>
<div class=card><table>
<tr><th>#</th><th>Title</th><th>Device</th><th>Status</th><th>Seconds</th><th>Asset</th></tr>
{recording_rows}</table></div>

<h2>Adobe Express designs</h2>
<div class=card><table>
<tr><th>#</th><th>Kind</th><th>Path</th><th>Status</th><th>Campaign</th><th>Asset</th></tr>
{design_rows}</table></div>

<h2>Generation and processing history</h2>
<div class=card><table>
<tr><th>When</th><th>Provider</th><th>Work</th><th>Status</th><th>Who</th><th>Campaign</th></tr>
{history_rows}</table></div>

<h2>This month's usage</h2>
<div class=card><table><tr><th>Provider</th><th>Estimated</th><th>Unpriced</th></tr>
{month_rows}</table>
<p class=muted>An unpriced operation is one this system measured but cannot cost, because no
rate is configured for that provider. It is shown as unknown rather than as zero.
<a href="/admin/creative/usage">Full usage and budgets</a>.</p></div>"""
    return admin_page("Creative studio", body, "creative")


# ---------------------------------------------------------------------------------------------
# Vizard pages
# ---------------------------------------------------------------------------------------------

def _campaign_options(org_id: int, selected: int | None = None) -> str:
    rows = q("""SELECT id, coalesce(nullif(title, ''), topic, 'project #' || id) AS label
                  FROM video_projects WHERE org_id = %s
                 ORDER BY created_at DESC LIMIT 100""", (org_id,))
    options = ['<option value="">(none)</option>']
    options += [f'<option value="{r["id"]}"'
                f'{" selected" if selected == r["id"] else ""}>{esc(r["label"])}</option>'
                for r in rows]
    return "".join(options)


@router.get("/admin/creative/vizard", response_class=HTMLResponse)
def vizard_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    ok, problems = vizard.ready()

    # Only probed videos are offered: a submission needs the duration to estimate cost and to
    # enforce the source-length ceiling, and an unprobed asset has neither.
    sources = q("""SELECT id, filename, duration_s, bytes, provider
                     FROM media_assets
                    WHERE org_id = %s AND kind = 'video' AND probe IS NOT NULL
                    ORDER BY created_at DESC LIMIT 100""", (org_id,))
    projects = list_projects(org_id, 50)

    # Split by container rather than hiding what Vizard will not take. An operator who recorded
    # a walkthrough needs to see it listed with the reason and the fix, not to wonder why their
    # recording is missing from the menu.
    submittable = [s for s in sources if not needs_remux_for_clipping(s)]

    # The needs-preparing list deliberately does **not** require a probe. Submitting needs the
    # duration -- to estimate cost and to enforce the length ceiling -- but remuxing does not,
    # and a recording whose probe has not run yet would otherwise appear nowhere at all: absent
    # from the menu because it is Matroska, and absent from this list because the worker has not
    # caught up. That is the one state in which an operator would conclude the upload failed.
    needs_prep = [s for s in q("""SELECT id, filename, provider, probe IS NOT NULL AS probed
                                    FROM media_assets
                                   WHERE org_id = %s AND kind = 'video'
                                   ORDER BY created_at DESC LIMIT 100""", (org_id,))
                  if needs_remux_for_clipping(s)]

    source_options = "".join(
        f'<option value="{s["id"]}">{esc(s["filename"])}'
        f'{" - " + str(round(float(s["duration_s"]), 1)) + "s" if s["duration_s"] else ""}'
        f'{" (" + esc(s["provider"]) + ")" if s["provider"] else ""}</option>'
        for s in submittable)

    prep_box = ""
    if needs_prep:
        rows = "".join(
            f'<tr><td>{esc(s["filename"])}</td>'
            f'<td class=muted>{esc(s["provider"] or "")}</td>'
            f'<td><form method=post action="/admin/creative/vizard/prepare">'
            f'<input type=hidden name=asset_id value="{s["id"]}">'
            f'<button class=ghost style="padding:4px 10px">Prepare for clipping</button>'
            f'</form></td></tr>' for s in needs_prep)
        prep_box = f"""<div class=card><h2>Needs preparing first</h2>
<p class=muted>Vizard accepts
{esc(", ".join("." + e for e in vizard.SUBMITTABLE_EXTENSIONS))}. OBS records Matroska by
default, deliberately -- a truncated <code>.mkv</code> is still playable where an
<code>.mp4</code> is not. Preparing makes an MP4 copy by stream-copying the existing streams,
so there is no re-encode and no quality loss, and the original recording is kept.</p>
<table><tr><th>Recording</th><th>Provider</th><th></th></tr>{rows}</table></div>"""

    length_boxes = "".join(
        f'<label class=chk><input type=checkbox name=prefer_length value="{k}"'
        f'{" checked" if k == 0 else ""}> {esc(v)}</label>'
        for k, v in vizard.PREFER_LENGTHS.items())
    ratio_options = "".join(
        f'<option value="{k}"{" selected" if k == vizard.DEFAULT_ASPECT_RATIO else ""}>'
        f'{esc(v)}</option>' for k, v in vizard.ASPECT_RATIOS.items())
    model_options = "".join(
        f'<option value="{esc(k)}"{" selected" if k == vizard.DEFAULT_CLIP_MODEL else ""}>'
        f'{esc(k)}{" (billed at 1.25x)" if v > 1 else ""}</option>'
        for k, v in vizard.CLIP_MODELS.items())

    gate = ""
    if not ok:
        gate = ('<div class=badbox><b>Vizard is not ready on this deployment.</b><ul>'
                + "".join(f"<li>{esc(p)}</li>" for p in problems)
                + '</ul><p>Vizard grants API access to paid plans only. Nothing can be '
                  'submitted until the key is configured and the feature is switched on.</p>'
                  '</div>')

    # The free provider, offered beside the paid one rather than buried. Its source list is
    # every probed video, not `submittable`: there is no container restriction here because
    # FFmpeg reads what OBS writes and nothing is uploaded anywhere, so the remux Vizard needs
    # is simply not required.
    local_ok, local_problems = localclip.ready()
    local_sources = "".join(
        f'<option value="{s["id"]}">{esc(s["filename"])}'
        f'{" - " + str(round(float(s["duration_s"]), 1)) + "s" if s["duration_s"] else ""}'
        f'{" (" + esc(s["provider"]) + ")" if s["provider"] else ""}</option>'
        for s in sources)
    local_aspects = "".join(
        f'<option value="{esc(k)}"{" selected" if k == localclip.DEFAULT_ASPECT else ""}>'
        f'{esc(k)}</option>' for k in localclip.ASPECTS)
    local_gate = ""
    if not local_ok:
        local_gate = ('<div class=warnbox><b>Local clipping is not available on this host.</b>'
                      '<ul>' + "".join(f"<li>{esc(p)}</li>" for p in local_problems)
                      + '</ul></div>')
    local_form = f"""<div class=card>
<h2>Free local clipping</h2>
<p class=muted>Transcribes the recording on our own media worker, picks the densest passages
with a measurable heuristic, and cuts them with FFmpeg. <b>No provider is called and no
language model is used, so this costs nothing per clip</b> beyond worker CPU.</p>
<p class=muted><b>It is not as good as Vizard, and it is not meant to be.</b> Vizard scores
against a model trained on short-form performance; this scores speech by word density, how much
the opening looks like a hook, and whether the passage ends on a finished sentence. It will find
the quotable parts of a talk and it will miss a joke. Use it to work through recordings you
would otherwise never clip, and use Vizard when the cut matters.</p>
{local_gate}
<form method=post action="/admin/creative/localclip/submit">
  <label>Source video (any probed library video)</label>
  <select name=asset_id required>{local_sources or '<option value="">No probed video in the library</option>'}</select>
  <label>Campaign</label><select name=campaign_id>{_campaign_options(org_id)}</select>
  <div class=two>
    <div><label>Output shape</label><select name=aspect_ratio>{local_aspects}</select></div>
    <div><label>Target clip length (seconds)</label>
      <input name=target_seconds type=number min=10 max=180
             value="{localclip.target_seconds()}"></div>
  </div>
  <label>Maximum clips</label>
  <input name=max_clip_number type=number min=1 max=30 value="{localclip.max_clips()}">
  <button type=submit{" disabled" if not local_ok else ""}>Extract clips on the worker</button>
</form>
<p class=muted>Transcription is roughly real time on the worker's CPU, so a 30-minute recording
takes about 30 minutes. The project appears in the list below and updates when it finishes.</p>
</div>"""

    form = f"""<div class=card>
<h2>Submit a video for clipping</h2>
<p class=muted>Vizard downloads the source over a short-lived signed link and returns short
clips. Clips arrive in the media library and still need approval before anything is published.
Billing is by account upload minutes, so the length of the source is the size of the charge.</p>
<form method=post action="/admin/creative/vizard/submit">
  <label>Source video (probed library videos only)</label>
  <select name=asset_id required>{source_options or '<option value="">No probed video in the library</option>'}</select>
  <label>Campaign</label><select name=campaign_id>{_campaign_options(org_id)}</select>
  <div class=two>
    <div><label>Spoken language</label>
      <input name=language value="{esc(vizard.default_language())}"
             placeholder="en" required></div>
    <div><label>Output shape</label><select name=aspect_ratio>{ratio_options}</select></div>
  </div>
  <label>Clip length preference</label><div class=row>{length_boxes}</div>
  <div class=two>
    <div><label>Maximum clips (blank for all)</label>
      <input name=max_clip_number type=number min="{vizard.MIN_CLIP_NUMBER}"
             max="{vizard.MAX_CLIP_NUMBER}"></div>
    <div><label>Clip model</label><select name=clip_model>{model_options}</select></div>
  </div>
  <div class=two>
    <div><label>Vizard template id (optional)</label>
      <input name=template_id inputmode=numeric pattern="[0-9]*"
             placeholder="numeric id from your Vizard workspace"></div>
    <div><label>&nbsp;</label>
      <p class=muted style="margin:0">A template carries the branding configured in Vizard:
      caption style, fonts, logo placement. Those templates live in that workspace, not here,
      so this takes the id. Blank uses the account default.</p></div>
  </div>
  <label>Topic keywords (optional)</label>
  <input name=keywords maxlength="{vizard.MAX_KEYWORDS_CHARS}"
         placeholder="product walkthrough, systematic trading">
  <p class=muted>Keywords steer what Vizard extracts and caption. A keyword asking for a
  return, a win rate or a balance is refused: a burnt-in subtitle is a public claim, and this
  product may not make those in any medium.</p>
  <label>Project name (optional)</label><input name=project_name maxlength="120">
  <div class=row>
    <label class=chk><input type=checkbox name=subtitles checked> Subtitles</label>
    <label class=chk><input type=checkbox name=headline checked> AI headline</label>
    <label class=chk><input type=checkbox name=remove_silence> Remove silence</label>
    <label class=chk><input type=checkbox name=auto_emoji> Auto emoji</label>
    <label class=chk><input type=checkbox name=highlight_keywords> Highlight keywords</label>
    <label class=chk><input type=checkbox name=auto_broll> Auto b-roll</label>
  </div>
  <button {"disabled" if not ok else ""}>Submit for clipping</button>
</form></div>"""

    rows = "".join(
        f'<tr><td>#{p["id"]}</td>'
        f'<td class=muted>{esc(CLIP_PROVIDER_LABELS.get(p["provider"], p["provider"] or ""))}'
        f'</td>'
        f'<td>{esc(p["source_filename"] or "")}</td>'
        f'<td class=muted>{esc(p["campaign_title"] or "")}</td>'
        f'<td>{_pill(p["status"])}</td>'
        f'<td class=muted>{p["clips_stored"]}/{p["clips_expected"] or "?"}</td>'
        # "free" only for the local provider. An unpriced *Vizard* project is unknown rather
        # than free -- the minutes were spent and no rate was configured -- and saying free
        # there would be the one error the cost rendering exists to prevent.
        f'<td class=muted>{_money(p["estimated_cost_usd"], "free" if p["provider"] == "localclip" else "unknown")}</td>'
        f'<td class=muted>{esc(p["created_at"].strftime("%d %b %H:%M"))}</td>'
        f'<td><a href="/admin/creative/vizard/{p["id"]}">open</a></td></tr>'
        for p in projects) or '<tr><td colspan=9 class=muted>Nothing submitted yet.</td></tr>'

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")
    # Shown rather than enforced: re-clipping with a different aspect ratio or template is
    # legitimate, so the decision stays with the person spending the minutes.
    clipped = already_clipped(org_id)
    reuse_box = ""
    if clipped:
        reuse_rows = "".join(
            f'<tr><td>{esc(c["filename"] or "(deleted source)")}</td>'
            f'<td class=muted>{int(c["clips"])} stored</td>'
            f'<td class=muted>{esc(CLIP_PROVIDER_LABELS.get(c["provider"], c["provider"] or ""))}</td>'
            f'<td><a href="/admin/creative/vizard/{c["latest_project_id"]}">open clips</a>'
            f'{" &middot; <a href=/admin/media?provider=vizard>library</a>"}</td></tr>'
            for c in clipped)
        reuse_box = f"""<div class=card>
<h2>Already clipped</h2>
<p class=muted>These sources have stored clips. Clipping the same recording twice is the easiest
way to spend provider minutes on nothing, so they are listed here before the form rather than
left for you to remember. Re-clipping is still allowed and sometimes right -- a different aspect
ratio, a longer target length, a different template -- so this is a reminder and not a block.</p>
<table><tr><th>Source</th><th>Clips</th><th>Provider</th><th></th></tr>{reuse_rows}</table>
</div>"""

    body = f"""<h1>Clipping</h1>{flash}{gate}{reuse_box}{form}{local_form}{prep_box}
<h2>Projects</h2>
<div class=card><table>
<tr><th>#</th><th>Provider</th><th>Source</th><th>Campaign</th><th>Status</th><th>Clips</th>
<th>Est. cost</th><th>Created</th><th></th></tr>{rows}</table></div>
<p class=muted>Both providers write to the same project and clip tables, so a clip is a clip
once it is stored: the library, the campaign composer and the draft action do not care which
one produced it. "Est. cost" reads <i>free</i> for a local run because no provider was
billed -- worker CPU is a real cost this system does not meter, which is not the same claim as
nothing.</p>"""
    return admin_page("Clipping", body, "creative")


@router.post("/admin/creative/vizard/submit", dependencies=[Depends(require_editor)])
async def vizard_submit_route(request: Request):
    """Create and authorise a clipping submission. `editor`, because this spends minutes.

    On its own path rather than a POST to `/admin/creative/vizard`, because this application's
    convention -- asserted by `test_prop_route_roles` -- is that one path declares one minimum
    role. The listing is readable by `viewer` and submitting is not, so they cannot share a
    path without making the declared minimum ambiguous.
    """
    org_id = require_org()
    form = await request.form()

    def flag(name: str) -> bool:
        return bool(form.get(name))

    try:
        asset_id = int(form.get("asset_id") or 0)
    except (TypeError, ValueError):
        return RedirectResponse("/admin/creative/vizard?error=Choose+a+source+video.",
                                status_code=303)
    lengths = [int(v) for v in form.getlist("prefer_length") if str(v).isdigit()] or [0]
    campaign = form.get("campaign_id")
    max_clips = form.get("max_clip_number")

    try:
        project = create_vizard_project(
            org_id=org_id, asset_id=asset_id, actor_id=current_user()["id"],
            campaign_id=int(campaign) if campaign else None,
            language=str(form.get("language") or ""),
            prefer_lengths=lengths,
            aspect_ratio=int(form.get("aspect_ratio") or vizard.DEFAULT_ASPECT_RATIO),
            clip_model=str(form.get("clip_model") or vizard.DEFAULT_CLIP_MODEL),
            subtitles=flag("subtitles"), headline=flag("headline"),
            remove_silence=flag("remove_silence"), auto_emoji=flag("auto_emoji"),
            highlight_keywords=flag("highlight_keywords"), auto_broll=flag("auto_broll"),
            max_clip_number=int(max_clips) if max_clips else None,
            keywords=str(form.get("keywords") or ""),
            project_name=str(form.get("project_name") or ""),
            # Passed through rather than hardcoded to None, which it was. `vizard.validate`
            # and the request body have supported `templateId` all along; the form simply never
            # offered it, so every submission used the provider account's default template and
            # the branding an operator had configured in Vizard was unreachable from here.
            template_id=(int(str(form.get("template_id")).strip())
                         if str(form.get("template_id") or "").strip().isdigit() else None))
    except HTTPException as exc:
        return RedirectResponse(
            f"/admin/creative/vizard?error={urllib.parse.quote(str(exc.detail)[:400])}",
            status_code=303)
    except vizard.VizardError as exc:
        return RedirectResponse(
            f"/admin/creative/vizard?error={urllib.parse.quote(str(exc)[:400])}",
            status_code=303)
    return RedirectResponse(f"/admin/creative/vizard/{project['id']}", status_code=303)


@router.post("/admin/creative/localclip/submit", dependencies=[Depends(require_editor)])
async def localclip_submit_route(request: Request):
    """Queue a free local clipping run.

    `editor` rather than `viewer` because it spends worker CPU for minutes, and not `admin`
    because it spends no provider money -- the same reasoning as the remux action, and the
    reason this is a different role from the Vizard submission beside it.

    On its own path because one path declares one minimum role, and because the two providers
    take different parameters: there is no language, no clip model and no container restriction
    here, and folding them into one handler would mean a form field deciding which validation
    applies.
    """
    org_id = require_org()
    form = await request.form()

    def number(name: str) -> int | None:
        raw = str(form.get(name) or "").strip()
        return int(raw) if raw.isdigit() else None

    try:
        asset_id = int(form.get("asset_id") or 0)
    except (TypeError, ValueError):
        return RedirectResponse("/admin/creative/vizard?error=Choose+a+source+video.",
                                status_code=303)
    campaign = form.get("campaign_id")
    try:
        project = create_local_project(
            org_id=org_id, asset_id=asset_id, actor_id=current_user()["id"],
            campaign_id=int(campaign) if campaign else None,
            aspect_ratio=str(form.get("aspect_ratio") or ""),
            target_seconds=number("target_seconds"),
            max_clip_number=number("max_clip_number"))
    except HTTPException as exc:
        return RedirectResponse(
            f"/admin/creative/vizard?error={urllib.parse.quote(str(exc.detail)[:400])}",
            status_code=303)
    return RedirectResponse(f"/admin/creative/vizard/{project['id']}", status_code=303)


@router.post("/admin/creative/vizard/prepare", dependencies=[Depends(require_editor)])
async def vizard_prepare_route(request: Request):
    """Queue the container remux that makes a recording submittable.

    `editor` rather than `viewer` because it spends worker CPU, and not `admin` because it
    spends no provider money.
    """
    org_id = require_org()
    form = await request.form()
    try:
        asset_id = int(form.get("asset_id") or 0)
    except (TypeError, ValueError):
        return RedirectResponse("/admin/creative/vizard?error=Choose+a+recording.",
                                status_code=303)
    try:
        result = prepare_for_clipping(asset_id, org_id, current_user()["id"])
    except HTTPException as exc:
        return RedirectResponse(
            f"/admin/creative/vizard?error={urllib.parse.quote(str(exc.detail)[:400])}",
            status_code=303)
    message = ("An MP4 copy already exists; submit that." if result.get("already_prepared")
               else "Preparing an MP4 copy. It will appear in the source list when the worker "
                    "has finished.")
    return RedirectResponse(f"/admin/creative/vizard?msg={urllib.parse.quote(message)}",
                            status_code=303)


def _clip_row(clip: dict, project_id: int) -> str:
    """One clip, with its asset links and its route to an audience.

    A function rather than more of the listing's f-string: the draft action is a form with a
    set of checkboxes, and nesting that inside a comprehension is how a table renderer becomes
    unreadable.
    """
    if clip["media_asset_id"]:
        asset = (f'<a href="/admin/media/{clip["media_asset_id"]}">asset</a> &middot; '
                 f'<a href="/admin/media/{clip["media_asset_id"]}/download">download</a>')
    else:
        asset = '<span class=muted>-</span>'

    if clip.get("content_item_id"):
        action = (f'<a href="/admin/publishing/{clip["content_item_id"]}">'
                  f'draft #{clip["content_item_id"]}</a>')
    elif clip["status"] == "stored" and clip["media_asset_id"]:
        preselected = draft_platforms_for(clip)
        boxes = "".join(
            f'<label class=inline><input type=checkbox name=platform value="{esc(p)}"'
            f'{" checked" if p in preselected else ""}> {esc(spec.label)}</label>'
            for p, spec in media.PLATFORM_SPECS.items())
        action = (f'<form method=post '
                  f'action="/admin/creative/vizard/clip/{clip["id"]}/draft">'
                  f'<input type=hidden name=project_id value="{project_id}">'
                  f'{boxes}<button class=ghost type=submit>Draft</button></form>')
    else:
        action = '<span class=muted>not stored</span>'

    return (f'<tr><td>{esc(clip["external_clip_id"])}</td>'
            f'<td>{esc(clip["title"] or "")}</td>'
            f'<td class=muted>{esc(str(clip["duration_seconds"] or ""))}</td>'
            f'<td class=muted>{esc(clip["aspect_ratio"] or "")}</td>'
            f'<td>{_pill(clip["status"])}</td>'
            f'<td class=muted style="max-width:280px;overflow-wrap:anywhere">'
            f'{esc(clip["last_error"] or "")}</td>'
            f'<td>{asset}</td><td>{action}</td></tr>')


@router.get("/admin/creative/vizard/{project_id}", response_class=HTMLResponse)
def vizard_detail(project_id: int, user=Depends(require_viewer), msg: str = "",
                  error: str = ""):
    org_id = require_org()
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such Vizard project.")
    clips = project_clips(project_id, org_id)

    config = project["configuration"] or {}
    config_rows = "".join(
        f'<tr><td class=muted>{esc(str(k))}</td><td>{esc(str(v))}</td></tr>'
        for k, v in sorted(config.items()))

    clip_rows = "".join(_clip_row(c, project_id) for c in clips) or \
        '<tr><td colspan=8 class=muted>No clips reported yet.</td></tr>'

    actions = ""
    if project["status"] in ACTIVE_VIZARD:
        actions = (f'<form method=post action="/admin/creative/vizard/{project_id}/cancel">'
                   f'<button class=bad>Cancel</button></form>')
    elif project["status"] in TERMINAL_VIZARD:
        actions = (f'<form method=post action="/admin/creative/vizard/{project_id}/retry">'
                   f'<button class=ghost>Submit again</button></form>'
                   f'<p class=muted>Submitting again is a new, separately billed Vizard '
                   f'project. It does not reuse the previous submission.</p>')

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")
    error_box = (f'<div class=badbox>{esc(project["error"])}</div>'
                 if project["error"] else "")

    body = f"""<h1>Vizard project #{project_id}</h1>{flash}
<p class=muted><a href="/admin/creative/vizard">All clipping projects</a></p>
<div class=card>
<div class=row>{_pill(project["status"])}
<span class=muted>{esc(VIZARD_STATUS_HELP.get(project["status"], ""))}</span></div>
{error_box}
<table>
<tr><td class=muted>Source</td><td>{esc(project["source_filename"] or "(deleted)")}</td></tr>
<tr><td class=muted>Source length</td><td>{esc(str(project["source_duration_seconds"] or "unknown"))} s</td></tr>
<tr><td class=muted>Campaign</td><td>{esc(project["campaign_title"] or "(none)")}</td></tr>
<tr><td class=muted>Requested by</td><td>{esc(project["requester"] or "")}</td></tr>
<tr><td class=muted>Provider project</td><td>{esc(project["external_project_id"] or "not yet assigned")}</td></tr>
<tr><td class=muted>Polls</td><td>{project["poll_count"]}</td></tr>
<tr><td class=muted>Estimated cost</td><td>{_money(project["estimated_cost_usd"])}</td></tr>
<tr><td class=muted>Confirmed cost</td><td>{_money(project["confirmed_cost_usd"], "not reconciled")}</td></tr>
</table>
<div class=row>{actions}</div>
</div>

<h2>Clips</h2>
<div class=card><table>
<tr><th>Provider id</th><th>Title</th><th>Seconds</th><th>Shape</th><th>Status</th>
<th>Error</th><th>Asset</th><th>Draft</th></tr>{clip_rows}</table>
<p class=muted>A stored clip is an ordinary media asset. It reaches an audience only through
<a href="/admin/publishing">publishing approvals</a>, which runs the compliance gate first.</p>
<p class=muted><b>Draft</b> assembles a reviewable item from Vizard's own headline and
transcript. No language model is called, so it costs nothing and the copy is unedited source
text: it is a head start for an editor, not finished writing. The item is created as
<code>preparing</code> and there is no path from there to published that skips a person. One
draft per clip, so a second click is refused rather than creating a duplicate that could be
separately approved.</p>
</div>

<h2>Request as submitted</h2>
<div class=card><table>{config_rows}</table>
<p class=muted>The signed source link is deliberately not recorded here: it is a short-lived
grant on a private asset, and a stored copy would outlive its purpose.</p></div>"""
    return admin_page(f"Vizard project #{project_id}", body, "creative")


@router.post("/admin/creative/vizard/clip/{clip_id}/draft",
             dependencies=[Depends(require_editor)])
async def vizard_clip_draft_route(clip_id: int, request: Request):
    """Turn a stored clip into a reviewable draft.

    `editor` rather than `viewer` because it creates something that enters the approval queue,
    and not `admin` because it spends no provider money: the copy comes from text the clipping
    submission already paid for.

    On `/clip/{id}/draft` rather than under the project's path because a clip is the thing being
    acted on, and a route that took both ids would let the two disagree.
    """
    org_id = require_org()
    form = await request.form()
    platforms = [str(p) for p in form.getlist("platform") if str(p) in media.PLATFORM_SPECS]
    back = f"/admin/creative/vizard/{form.get('project_id') or ''}"
    if not platforms:
        return RedirectResponse(
            f"{back}?error={urllib.parse.quote('Choose at least one destination for the draft.')}",
            status_code=303)
    try:
        result = draft_from_clip(clip_id, org_id, platforms=platforms,
                                 actor=current_user())
    except HTTPException as exc:
        return RedirectResponse(f"{back}?error={urllib.parse.quote(str(exc.detail)[:400])}",
                                status_code=303)
    return RedirectResponse(f"/admin/publishing/{result['item_id']}", status_code=303)


@router.post("/admin/creative/vizard/{project_id}/retry", dependencies=[Depends(require_editor)])
def vizard_retry_route(project_id: int):
    retry_project(project_id, require_org())
    return RedirectResponse(f"/admin/creative/vizard/{project_id}?msg=Resubmitted.",
                            status_code=303)


@router.post("/admin/creative/vizard/{project_id}/cancel",
             dependencies=[Depends(require_editor)])
def vizard_cancel_route(project_id: int):
    cancel_project(project_id, require_org())
    return RedirectResponse(f"/admin/creative/vizard/{project_id}?msg=Cancelled.",
                            status_code=303)


# ---------------------------------------------------------------------------------------------
# OBS page
# ---------------------------------------------------------------------------------------------

@router.get("/admin/creative/obs", response_class=HTMLResponse)
def obs_page(user=Depends(require_viewer), msg: str = "", error: str = "", code: str = ""):
    """Device management, templates and recording history.

    `code` arrives once in a redirect after an admin mints an enrolment code. It is rendered and
    then exists only on the operator's clipboard: nothing stores it, and only its digest is in
    the database.
    """
    org_id = require_org()
    devices = obsdevice.list_devices(org_id)
    recordings = obsdevice.list_recordings(org_id, 40)
    commands = obsdevice.recent_commands(org_id, 20)
    caps = obsdevice.capabilities()

    cap_rows = "".join(
        f'<tr><td class=muted>{esc(name)}</td><td>{"ok" if ok else "<b>missing</b>"}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc(why)}</td></tr>'
        for name, (ok, why) in caps.items())

    code_box = ""
    if code:
        code_box = f"""<div class=card><b>Enrolment code</b>
<p class=muted>Valid for {obsdevice.enrolment_ttl_minutes()} minutes, usable once. Paste it into
the desktop agent on the workstation that will record. This is the only time it is shown; only
its digest is stored.</p>
<input value="{esc(code)}" readonly onclick="this.select()">
<p class=muted>On the workstation:
<code>python -m obs_agent enrol --server {esc((os.getenv("GROWTH_PUBLIC_URL") or "https://your-host").rstrip("/"))} --code &lt;code&gt;</code></p>
</div>"""

    device_rows = []
    for d in devices:
        seen = d["seen_seconds_ago"]
        seen_text = "never" if seen is None else f"{int(seen)}s ago"
        scenes = ", ".join(d["authorised_scenes"] or []) or "none authorised"
        approve = ("" if d["device_status"] != "pending" else
                   f'<form method=post action="/admin/creative/obs/{d["id"]}/approve">'
                   f'<button class=ok style="padding:4px 10px">Approve</button></form>')
        device_rows.append(f"""<tr><td>#{d['id']}</td>
<td>{esc(d['device_name'])}<div class=muted>{esc(d['operating_system'])}
 {esc(d['agent_version'])}</div></td>
<td>{_pill(d['device_status'])}</td>
<td class=muted>{"OBS connected" if d['obs_connected'] else "OBS not connected"}
 {esc(d['obs_version'])}</td>
<td class=muted>{esc(seen_text)}</td>
<td class=muted>{esc(scenes)}</td>
<td class=muted>{d['recordings']}</td>
<td>{approve}
<form method=post action="/admin/creative/obs/{d['id']}/revoke">
<button class=bad style="padding:4px 10px">Revoke</button></form></td></tr>""")
    device_table = "".join(device_rows) or \
        '<tr><td colspan=8 class=muted>No workstation has enrolled.</td></tr>'

    template_options = "".join(
        f'<option value="{esc(t.key)}">{esc(t.label)} - {t.width}x{t.height} @ {t.fps}fps</option>'
        for t in obsdevice.RECORDING_TEMPLATES)
    device_options = "".join(
        f'<option value="{d["id"]}">#{d["id"]} {esc(d["device_name"])}</option>'
        for d in devices if d["device_status"] in ("approved", "offline"))
    operation_options = "".join(
        f'<option value="{esc(op)}">{esc(op)} - {esc(obsdevice.OPERATION_HELP[op])}</option>'
        for op in obsdevice.ALLOWED_OPERATIONS)

    template_rows = "".join(
        f'<tr><td>{esc(t.label)}</td><td class=muted>{esc(t.purpose)}</td>'
        f'<td class=muted>{esc(t.scene_hint)}</td>'
        f'<td class=muted>{t.width}x{t.height} @ {t.fps}</td>'
        f'<td class=muted>{esc(t.container)}</td>'
        f'<td class=muted>{esc(t.capture)}'
        f'{", mic" if t.microphone else ""}{", desktop audio" if t.desktop_audio else ""}</td>'
        f'</tr>' for t in obsdevice.RECORDING_TEMPLATES)

    recording_rows = "".join(
        f'<tr><td>#{r["id"]}</td><td>{esc(r["title"] or "untitled")}</td>'
        f'<td class=muted>{esc(r["template_key"] or "")}</td>'
        f'<td class=muted>{esc(r["device_name"] or "")}</td>'
        f'<td>{_pill(r["recording_status"])}'
        f'{" <span class=muted>" + esc(obsdevice.upload_progress(r)) + "</span>" if obsdevice.upload_progress(r) else ""}</td>'
        f'<td class=muted>{esc(str(r["duration_seconds"] or ""))}</td>'
        f'<td class=muted>{esc(r["campaign_title"] or "")}</td>'
        f'<td>{("<a href=/admin/media/" + str(r["media_asset_id"]) + ">asset</a>") if r["media_asset_id"] else "<span class=muted>-</span>"}</td>'
        f'</tr>' for r in recordings) or \
        '<tr><td colspan=8 class=muted>No recordings yet.</td></tr>'

    command_rows = "".join(
        f'<tr><td class=muted>{esc(c["created_at"].strftime("%d %b %H:%M:%S"))}</td>'
        f'<td class=muted>{esc(c["device_name"] or "")}</td>'
        f'<td>{esc(c["operation"])}</td><td>{_pill(c["status"])}</td>'
        f'<td class=muted style="max-width:320px;overflow-wrap:anywhere">'
        f'{esc(c["error"] or "")}</td></tr>'
        for c in commands) or '<tr><td colspan=5 class=muted>No commands yet.</td></tr>'

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")

    body = f"""<h1>OBS recording</h1>{flash}{code_box}
<div class=card>
<p class=muted><b>How this works, and why.</b> OBS runs on your Windows workstation and listens
only on 127.0.0.1. This server never connects to it. Instead a small agent you install on that
machine connects <i>outbound</i> over HTTPS, pulls commands from a fixed list, and uploads
finished recordings into the media library. That is why port 4455 is never exposed, why the OBS
WebSocket password never leaves your machine, and why stopping the agent stops everything.</p>
<p class=muted>Install it from <code>desktop_agent/obs_agent/</code>. The agent is not required
for this application to run.</p>
<table>{cap_rows}</table>
<form method=post action="/admin/creative/obs/code">
<button>Mint an enrolment code</button></form>
</div>

<h2>Devices</h2>
<div class=card><table>
<tr><th>#</th><th>Device</th><th>Status</th><th>OBS</th><th>Last seen</th>
<th>Authorised scenes</th><th>Recordings</th><th></th></tr>{device_table}</table>
<p class=muted>A device receives no command until an admin approves it. Scene switching is
refused unless an admin names the scenes it may switch to, which is why the default is none.</p>
</div>

<h2>Control a device</h2>
<div class=card>
<form method=post action="/admin/creative/obs/0/command" id=cmd
      onsubmit="this.action='/admin/creative/obs/'+this.device_id.value+'/command'">
  <div class=two>
    <div><label>Device</label><select name=device_id required>{device_options or '<option value="">No approved device</option>'}</select></div>
    <div><label>Operation</label><select name=operation>{operation_options}</select></div>
  </div>
  <div class=two>
    <div><label>Recording template (used when starting)</label>
      <select name=template>{template_options}</select></div>
    <div><label>Campaign (used when starting)</label>
      <select name=campaign_id>{_campaign_options(org_id)}</select></div>
  </div>
  <div class=two>
    <div><label>Recording title</label><input name=title maxlength=200></div>
    <div><label>Scene name (for switch scene)</label><input name=scene_name maxlength=120></div>
  </div>
  <button>Queue command</button>
</form>
<p class=muted>Applying a preset's resolution is not on this form. It changes a setting on
somebody else's computer rather than changing what OBS is doing, so it has its own confirmation
below.</p>
</div>

<h2>Apply a preset to a workstation</h2>
<div class=card>
<p class=muted>Sets the <b>capture resolution and frame rate</b> in that workstation's OBS to the
preset's values, and reports what they were so the change can be undone. Refused while a
recording is in progress: changing the canvas mid-recording writes a file that is half one size
and half another.</p>
<p class=muted><b>The container and audio choices in a preset are never applied.</b> They live
in the operator's own output profile under device names this application does not know, and
guessing an audio device wrong means silently recording no sound. They stay suggestions.</p>
<form method=post action="/admin/creative/obs/0/apply-template" id=tpl
      onsubmit="this.action='/admin/creative/obs/'+this.device_id.value+'/apply-template'">
  <div class=two>
    <div><label>Device</label><select name=device_id required>{device_options or '<option value="">No approved device</option>'}</select></div>
    <div><label>Preset</label><select name=template>{template_options}</select></div>
  </div>
  <label>Type <code>{esc(obsdevice.APPLY_TEMPLATE_CONFIRMATION)}</code> to confirm</label>
  <input name=confirm autocomplete=off
         placeholder="{esc(obsdevice.APPLY_TEMPLATE_CONFIRMATION)}">
  <button class=danger>Change this workstation's OBS</button>
</form>
<p class=muted>Commands expire after {obsdevice.command_ttl_seconds()} seconds if no agent
collects them. When a preset is chosen while <i>starting</i> a recording it is a suggestion
stored with that recording and nothing on the workstation changes. The form above is the only
way anything in OBS is reconfigured, it needs an administrator and a typed confirmation, and it
reaches the resolution and frame rate only.</p>
</div>

<h2>Recording templates</h2>
<div class=card><table>
<tr><th>Preset</th><th>Purpose</th><th>Scene to look for</th><th>Video</th><th>Container</th>
<th>Audio and capture</th></tr>{template_rows}</table></div>

<h2>Recordings</h2>
<div class=card><table>
<tr><th>#</th><th>Title</th><th>Template</th><th>Device</th><th>Status</th><th>Seconds</th>
<th>Campaign</th><th>Asset</th></tr>{recording_rows}</table></div>

<h2>Recent commands</h2>
<div class=card><table>
<tr><th>When</th><th>Device</th><th>Operation</th><th>Status</th><th>Error</th></tr>
{command_rows}</table></div>"""
    return admin_page("OBS recording", body, "creative")


# ---------------------------------------------------------------------------------------------
# Adobe Express pages
# ---------------------------------------------------------------------------------------------

@router.get("/admin/creative/adobe", response_class=HTMLResponse)
def adobe_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    integration = adobe_express.integration_state()
    caps = adobe_express.capabilities()
    kit = brand_kit(org_id)

    sessions = q("""SELECT s.*, a.filename, c.title AS campaign_title, u.name AS who
                      FROM adobe_express_sessions s
                      LEFT JOIN media_assets a ON a.id = s.media_asset_id
                      LEFT JOIN video_projects c ON c.id = s.campaign_id
                      LEFT JOIN users u ON u.id = s.user_id
                     WHERE s.org_id = %s ORDER BY s.created_at DESC LIMIT 50""", (org_id,))

    cap_rows = "".join(
        f'<tr><td class=muted>{esc(name)}</td><td>{"ok" if ok else "<b>no</b>"}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc(why)}</td></tr>'
        for name, (ok, why) in caps.items())

    steps = ("<ul>" + "".join(f"<li>{esc(s)}</li>" for s in integration.next_steps) + "</ul>"
             if integration.next_steps else "")
    state_box = f"""<div class="{'card' if integration.sdk_may_load else 'card'}">
<div class=row><b>Integration state</b>{_pill(integration.state)}</div>
<p>{esc(integration.summary)}</p>{steps}
{f'<div class=badbox>Check {esc(integration.problem_var)}.</div>' if integration.problem_var else ''}
</div>"""

    sdk_box = ""
    if integration.sdk_may_load:
        public = adobe_express.public_config()
        # Only the public client identifier reaches the page, and it arrives through
        # `public_config()` which is a closed dict. No secret can be added to it by accident.
        sdk_box = f"""<div class=card><h2>Embedded editor</h2>
<p class=muted>Adobe Express {esc(public.get("sdkVersion", ""))} in
{esc(public.get("environment", ""))} mode.</p>
<div id=adobe-express-host data-client-id="{esc(public.get("clientId", ""))}"
     data-script="{esc(public.get("scriptUrl", ""))}"
     data-redirect="{esc(public.get("redirectOrigin", ""))}"></div>
<p class=muted>Designs exported from the embedded editor are imported through the same route the
manual workflow uses, so provenance and campaign references are identical either way.</p>
</div>"""

    kind_options = "".join(f'<option value="{esc(k)}">{esc(v)}</option>'
                           for k, v in adobe_express.DESIGN_KINDS.items())
    import_box = f"""<div class=card><h2>Import a design</h2>
<p class=muted>Design in Adobe Express, export as
{esc(", ".join(adobe_express.IMPORTABLE_EXTENSIONS))}, and import it here with its campaign.
This path works whatever Adobe has approved, and it writes the same rows the embedded editor
would.</p>
<form method=post action="/admin/creative/adobe/import" enctype="multipart/form-data">
  <label>Exported file</label><input type=file name=file required>
  <div class=two>
    <div><label>Design kind</label><select name=design_kind>{kind_options}</select></div>
    <div><label>Campaign</label><select name=campaign_id>{_campaign_options(org_id)}</select></div>
  </div>
  <label>Adobe design link (optional)</label>
  <input name=external_reference placeholder="https://express.adobe.com/...">
  <label>Creative brief or note (optional)</label><textarea name=brief rows=3></textarea>
  <button>Import into the media library</button>
</form></div>"""

    gap_text = (", ".join(kit["gaps"]) if kit["gaps"] else "")
    kit_rows = "".join(
        f'<tr><td class=muted>{esc(section)}</td>'
        f'<td>{esc(json.dumps(value)[:300]) if value else "<span class=muted>unset</span>"}</td>'
        f'</tr>' for section, value in kit["kit"].items())
    kit_box = f"""<div class=card><h2>Brand kit</h2>
{f'<div class=warnbox>Unset sections: {esc(gap_text)}. Nothing is invented for them.</div>' if kit["gaps"] else ''}
<table>{kit_rows}</table>
<form method=post action="/admin/creative/adobe/kit">
<label>Brand kit (JSON)</label>
<textarea name=kit rows=12>{esc(json.dumps(kit["kit"], indent=2))}</textarea>
<p class=muted>Asset fields hold media library asset ids, so the kit can only point at files
already approved into the library. The required risk disclaimer is owned by the compliance gate
and read from there, not stored here.</p>
<button class=ghost>Save brand kit</button></form></div>"""

    session_rows = "".join(
        f'<tr><td>#{s["id"]}</td><td>{esc(s["design_kind"])}</td>'
        f'<td class=muted>{esc(s["origin_path"])}</td><td>{_pill(s["session_status"])}</td>'
        f'<td class=muted>{esc(s["campaign_title"] or "")}</td>'
        f'<td class=muted>{esc(s["who"] or "")}</td>'
        f'<td>{("<a href=/admin/media/" + str(s["media_asset_id"]) + ">asset</a>") if s["media_asset_id"] else "<span class=muted>-</span>"}</td>'
        f'</tr>' for s in sessions) or \
        '<tr><td colspan=7 class=muted>No designs yet.</td></tr>'

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")

    body = f"""<h1>Adobe Express design studio</h1>{flash}
{state_box}
<div class=card><table>{cap_rows}</table>
<p class=muted>A new Embed SDK integration needs Adobe's business approval before production
use, and the Express API is a separate product with its own entitlement. This page reports both
separately and claims neither until credentials and approval are actually in place.</p></div>
{sdk_box}{import_box}{kit_box}
<h2>Designs</h2>
<div class=card><table>
<tr><th>#</th><th>Kind</th><th>Path</th><th>Status</th><th>Campaign</th><th>Who</th>
<th>Asset</th></tr>{session_rows}</table></div>"""
    return admin_page("Adobe Express", body, "creative")


@router.post("/admin/creative/adobe/import", dependencies=[Depends(require_editor)])
async def adobe_import_route(request: Request):
    """Import a design exported from Adobe Express.

    The bytes go through `media.store_upload`, which is the existing validator: extension
    allow-list, magic bytes, digest and size ceiling. What this route adds is only the two
    checks storage has no opinion about -- that the file is a design rather than a video, and
    that the design kind is in the shared vocabulary.
    """
    org_id = require_org()
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        return RedirectResponse("/admin/creative/adobe?error=Choose+a+file+to+import.",
                                status_code=303)

    try:
        design_kind, reference = adobe_express.validate_import(
            filename=upload.filename or "",
            design_kind=str(form.get("design_kind") or "social_post"),
            external_reference=str(form.get("external_reference") or ""))
    except adobe_express.AdobeImportInvalid as exc:
        return RedirectResponse(
            f"/admin/creative/adobe?error={urllib.parse.quote(str(exc)[:400])}",
            status_code=303)

    campaign = form.get("campaign_id")
    campaign_id = int(campaign) if campaign else None
    try:
        asset = media.store_upload(upload, org_id=org_id, uploader_id=current_user()["id"],
                                   origin="studio")
    except storage.StorageError as exc:
        return RedirectResponse(
            f"/admin/creative/adobe?error={urllib.parse.quote(str(exc)[:400])}",
            status_code=303)

    # `store_upload` does not know about providers, so the provenance is stamped here rather
    # than by widening its signature for one caller.
    q("UPDATE media_assets SET provider = 'adobe_express' WHERE id = %s AND org_id = %s",
      (asset["id"], org_id))

    session = open_session(org_id=org_id, source_type="adobe_design", provider="adobe_express",
                           user_id=current_user()["id"], campaign_id=campaign_id,
                           configuration={"design_kind": design_kind,
                                          "origin_path": "manual"},
                           status="completed")
    design = one("""INSERT INTO adobe_express_sessions
                      (org_id, campaign_id, session_id, user_id, external_design_reference,
                       design_kind, origin_path, session_status, media_asset_id, brief,
                       metadata)
                    VALUES (%s,%s,%s,%s,%s,%s,'manual','imported',%s,%s,%s)
                    RETURNING *""",
                 (org_id, campaign_id, session["id"], current_user()["id"],
                  reference or None, design_kind, asset["id"],
                  str(form.get("brief") or "")[:4000],
                  json.dumps({"filename": asset["filename"], "bytes": asset["bytes"]})))
    q("UPDATE creative_sessions SET reference_id = %s WHERE id = %s",
      (design["id"], session["id"]))
    jobs.enqueue("adobe_asset_import",
                 {"session_id": design["id"], "asset_id": asset["id"]}, org_id=org_id,
                 idempotency_key=f"adobe:design:{design['id']}:import", max_attempts=3)
    record_usage(org_id=org_id, provider="adobe_express", operation_type="design_imported",
                 campaign_id=campaign_id, session_id=session["id"],
                 actor_id=current_user()["id"],
                 request_reference=f"adobe:design:{design['id']}",
                 units=1, unit="designs",
                 metadata={"design_kind": design_kind, "origin_path": "manual"})
    audit("adobe_design_imported", f"design #{design['id']}",
          f"{design_kind}, asset #{asset['id']}")
    return RedirectResponse("/admin/creative/adobe?msg=Design+imported.", status_code=303)


@router.post("/admin/creative/adobe/kit", dependencies=[Depends(require_editor)])
async def adobe_kit_route(request: Request):
    org_id = require_org()
    form = await request.form()
    try:
        parsed = json.loads(str(form.get("kit") or "{}"))
    except ValueError:
        return RedirectResponse("/admin/creative/adobe?error=That+is+not+valid+JSON.",
                                status_code=303)
    if not isinstance(parsed, dict):
        return RedirectResponse("/admin/creative/adobe?error=A+brand+kit+must+be+a+JSON+object.",
                                status_code=303)
    brand_kit(org_id)  # ensure the row exists
    q("""UPDATE adobe_brand_kits SET kit = %s, updated_by = %s, updated_at = now()
          WHERE org_id = %s AND is_default""",
      (json.dumps(adobe_express.normalise_kit(parsed)), current_user()["id"], org_id))
    audit("adobe_brand_kit_updated", f"org #{org_id}")
    return RedirectResponse("/admin/creative/adobe?msg=Brand+kit+saved.", status_code=303)


# ---------------------------------------------------------------------------------------------
# usage and budgets
# ---------------------------------------------------------------------------------------------

@router.get("/admin/creative/composer", response_class=HTMLResponse)
def composer_page(user=Depends(require_viewer), campaign: int = 0, msg: str = "",
                  error: str = ""):
    """The FFmpeg composer: what footage a campaign would cut together, and what stops it.

    WHY THIS PAGE EXISTS. Everything upstream of it was reachable -- an operator could record
    with OBS, generate Veo scenes, clip with Vizard and see all three in the media library --
    and nothing said what would happen when those clips met the renderer. `ready_clips_for_project`
    decided the cut order and no surface displayed it, so the composition step was something you
    could only inspect by reading Python.

    It shows rather than does. The ordering rule is editorial and is stated here because it is a
    decision somebody should be able to disagree with: real product footage leads, generated
    atmosphere follows, and derived cut-downs come last because they are the most expendable
    when the narration is shorter than the footage.

    `viewer`, like the rest of the studio. Both actions are `editor` on their own paths.
    """
    org_id = require_org()
    campaigns = q("""SELECT id, coalesce(nullif(title, ''), topic, 'project #' || id) AS label,
                            stage, status, artefacts, main_asset_id
                       FROM video_projects WHERE org_id = %s
                      ORDER BY created_at DESC LIMIT 100""", (org_id,))

    chosen = next((c for c in campaigns if c["id"] == campaign), None)
    if chosen is None and campaigns:
        chosen = campaigns[0]

    clips: list[dict] = []
    blockers: list[str] = []
    source = "mixed"
    if chosen is not None:
        clips = ready_clips_for_project(chosen["id"])
        blockers = videostudio.composition_blockers(chosen, len(clips))
        source = str((chosen["artefacts"] or {}).get("visual_source") or "mixed")

    options = "".join(
        f'<option value="{c["id"]}"'
        f'{" selected" if chosen is not None and c["id"] == chosen["id"] else ""}>'
        f'{esc(c["label"])} ({esc(c["status"])})</option>' for c in campaigns)

    source_options = "".join(
        f'<option value="{esc(key)}"{" selected" if key == source else ""}>{esc(key)}</option>'
        for key in videostudio.VISUAL_SOURCES)
    source_help = "".join(
        f'<tr><td class=muted>{esc(key)}</td><td class=muted>{esc(why)}</td></tr>'
        for key, why in videostudio.VISUAL_SOURCES.items())

    clip_rows = "".join(
        f'<tr><td class=muted>{index + 1}</td>'
        f'<td>{esc(str(c.get("query") or ""))}</td>'
        f'<td class=muted>{esc(str(c.get("source") or "veo"))}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc(str(c.get("key") or ""))}</td>'
        f'</tr>' for index, c in enumerate(clips))
    if not clip_rows:
        clip_rows = ('<tr><td colspan=4 class=muted>No clips are attached to this campaign. '
                     'A recording, a Veo scene or a Vizard clip counts once its campaign is '
                     'set.</td></tr>')

    blocker_box = ""
    if blockers:
        items = "".join(f"<li>{esc(b)}</li>" for b in blockers)
        blocker_box = (f'<div class=badbox><b>This campaign will not render yet.</b>'
                       f'<ul>{items}</ul></div>')

    ffmpeg_ok, ffmpeg_why = video.ffmpeg_available()
    font_ok, font_why = (video.font_available() if hasattr(video, "font_available")
                         else (True, "not reported by this build"))
    heavy = one("""SELECT count(*) AS n,
                          max(extract(epoch FROM (now() - created_at)))::bigint AS oldest
                     FROM jobs
                    WHERE org_id = %s AND status = 'queued' AND kind = 'video_render'""",
                (org_id,)) or {}
    worker_note = ""
    if int(heavy.get("n") or 0) and int(heavy.get("oldest") or 0) > 600:
        worker_note = ('<div class=warnbox>A render job has been queued for over ten minutes. '
                       '<code>video_render</code> runs on the media worker, not on the web host, '
                       'so either no worker is running or it is not ticking this kind.</div>')

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")

    if chosen is None:
        body = f"""<h1>FFmpeg composer</h1>{flash}
<div class=card><p>There are no campaigns yet. A campaign is a video project, and
<a href="/admin/video">the video pipeline</a> is where one is started. Until one exists there is
nothing to compose: recordings, scenes and clips all attach to a campaign.</p></div>"""
        return admin_page("FFmpeg composer", body, "creative")

    body = f"""<h1>FFmpeg composer</h1>{flash}{blocker_box}{worker_note}
<div class=card>
<form method=get action="/admin/creative/composer" class=row>
  <label>Campaign <select name=campaign onchange="this.form.submit()">{options}</select></label>
  <noscript><button type=submit>Show</button></noscript>
</form>
<p class=muted>Stage <b>{esc(chosen["stage"])}</b> &middot; status
   <b>{esc(chosen["status"])}</b> &middot;
   {"rendered" if chosen["main_asset_id"] else "not yet rendered"} &middot;
   <a href="/admin/video/{chosen["id"]}">open in the video pipeline</a></p>
</div>

<h2>Visual source</h2>
<div class=card>
<form method=post action="/admin/creative/composer/source" class=row>
  <input type=hidden name=campaign_id value="{chosen["id"]}">
  <select name=source>{source_options}</select>
  <button type=submit>Save source</button>
</form>
<p class=muted>Saving the source does not re-render. It takes effect the next time the b-roll
and render stages run, which is deliberate: changing a dropdown should not start an expensive
job.</p>
<table><tr><th>Source</th><th>What it means</th></tr>{source_help}</table>
</div>

<h2>Cut order</h2>
<div class=card>
<table><tr><th>#</th><th>Label</th><th>Source</th><th>Storage key</th></tr>{clip_rows}</table>
<p class=muted><b>Why this order.</b> Real product footage from OBS leads, because an explainer
should open on the actual product. Generated Veo scenes follow as atmosphere. Vizard cut-downs
come last, because they are derived from material already in the cut and are the most expendable
if the narration turns out shorter than the footage. The renderer scales and crops each clip to
the target geometry, so mixed shapes are not a problem.</p>
<p class=muted>This list is what the b-roll stage would collect right now. It is not a stored
plan: attach another clip to this campaign and the order changes.</p>
</div>

<h2>Render</h2>
<div class=card>
<form method=post action="/admin/creative/composer/render" class=row>
  <input type=hidden name=campaign_id value="{chosen["id"]}">
  <button type=submit{" disabled" if blockers else ""}>Queue the render stage</button>
</form>
<p class=muted>Queues <code>video_render</code> for this campaign, which composes the landscape
cut, the vertical cut and the thumbnail, and registers each as a media asset. It runs on the
media worker because it needs FFmpeg.</p>
<table>
<tr><td class=muted>FFmpeg</td><td>{"ok" if ffmpeg_ok else "<b>missing</b>"}</td>
    <td class=muted style="overflow-wrap:anywhere">{esc(ffmpeg_why)}</td></tr>
<tr><td class=muted>Overlay font</td><td>{"ok" if font_ok else "<b>missing</b>"}</td>
    <td class=muted style="overflow-wrap:anywhere">{esc(font_why)}</td></tr>
</table>
</div>"""
    return admin_page("FFmpeg composer", body, "creative")


@router.post("/admin/creative/composer/source", dependencies=[Depends(require_editor)])
async def composer_source_route(request: Request):
    """Point a campaign at a source of footage. `editor`: it changes what the next render cuts.

    The state change is `videostudio.set_visual_source` rather than an UPDATE here, because
    `video_projects.artefacts` belongs to the pipeline and a second writer of that bag is a
    second thing that can drop another stage's output.
    """
    org_id = require_org()
    form = await request.form()
    try:
        campaign_id = int(form.get("campaign_id") or 0)
    except (TypeError, ValueError):
        return RedirectResponse("/admin/creative/composer?error=Choose+a+campaign.",
                                status_code=303)
    try:
        videostudio.set_visual_source(campaign_id, org_id,
                                      str(form.get("source") or ""),
                                      actor_id=current_user()["id"])
    except ValueError as exc:
        return RedirectResponse(
            f"/admin/creative/composer?campaign={campaign_id}"
            f"&error={urllib.parse.quote(str(exc)[:300])}", status_code=303)
    audit("creative.composer.source", str(campaign_id), str(form.get("source") or ""))
    return RedirectResponse(
        f"/admin/creative/composer?campaign={campaign_id}"
        f"&msg={urllib.parse.quote('Visual source saved. It applies the next time the b-roll and render stages run.')}",
        status_code=303)


@router.post("/admin/creative/composer/render", dependencies=[Depends(require_editor)])
async def composer_render_route(request: Request):
    """Queue the render stage for a campaign. `editor`: it spends worker CPU, not provider money.

    The blockers are re-checked here and not only rendered on the page, because the button is a
    form post and a stale page is the normal way this is reached: an operator leaves the tab
    open, the voiceover gets deleted, and the disabled button is still disabled only in their
    browser.
    """
    org_id = require_org()
    form = await request.form()
    try:
        campaign_id = int(form.get("campaign_id") or 0)
    except (TypeError, ValueError):
        return RedirectResponse("/admin/creative/composer?error=Choose+a+campaign.",
                                status_code=303)
    project = one("SELECT * FROM video_projects WHERE id = %s AND org_id = %s",
                  (campaign_id, org_id))
    if project is None:
        raise HTTPException(404, "No such campaign.")
    blockers = videostudio.composition_blockers(project,
                                                len(ready_clips_for_project(campaign_id)))
    if blockers:
        return RedirectResponse(
            f"/admin/creative/composer?campaign={campaign_id}"
            f"&error={urllib.parse.quote(' '.join(blockers)[:400])}", status_code=303)
    video.retry_stage(campaign_id, "render", actor_id=current_user()["id"])
    audit("creative.composer.render", str(campaign_id), "render stage queued")
    return RedirectResponse(
        f"/admin/creative/composer?campaign={campaign_id}"
        f"&msg={urllib.parse.quote('Render queued. It runs on the media worker.')}",
        status_code=303)


@router.get("/admin/creative/usage", response_class=HTMLResponse)
def usage_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    """Cost and usage. `viewer`, deliberately: a budget nobody can see is a budget nobody
    checks. Changing a budget requires `admin` at its own route."""
    org_id = require_org()

    # All four aggregates read `creative_usage_all`, the view migration 020 defines, rather than
    # `creative_provider_usage` directly. Veo spend lives in `veo_usage_events` because a Veo
    # charge is a scene attempt measured in video-seconds, so it was absent from every total on
    # this page: the most expensive provider in the system contributed nothing to the dashboard
    # whose whole job is to say what things cost. The view states the projection once, so these
    # four queries cannot disagree with each other about what counts.
    by_provider = q("""SELECT provider,
                              coalesce(sum(estimated_cost), 0) AS est,
                              coalesce(sum(confirmed_cost), 0) AS confirmed,
                              count(*) AS operations,
                              count(*) FILTER (WHERE estimated_cost IS NULL) AS unpriced,
                              max(created_at) AS last_at
                         FROM creative_usage_all
                        WHERE org_id = %s AND created_at >= date_trunc('month', now())
                        GROUP BY provider ORDER BY provider""", (org_id,))
    by_unit = q("""SELECT provider, unit, coalesce(sum(units_consumed), 0) AS units
                     FROM creative_usage_all
                    WHERE org_id = %s AND created_at >= date_trunc('month', now())
                      AND unit <> '' GROUP BY provider, unit ORDER BY provider, unit""",
                (org_id,))
    by_campaign = q("""SELECT c.title, u.campaign_id,
                              coalesce(sum(u.estimated_cost), 0) AS est,
                              count(*) AS operations,
                              count(*) FILTER (WHERE u.estimated_cost IS NULL) AS unpriced
                         FROM creative_usage_all u
                         LEFT JOIN video_projects c ON c.id = u.campaign_id
                        WHERE u.org_id = %s AND u.campaign_id IS NOT NULL
                        GROUP BY c.title, u.campaign_id
                        ORDER BY est DESC LIMIT 25""", (org_id,))
    by_month = q("""SELECT to_char(date_trunc('month', created_at), 'YYYY-MM') AS month,
                           provider, coalesce(sum(estimated_cost), 0) AS est,
                           count(*) FILTER (WHERE estimated_cost IS NULL) AS unpriced
                      FROM creative_usage_all WHERE org_id = %s
                     GROUP BY 1, 2 ORDER BY 1 DESC, 2 LIMIT 60""", (org_id,))
    budgets = q("""SELECT b.*, c.title AS campaign_title FROM creative_budgets b
                     LEFT JOIN video_projects c ON c.id = b.campaign_id
                    WHERE b.org_id = %s ORDER BY b.provider, b.campaign_id NULLS FIRST""",
                (org_id,))

    alerts = [a["message"] for a in budget_alerts(org_id)]

    provider_rows = "".join(
        f'<tr><td>{esc(p["provider"])}</td><td>{_money(p["est"])}</td>'
        f'<td>{_money(p["confirmed"], "not reconciled")}</td>'
        f'<td class=muted>{p["operations"]}</td>'
        f'<td class=muted>{p["unpriced"]}</td>'
        f'<td class=muted>{esc(p["last_at"].strftime("%d %b %H:%M")) if p["last_at"] else ""}</td>'
        f'</tr>' for p in by_provider) or \
        '<tr><td colspan=6 class=muted>No usage this month.</td></tr>'

    unit_rows = "".join(
        f'<tr><td>{esc(u["provider"])}</td><td>{esc(u["unit"])}</td>'
        f'<td>{float(u["units"]):.4g}</td></tr>' for u in by_unit) or \
        '<tr><td colspan=3 class=muted>Nothing measured this month.</td></tr>'

    campaign_rows = "".join(
        f'<tr><td>{esc(c["title"] or ("project #" + str(c["campaign_id"])))}</td>'
        f'<td>{_money(c["est"])}</td><td class=muted>{c["operations"]}</td>'
        f'<td class=muted>{c["unpriced"]}</td></tr>' for c in by_campaign) or \
        '<tr><td colspan=4 class=muted>No campaign-attributed usage yet.</td></tr>'

    month_rows = "".join(
        f'<tr><td class=muted>{esc(m["month"])}</td><td>{esc(m["provider"])}</td>'
        f'<td>{_money(m["est"])}</td><td class=muted>{m["unpriced"]}</td></tr>'
        for m in by_month) or '<tr><td colspan=4 class=muted>No history yet.</td></tr>'

    budget_rows = "".join(
        f'<tr><td>{esc(b["provider"])}</td>'
        f'<td class=muted>{esc(b["campaign_title"] or "organisation-wide")}</td>'
        f'<td>{_money(b["monthly_usd"], "no ceiling")}</td>'
        f'<td>{_money(b["max_job_usd"], "no ceiling")}</td>'
        f'<td class=muted>{float(b["alert_at"]) * 100:.0f}%</td>'
        f'<td>{"enabled" if b["enabled"] else "<b>disabled</b>"}</td></tr>'
        for b in budgets) or \
        '<tr><td colspan=6 class=muted>No budget set. Providers are limited only by their own accounts.</td></tr>'

    provider_options = "".join(f'<option value="{esc(p)}">{esc(p)}</option>'
                               for p in ("all", "veo", "vizard", "adobe_express", "tts"))

    alert_box = ("".join(f'<div class=warnbox>{esc(a)}</div>' for a in alerts)
                 if alerts else "")
    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
            (f'<div class=badbox>{esc(error)}</div>' if error else "")

    body = f"""<h1>Creative usage and cost</h1>{flash}{alert_box}
<div class=card>
<p class=muted><b>How to read these numbers.</b> <i>Measured</i> units are what this system
counted: source minutes submitted, clips returned, gigabytes stored. <i>Estimated</i> cost is
those units multiplied by a rate someone configured, and it is blank when no rate is set --
blank means unknown, never free. <i>Confirmed</i> cost is only ever entered from a provider
invoice; nothing in this application derives it from an estimate.</p>
<p class=muted>Vizard, Veo and some Adobe services require paid subscriptions. A provider with
no configured rate still spends money; it simply cannot be costed here.</p>
</div>

<h2>This month by provider</h2>
<div class=card><table>
<tr><th>Provider</th><th>Estimated</th><th>Confirmed</th><th>Operations</th><th>Unpriced</th>
<th>Last</th></tr>{provider_rows}</table></div>

<h2>This month, measured</h2>
<div class=card><table><tr><th>Provider</th><th>Unit</th><th>Total</th></tr>
{unit_rows}</table></div>

<h2>By campaign</h2>
<div class=card><table>
<tr><th>Campaign</th><th>Estimated</th><th>Operations</th><th>Unpriced</th></tr>
{campaign_rows}</table></div>

<h2>By month</h2>
<div class=card><table><tr><th>Month</th><th>Provider</th><th>Estimated</th><th>Unpriced</th></tr>
{month_rows}</table></div>

<h2>Budgets and provider controls</h2>
<div class=card><table>
<tr><th>Provider</th><th>Scope</th><th>Monthly ceiling</th><th>Per job</th><th>Alert at</th>
<th>State</th></tr>{budget_rows}</table>
<form method=post action="/admin/creative/usage/budget">
  <div class=two>
    <div><label>Provider</label><select name=provider>{provider_options}</select></div>
    <div><label>Campaign (blank for organisation-wide)</label>
      <select name=campaign_id>{_campaign_options(org_id)}</select></div>
  </div>
  <div class=two>
    <div><label>Monthly ceiling (USD, blank for none)</label>
      <input name=monthly_usd type=number step="0.01" min="0"></div>
    <div><label>Per-job ceiling (USD, blank for none)</label>
      <input name=max_job_usd type=number step="0.01" min="0"></div>
  </div>
  <div class=two>
    <div><label>Alert at (fraction of the monthly ceiling)</label>
      <input name=alert_at type=number step="0.05" min="0.05" max="1" value="0.8"></div>
    <div><label>Provider enabled</label>
      <select name=enabled><option value="1">enabled</option>
      <option value="0">disabled</option></select></div>
  </div>
  <button>Save budget</button>
</form>
<p class=muted>A billable operation that would breach a ceiling is refused before the provider
is called, which is the only point at which refusing is free. Disabling a provider here stops
new spending without a deploy.</p>
</div>"""
    return admin_page("Creative usage", body, "creative")


@router.post("/admin/creative/usage/budget", dependencies=[Depends(require_admin)])
async def budget_route(request: Request):
    """Set a budget. `admin`, because this authorises or withdraws spending."""
    org_id = require_org()
    form = await request.form()
    provider = str(form.get("provider") or "all")
    if provider not in ("all", "veo", "vizard", "adobe_express", "tts"):
        return RedirectResponse("/admin/creative/usage?error=Unknown+provider.",
                                status_code=303)

    def number(name: str):
        raw = str(form.get(name) or "").strip()
        if not raw:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if value >= 0 else None

    campaign = form.get("campaign_id")
    campaign_id = int(campaign) if campaign else None
    alert = number("alert_at") or 0.8
    alert = min(1.0, max(0.05, alert))
    enabled_flag = str(form.get("enabled") or "1") == "1"

    # Two upserts rather than one, because the unique indexes are partial: NULL is not equal to
    # NULL, so the organisation-wide row and a campaign row cannot share one conflict target.
    if campaign_id is None:
        q("""INSERT INTO creative_budgets
               (org_id, provider, campaign_id, monthly_usd, max_job_usd, alert_at, enabled,
                updated_by)
             VALUES (%s,%s,NULL,%s,%s,%s,%s,%s)
             ON CONFLICT (org_id, provider) WHERE campaign_id IS NULL
             DO UPDATE SET monthly_usd = excluded.monthly_usd,
                           max_job_usd = excluded.max_job_usd,
                           alert_at = excluded.alert_at, enabled = excluded.enabled,
                           updated_by = excluded.updated_by, updated_at = now()""",
          (org_id, provider, number("monthly_usd"), number("max_job_usd"), alert,
           enabled_flag, current_user()["id"]))
    else:
        q("""INSERT INTO creative_budgets
               (org_id, provider, campaign_id, monthly_usd, max_job_usd, alert_at, enabled,
                updated_by)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
             ON CONFLICT (org_id, provider, campaign_id) WHERE campaign_id IS NOT NULL
             DO UPDATE SET monthly_usd = excluded.monthly_usd,
                           max_job_usd = excluded.max_job_usd,
                           alert_at = excluded.alert_at, enabled = excluded.enabled,
                           updated_by = excluded.updated_by, updated_at = now()""",
          (org_id, provider, campaign_id, number("monthly_usd"), number("max_job_usd"),
           alert, enabled_flag, current_user()["id"]))
    audit("creative_budget_set", f"{provider} / "
                                 f"{'campaign #' + str(campaign_id) if campaign_id else 'org'}",
          f"monthly={number('monthly_usd')} per_job={number('max_job_usd')} "
          f"enabled={enabled_flag}")
    return RedirectResponse("/admin/creative/usage?msg=Budget+saved.", status_code=303)
