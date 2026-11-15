"""Admin-only connector registry and safe health probes for Growth OS.

This module intentionally does not expose an arbitrary URL proxy. Service URLs and
credentials come only from process environment variables. It provides read-only
connection tests; business operations should be added as typed adapter methods.
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse

from . import registry
from .actions import ACTIONS
from .auth import audit
from .common import require_admin
from .ui import admin_page, esc

router = APIRouter(tags=["integrations"])


@dataclass(frozen=True)
class Connector:
    key: str
    label: str
    base_env: str
    probe_path_env: str
    default_probe_path: str
    auth_kind: str = "bearer"
    token_env: str | None = None
    username_env: str | None = None
    password_env: str | None = None
    note: str = ""


def _connector_from_entry(entry) -> Connector:
    """Build a probe connector from one registry entry (R11.2).

    The connector table used to be a second hand-maintained list of the same seven
    products. Deriving it means a registry edit cannot leave the probe layer behind.
    """
    secrets = entry.probe_secret_envs
    token_env = username_env = password_env = None
    if entry.probe_auth == "basic" and len(secrets) >= 2:
        username_env, password_env = secrets[0], secrets[1]
    elif secrets:
        token_env = secrets[0]
    return Connector(
        key=entry.key,
        label=entry.label,
        base_env=entry.base_env,
        probe_path_env=entry.probe_path_env,
        default_probe_path=entry.default_probe_path,
        auth_kind=entry.probe_auth or "bearer",
        token_env=token_env,
        username_env=username_env,
        password_env=password_env,
        note=entry.purpose,
    )


CONNECTORS: tuple[Connector, ...] = tuple(
    _connector_from_entry(entry) for entry in registry.PROBEABLE
)


def _build_opener():
    """The single place outbound requests get an opener, so tests can bind a stub."""
    return urllib.request.build_opener(_NoCrossHostRedirect)


_BY_KEY = {connector.key: connector for connector in CONNECTORS}


def _env(name: str | None) -> str:
    return os.getenv(name, "").strip() if name else ""


def _safe_base(raw: str) -> str:
    """Accept only an origin URL; no embedded credentials, path, query or fragment."""
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        # Force invalid ports to raise ValueError here, not during request construction.
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        return ""
    return raw.rstrip("/")


class _NoCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _configured(connector: Connector) -> tuple[str, dict[str, str], bool, str]:
    base = _safe_base(_env(connector.base_env))
    if not base:
        return "", {}, False, "Set a valid HTTP(S) origin in " + connector.base_env + "."

    headers = {"Accept": "application/json", "User-Agent": "VyomQuant-GrowthOS/1.0"}
    if connector.auth_kind == "none":
        return base, headers, True, ""

    token = _env(connector.token_env)

    # Mautic installations may use OAuth2 bearer tokens or Basic authentication.
    # Default to the existing bearer-token behavior for backward compatibility.
    if connector.key == "mautic" and _env("MAUTIC_AUTH_MODE").lower() == "basic":
        username, password = _env("MAUTIC_USERNAME"), _env("MAUTIC_PASSWORD")
        if username and password:
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        else:
            return base, {}, False, "Set both MAUTIC_USERNAME and MAUTIC_PASSWORD for Basic authentication."
    elif connector.auth_kind == "raw" and token:
        headers["Authorization"] = token
    elif connector.auth_kind == "bearer" and token:
        headers["Authorization"] = f"Bearer {token}"
    elif connector.auth_kind == "chatwoot" and token:
        headers["api_access_token"] = token
    elif connector.auth_kind == "n8n" and token:
        headers["X-N8N-API-KEY"] = token
    elif connector.auth_kind == "basic":
        username, password = _env(connector.username_env), _env(connector.password_env)
        if username and password:
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        else:
            return base, {}, False, "Set both " + str(connector.username_env) + " and " + str(connector.password_env) + "."

    if connector.auth_kind not in ("none",) and not any(k in headers for k in ("Authorization", "api_access_token", "X-N8N-API-KEY")):
        return base, {}, False, "Set the required credential variable for this connector."
    return base, headers, True, ""


def _probe(connector: Connector) -> dict[str, Any]:
    base, headers, configured, config_note = _configured(connector)
    result: dict[str, Any] = {
        "key": connector.key, "name": connector.label, "configured": configured,
        "status": "not_configured", "http_status": None,
        "detail": config_note or connector.note,
    }
    if not configured:
        return result

    path = _env(connector.probe_path_env) or connector.default_probe_path
    # Paths are local configuration only. Require a relative path to prevent origin override.
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        result.update(status="configuration_error", detail=f"{connector.probe_path_env} must be a relative path beginning with one slash.")
        return result
    url = base + path
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_opener()
    try:
        with opener.open(request, timeout=4) as response:
            result["http_status"] = response.status
            result["status"] = "connected" if 200 <= response.status < 300 else "http_error"
            result["detail"] = "Read-only probe succeeded." if result["status"] == "connected" else f"Service returned HTTP {response.status}."
    except urllib.error.HTTPError as exc:
        result["http_status"] = exc.code
        if exc.code in (401, 403):
            result.update(status="auth_error", detail="Service is reachable but rejected credentials or permissions.")
        elif exc.code == 404:
            result.update(status="endpoint_mismatch", detail=f"Service is reachable; verify {connector.probe_path_env} for your installed version.")
        else:
            result.update(status="http_error", detail=f"Service returned HTTP {exc.code}.")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result.update(status="unreachable", detail=f"Could not reach service ({type(exc).__name__}); check service state and URL.")
    except Exception as exc:  # Do not leak response bodies, headers, or exception messages.
        result.update(status="probe_error", detail=f"Probe failed ({type(exc).__name__}).")
    return result


@router.get("/integrations/status", dependencies=[Depends(require_admin)])
def integration_status() -> dict[str, Any]:
    """Return connector readiness without revealing configured URLs or credentials."""
    with ThreadPoolExecutor(max_workers=len(CONNECTORS)) as pool:
        rows = list(pool.map(_probe, CONNECTORS))
    return {
        "connectors": rows,
        "configured": sum(bool(row["configured"]) for row in rows),
        "connected": sum(row["status"] == "connected" for row in rows),
    }


@router.post("/integrations/{provider}/test", dependencies=[Depends(require_admin)])
def test_integration(provider: str) -> dict[str, Any]:
    connector = _BY_KEY.get(provider)
    if connector is None:
        raise HTTPException(status_code=404, detail="Unknown integration")
    return _probe(connector)


@router.get("/admin/integrations", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def integrations_page() -> str:
    payload = integration_status()
    cards = []
    for row in payload["connectors"]:
        status = row["status"].replace("_", " ").title()
        style = "ok" if row["status"] == "connected" else ("warn" if row["status"] == "not_configured" else "bad")
        cards.append(
            '<div class="card"><div class="row" style="justify-content:space-between">'
            f'<h2 style="margin:0">{esc(row["name"])}</h2><span class="pill {style}">{esc(status)}</span></div>'
            f'<p class="muted">{esc(row["detail"])}</p>'
            f'<p class="muted">HTTP status: {esc(row["http_status"] if row["http_status"] is not None else "—")}</p>'
            f'<form method="post" action="/integrations/{esc(row["key"])}/test"><button class="ghost">Test connection</button></form></div>'
        )
    # Every count on this page is derived from CONNECTORS, which is derived from the registry.
    # A hardcoded total renders a nonsense ratio (8/7) the moment a connector is added, and
    # nothing fails: the page is just quietly wrong.
    total = len(CONNECTORS)
    slots = f'{total} connector slot' + ('' if total == 1 else 's')
    body = (
        f'<h1>Integrations</h1><p class="muted">{slots}. Configure service URLs and credentials in the local environment; secrets are never shown here.</p>'
        + f'<div class="grid"><div class="card"><div class="muted">Configured</div><h2>{payload["configured"]}/{total}</h2></div>'
        + f'<div class="card"><div class="muted">Connected</div><h2>{payload["connected"]}/{total}</h2></div></div>'
        + ''.join(cards)
    )

    body += r'''
    <section class="card" id="vqIntegrationActionsPanel">
      <h2>Provider actions</h2>
      <p class="muted">Run only the allow-listed operations supported by each configured provider. Writes are limited by the backend action catalog.</p>
      <div class="grid">
        <label>Provider
          <select id="vqProvider"></select>
        </label>
        <label>Action
          <select id="vqAction"></select>
        </label>
      </div>
      <label for="vqPayload">JSON payload (use {} for list/read actions)</label>
      <textarea id="vqPayload" rows="7" style="width:100%;font-family:monospace">{}</textarea>
      <div style="display:flex;gap:.5rem;align-items:center;margin-top:.75rem">
        <button type="button" class="ghost" id="vqRunAction">Run action</button>
        <span id="vqActionState" class="muted" role="status" aria-live="polite"></span>
      </div>
      <pre id="vqActionResult" style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:24rem;overflow:auto" aria-live="polite"></pre>
    </section>
    <script>
    (() => {
      const provider = document.getElementById("vqProvider");
      const action = document.getElementById("vqAction");
      const payload = document.getElementById("vqPayload");
      const state = document.getElementById("vqActionState");
      const result = document.getElementById("vqActionResult");
      let catalog = {};
      const setText = (el, value) => { el.textContent = value; };
      function fillActions() {
        const names = catalog[provider.value] || [];
        action.replaceChildren();
        names.forEach(name => {
          const option = document.createElement("option");
          option.value = name;
          option.textContent = name;
          action.appendChild(option);
        });
      }
      async function loadCatalog() {
        state.textContent = "Loading actions…";
        try {
          const response = await fetch("/integrations/actions", {
            headers: { "Accept": "application/json" },
            credentials: "same-origin"
          });
          const data = await response.json();
          if (!response.ok) throw new Error(data.detail || ("HTTP " + response.status));
          catalog = data.providers || {};
          provider.replaceChildren();
          Object.keys(catalog).sort().forEach(name => {
            const option = document.createElement("option");
            option.value = name;
            option.textContent = name;
            provider.appendChild(option);
          });
          fillActions();
          state.textContent = "Actions loaded.";
        } catch (error) {
          state.textContent = "Could not load actions: " + error.message;
        }
      }
      provider.addEventListener("change", fillActions);
      document.getElementById("vqRunAction").addEventListener("click", async () => {
        const p = provider.value;
        const a = action.value;
        if (!p || !a) { state.textContent = "Choose a provider and action."; return; }
        let body = {};
        try {
          body = JSON.parse(payload.value || "{}");
          if (!body || Array.isArray(body) || typeof body !== "object") {
            throw new Error("Payload must be a JSON object.");
          }
        } catch (error) { state.textContent = "Invalid JSON: " + error.message; return; }
        const isRead = a.startsWith("list_");
        state.textContent = "Running " + p + " / " + a + "…";
        result.textContent = "";
        try {
          const response = await fetch("/integrations/" + encodeURIComponent(p) +
            "/actions/" + encodeURIComponent(a), {
              method: isRead ? "GET" : "POST",
              credentials: "same-origin",
              headers: isRead ? { "Accept": "application/json" } :
                { "Accept": "application/json", "Content-Type": "application/json" },
              ...(isRead ? {} : { body: JSON.stringify(body) })
            });
          const text = await response.text();
          let display = text;
          try { display = JSON.stringify(JSON.parse(text), null, 2); } catch (_) {}
          result.textContent = display;
          state.textContent = response.ok ? "Action completed (HTTP " + response.status + ")." :
            "Action failed (HTTP " + response.status + ").";
        } catch (error) {
          state.textContent = "Request failed: " + error.message;
        }
      });
      loadCatalog();
    })();
    </script>
    '''
    return admin_page("Integrations", body, "integrations")


# ---- Typed, allow-listed service operations (no arbitrary URL proxy) ----
# The catalog itself lives in actions.py, a leaf module that imports nothing from this package so
# registry.py can validate against it without an integrations <-> registry cycle. Kept under the
# original private name here so existing callers and tests need no change.
_ACTIONS = ACTIONS


def _audit_action(provider: str, action: str, status: int) -> None:
    """Record a write action. Guarded: an audit failure must not fail the action."""
    try:
        audit("integration_action", provider + "/" + action, "http_status=" + str(status))
    except Exception:
        pass


def _action_headers(provider: str) -> tuple[str, dict[str, str]]:
    connector = _BY_KEY[provider]
    base, headers, configured, note = _configured(connector)
    if not configured:
        raise HTTPException(status_code=424, detail=note)
    if provider == "posthog":
        # Event ingestion uses a project key, not a personal API key.
        project_key = _env("POSTHOG_PROJECT_KEY")
        if not project_key:
            raise HTTPException(status_code=424, detail="Set POSTHOG_PROJECT_KEY for event capture.")
        headers["Content-Type"] = "application/json"
        return base, headers
    headers["Content-Type"] = "application/json"
    return base, headers


#: The issue states Sentry accepts on PUT /api/0/issues/{issue_id}/.
_SENTRY_STATUSES = frozenset({"resolved", "unresolved", "ignored"})

#: Methods that carry a request body, and so must pass the allow-list. Before this set
#: existed only POST was validated, so a PUT or PATCH write went out with no body at all --
#: unable to do its job -- and skipped `_validated_payload` entirely, which is the
#: allow-list R6.2-R6.5 require of every write. `sentry.resolve_issue` is a PUT and was both
#: unvalidated and inert.
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


def _validated_payload(provider: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Reject unknown fields and unsafe implicit sends; this API only creates drafts/records."""
    if provider == "postmill" and action == "create_post_draft":
        allowed = {"title", "content", "channelIds", "scheduledAt", "status"}
        if set(payload) - allowed or not isinstance(payload.get("content"), str) or not payload["content"].strip():
            raise HTTPException(422, detail="Expected content and optional title, channelIds, scheduledAt, status fields.")
        # Never silently publish; require explicit draft status regardless of caller input.
        payload = dict(payload)
        payload["status"] = "draft"
        return payload
    if provider == "twenty" and action == "create_person":
        if set(payload) - {"name", "email", "jobTitle", "companyId"} or not (payload.get("name") or payload.get("email")):
            raise HTTPException(422, detail="Expected name and/or email, with optional jobTitle/companyId.")
        return {"name": payload.get("name", ""), "emails": {"primaryEmail": payload.get("email", "")}, "jobTitle": payload.get("jobTitle", "")}
    if provider == "twenty" and action == "update_person":
        # R19.1 and R19.2: a CRM_Sync update carries the name, the email and the subscription
        # state, and nothing else. The email is reshaped into the `emails.primaryEmail` shape
        # that `create_person` already uses, so one wire shape serves both writes.
        #
        # Any non-empty subset is accepted, because the two callers R19 describes differ: a
        # profile change updates name and email, a subscription change updates the state on
        # its own. An empty body is still refused -- a PATCH carrying nothing is a call that
        # cannot do its job, which is the inert write R6.5 exists to catch.
        #
        # `subscriptionState` is a custom field on the Twenty person object rather than part
        # of the stock schema, so its wire name is a deployment fact rather than a Twenty
        # constant. Task 15.3 is what exercises it against a real instance.
        allowed = {"name", "email", "subscriptionState"}
        if not payload or set(payload) - allowed:
            raise HTTPException(422, detail="Expected at least one of name, email, "
                                            "subscriptionState, and no other field.")
        body: dict[str, Any] = {}
        if "name" in payload:
            body["name"] = payload["name"]
        if "email" in payload:
            body["emails"] = {"primaryEmail": payload["email"]}
        if "subscriptionState" in payload:
            body["subscriptionState"] = payload["subscriptionState"]
        return body
    if provider == "posthog" and action == "capture_event":
        if set(payload) - {"event", "distinct_id", "properties", "timestamp"} or not isinstance(payload.get("event"), str) or not isinstance(payload.get("distinct_id"), str):
            raise HTTPException(422, detail="Expected event and distinct_id strings; optional properties/timestamp.")
        return {"api_key": _env("POSTHOG_PROJECT_KEY"), **payload}
    if provider == "listmonk" and action == "create_subscriber":
        if set(payload) - {"email", "name", "status", "lists", "attribs"} or not isinstance(payload.get("email"), str) or "@" not in payload["email"]:
            raise HTTPException(422, detail="A valid email is required; optional name/status/lists/attribs.")
        return {"email": payload["email"], "name": payload.get("name", ""), "status": payload.get("status", "enabled"), "lists": payload.get("lists", []), "attribs": payload.get("attribs", {})}
    if provider == "mautic" and action == "create_contact":
        allowed = {"firstname", "lastname", "email", "company", "tags"}
        if set(payload) - allowed or not (payload.get("email") or payload.get("firstname")):
            raise HTTPException(422, detail="Expected email or firstname, with optional firstname/lastname/company/tags.")
        return payload
    if provider == "sentry" and action == "resolve_issue":
        # The one write Sentry exposes here, and the one field it may carry. `status` is
        # pinned to the values Sentry accepts rather than passed through: this body reaches a
        # PUT that mutates an error record, and an unrecognised value is a no-op on their
        # side, which would read as success here.
        if set(payload) - {"status"} or payload.get("status") not in _SENTRY_STATUSES:
            raise HTTPException(422, detail="Expected a single status field, one of: "
                                + ", ".join(sorted(_SENTRY_STATUSES)) + ".")
        return {"status": payload["status"]}
    raise HTTPException(422, detail="This action does not accept a request body.")


@router.get("/integrations/actions", dependencies=[Depends(require_admin)])
def integration_actions_catalog() -> dict[str, Any]:
    """List supported operations so the UI can render provider-specific controls."""
    grouped: dict[str, list[str]] = {}
    for provider, action in _ACTIONS:
        grouped.setdefault(provider, []).append(action)
    return {"providers": grouped, "note": "Writes are restricted to record creation and draft creation; no campaign sends or social publishing are exposed here."}


#: Placeholders in a catalog path template, in `str.format` syntax. Named here because
#: `call_action` has to know which parameters a template needs before it substitutes any, so
#: that a missing one fails closed instead of travelling to the remote end inside the URL.
_PATH_PARAM = re.compile(r"\{([^{}]+)\}")


def call_action(provider: str, action: str, *,
                path_params: dict[str, str] | None = None,
                query: dict[str, str] | None = None,
                payload: dict[str, Any] | None = None,
                timeout: int = 10) -> tuple[int, Any]:
    """The single place a credential meets a socket (R19.1, R19.2, R22.3).

    Refuses any pair absent from `ACTIONS`, percent-encodes every path parameter, and accepts
    no caller-supplied origin: the base comes from `_action_headers` and `_safe_base`, so there
    is no argument through which a caller could point the request at another host.

    `query` is appended to the template with the same encoding, and with `&` when the template
    already carries a query of its own. It exists because a catalog path is a fixed template
    while a page size or a filter value is per-call data, and the alternative -- a caller
    building its own URL -- is the second outbound path this function exists to prevent.

    One outbound path matters more than avoiding a refactor of a tested module. Two paths means
    two places where a credential could be logged, a redirect followed cross-host, or a
    response body leaked into an error message.

    Returns `(http_status, body)` and raises `HTTPException` for a refusal or a transport
    failure, with the mapping the admin route has always used: 401 and 403 become 502 and name
    only the status, 429 becomes 503, any other non-2xx becomes 502 carrying only the status
    number, and an unreachable host becomes 502 carrying only the exception type name. No
    response body, header, URL or credential reaches any message, which is what R22.3 asks of
    this function in particular, since it is the one holding all three.

    `payload` is the prepared body rather than caller input. `run_integration_action` applies
    `_validated_payload` before delegating here, so the allow-list stays with the untrusted
    HTTP surface that needs it; a caller building its own body owns the shape it sends.

    The body is whatever the remote end returned, so a JSON array comes back as a list. The
    annotation says `Any` rather than `dict` for that reason.
    """
    spec = _ACTIONS.get((provider, action))
    if spec is None:
        raise HTTPException(status_code=404, detail="Unsupported integration action")
    method, path, payload_mode = spec

    # Percent-encoded with an empty safe set, so a path parameter cannot introduce a path
    # segment, a query parameter or a fragment. An email holding "/" or "?" is data here,
    # never structure.
    supplied = {name: urllib.parse.quote(str(value), safe="")
                for name, value in (path_params or {}).items()}
    required = set(_PATH_PARAM.findall(path))
    missing = sorted(required - set(supplied))
    unused = sorted(set(supplied) - required)
    if missing or unused:
        # Fails closed, and says which. Before this check a template went out with a literal
        # "{email}" still in it and the remote end answered 404, which reads like a missing
        # record rather than a missing argument. An unused parameter is refused too, because a
        # caller passing one has misread the template and the next reader would not see it.
        trouble = []
        if missing:
            trouble.append("missing " + ", ".join(missing))
        if unused:
            trouble.append("unused " + ", ".join(unused))
        raise HTTPException(status_code=422,
                            detail=provider + "/" + action + " path parameters: "
                                   + "; ".join(trouble) + ".")
    path = path.format(**supplied)

    # Appended after substitution, and with "&" when the template already carries a query of
    # its own -- `twenty/find_person` does. `urlencode` percent-encodes keys and values, so a
    # query value is data here for the same reason a path parameter is.
    if query:
        path = path + ("&" if "?" in path else "?") + urllib.parse.urlencode(query)

    base, headers = _action_headers(provider)
    if payload_mode == "posthog_event":
        # Cloud deployments may use a dedicated ingestion origin (US/EU or self-hosted).
        # If explicitly configured but invalid, fail closed instead of silently falling back.
        raw_ingest_base = _env("POSTHOG_INGEST_BASE_URL")
        ingest_base = _safe_base(raw_ingest_base) if raw_ingest_base else base
        if not ingest_base:
            raise HTTPException(
                status_code=424,
                detail="POSTHOG_INGEST_BASE_URL must be a valid HTTP(S) origin when set.",
            )
        url = ingest_base + path
    else:
        url = base + path

    data = None
    if method in _BODY_METHODS:
        data = json.dumps(payload or {}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = _build_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(1_000_000)
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {"text_response": raw.decode("utf-8", errors="replace")[:2000]}
            if method != "GET":
                _audit_action(provider, action, response.status)
            return response.status, body
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(status_code=502, detail=f"{provider} rejected credentials or permissions (HTTP {exc.code}).") from None
        if exc.code == 429:
            raise HTTPException(status_code=503, detail=f"{provider} rate-limited the request; retry later.") from None
        raise HTTPException(status_code=502, detail=f"{provider} API returned HTTP {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach {provider} ({type(exc).__name__}).") from None


@router.api_route("/integrations/{provider}/actions/{action}", methods=["GET", "POST"], dependencies=[Depends(require_admin)])
def run_integration_action(provider: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute one allow-listed API operation. Does not accept caller-controlled URLs.

    Keeps the concerns that belong to an untrusted HTTP surface -- the method guards, the
    payload allow-list and their 422s -- and delegates the request itself to `call_action`,
    which is the only function in this module that opens a socket.

    An action whose path template carries a placeholder is not reachable from here: this route
    takes a body, not path parameters, so `call_action` refuses it as a missing parameter. That
    is deliberate. Those actions exist for CRM_Sync and Error_Bridge, which supply the person
    id or issue id they are addressing; a caller-controlled path segment arriving over HTTP is
    exactly what the catalog exists to prevent.
    """
    spec = _ACTIONS.get((provider, action))
    if spec is None:
        raise HTTPException(status_code=404, detail="Unsupported integration action")
    method, _path, payload_mode = spec
    if method == "GET" and payload:
        raise HTTPException(status_code=422, detail="GET actions do not accept a payload.")
    if method in _BODY_METHODS and payload_mode == "none":
        raise HTTPException(status_code=422, detail="This action is read-only.")
    if method == "GET" and payload_mode != "none":
        raise HTTPException(status_code=422, detail="This action requires POST.")

    # Configuration rather than per-call data: the account id is an environment fact, so it is
    # resolved here and handed over as a path parameter like any other.
    path_params: dict[str, str] = {}
    if provider == "chatwoot":
        account_id = _env("CHATWOOT_ACCOUNT_ID")
        if not account_id.isdigit():
            raise HTTPException(status_code=424, detail="Set CHATWOOT_ACCOUNT_ID to your Chatwoot account ID.")
        path_params["account_id"] = account_id

    clean = _validated_payload(provider, action, payload or {}) if method in _BODY_METHODS else None
    status, body = call_action(provider, action, path_params=path_params, payload=clean)
    return {"provider": provider, "action": action, "ok": 200 <= status < 300,
            "http_status": status, "data": body}
