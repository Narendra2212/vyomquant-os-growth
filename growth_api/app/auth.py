"""Team sign-in for the admin area.

Roles (each includes the ones below it):
  owner  - everything, plus team management
  admin  - everything except team management (creator approvals, payouts)
  editor - content studio, approvals, manual posting queue, launch tracker
  viewer - dashboard and read-only pages
"""
import base64
import contextvars
import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from urllib.parse import quote, urlparse

from fastapi import HTTPException, Request

from .db import one, q

#: Ascending rank. Insertion order is load-bearing: team.py renders the role picker from
#: `list(ROLE_RANK)[::-1]`, so a role added out of order would appear out of order there.
#:
#: The numbers themselves are not load-bearing -- every comparison in the codebase is relative
#: (`rank(a) >= rank(b)`), which is what made inserting 'manager' between editor and admin a
#: renumbering rather than a migration. The `users_role_check` constraint is widened in
#: `012_org_jobs_notifications.sql`; 004 declared it and 004 is SHA-pinned.
ROLE_RANK = {"viewer": 1, "editor": 2, "manager": 3, "admin": 4, "owner": 5}
ROLE_HELP = {
    "owner": "Everything, including team management",
    "admin": "Everything except team management: creators, payouts, approvals, content",
    "manager": "Assigns and approves team tasks; content studio and approvals",
    "editor": "Content studio, approvals, manual posting, launch tracker",
    "viewer": "Dashboard and read-only pages",
}
SESSION_COOKIE = "vq_session"
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "14"))
INVITE_DAYS = 7
MIN_PASSWORD = 12
MAX_FAILS_PER_LOGIN = 5      # per 15 minutes
MAX_FAILS_PER_IP = 20        # per 15 minutes
CURRENT_USER: contextvars.ContextVar = contextvars.ContextVar("current_user", default=None)


@dataclass(frozen=True, slots=True)
class RequestCtx:
    """Per-request facts the renderer needs but the admin_page signature does not carry.

    Set in require_role, which already runs on every guarded page, so the sidebar can read the
    current path and the collapse cookie without threading two more arguments through all
    twelve admin_page call sites.
    """

    path: str
    nav_collapsed: frozenset


REQUEST_CTX: contextvars.ContextVar = contextvars.ContextVar("request_ctx", default=None)

#: Session cookie holding the collapsed sidebar groups. Declared here rather than in nav.py
#: because registry imports auth, so auth must stay upstream of both at module level.
NAV_COLLAPSE_COOKIE = "vq_nav"


def _nav_collapsed(request: Request) -> frozenset:
    """Collapsed sidebar groups from the cookie, filtered to the known group names.

    The cookie is attacker-controlled, so its value is never rendered: it is intersected with
    the closed GROUP_ORDER vocabulary and anything unrecognised is dropped. registry is
    imported inside the function to keep auth upstream of it in the import graph.
    """
    try:
        from .registry import GROUP_ORDER
    except Exception:
        return frozenset()
    raw = request.cookies.get(NAV_COLLAPSE_COOKIE, "") or ""
    return frozenset(token for token in raw.split(".") if token in GROUP_ORDER)


def request_ctx():
    """The current RequestCtx, or None outside a guarded request."""
    return REQUEST_CTX.get()


# ---------------- passwords ----------------

def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    n, r, p = 2 ** 14, 8, 1
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(pw: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        hashlib.scrypt(b"x", salt=b"0" * 16, n=2 ** 14, r=8, p=1, dklen=32)  # keep timing similar
        return False
    _, n, r, p, salt, dk = stored.split("$")
    test = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    return hmac.compare_digest(test, base64.b64decode(dk))


def password_problem(pw: str) -> str | None:
    if len(pw) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if pw.lower() in {"password1234", "vyomquant123", "123456789012", "qwertyuiop12"}:
        return "That password is too common."
    return None


def _h(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


# ---------------- bootstrap ----------------

def bootstrap_owner():
    """First start: create the owner from ADMIN_USER / ADMIN_PASSWORD so someone can sign in."""
    if one("SELECT 1 FROM users LIMIT 1"):
        return None
    login = os.getenv("ADMIN_USER", "").strip().lower()
    pw = os.getenv("ADMIN_PASSWORD", "")
    if not login or not pw:
        return None
    name = os.getenv("ADMIN_NAME", login.split("@")[0].title())
    q("INSERT INTO users (email, name, role, password_hash) VALUES (%s,%s,'owner',%s) ON CONFLICT DO NOTHING",
      (login, name, hash_password(pw)))
    return login


# ---------------- sessions ----------------

def create_session(user_id: int, request: Request) -> str:
    token = secrets.token_urlsafe(32)
    q(f"""INSERT INTO sessions (token_hash, user_id, expires_at, ip_hash, user_agent)
          VALUES (%s,%s, now() + interval '{SESSION_DAYS} days', %s, %s)""",
      (_h(token), user_id, _h(client_ip(request)), (request.headers.get("user-agent") or "")[:200]))
    q("UPDATE users SET last_login_at=now() WHERE id=%s", (user_id,))
    return token


def session_user(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    # org_id rides along on the session lookup so orgs.require_org() needs no second query:
    # every new-module page would otherwise pay a round trip to learn its own tenant.
    return one("""SELECT u.id, u.email, u.name, u.role, u.org_id FROM sessions s JOIN users u ON u.id=s.user_id
                  WHERE s.token_hash=%s AND s.expires_at > now() AND u.active""", (_h(token),))


def end_session(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        q("DELETE FROM sessions WHERE token_hash=%s", (_h(token),))


def is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def set_session_cookie(response, token: str, request: Request):
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
                        secure=is_https(request), samesite="lax", path="/")


# ---------------- throttling ----------------

def throttled(login: str, request: Request) -> bool:
    row = one("""SELECT count(*) FILTER (WHERE login=%s AND NOT ok) per_login,
                        count(*) FILTER (WHERE ip_hash=%s AND NOT ok) per_ip
                 FROM login_attempts WHERE at > now() - interval '15 minutes'""",
              (login, _h(client_ip(request))))
    return row["per_login"] >= MAX_FAILS_PER_LOGIN or row["per_ip"] >= MAX_FAILS_PER_IP


def record_attempt(login: str, request: Request, ok: bool):
    q("INSERT INTO login_attempts (login, ip_hash, ok) VALUES (%s,%s,%s)", (login, _h(client_ip(request)), ok))
    q("DELETE FROM login_attempts WHERE at < now() - interval '30 days'")


# ---------------- authorisation dependency ----------------

def _same_origin(request: Request) -> bool:
    """Browsers always send Origin (or Referer) on cross-site POSTs; reject those that don't match our host."""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src or src == "null":
        return src is None
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlparse(src).netloc == host


def require_role(min_role: str):
    async def dep(request: Request):  # async so the user is visible to the page renderer (contextvar)
        user = session_user(request)
        if not user:
            if request.method == "GET":
                nxt = quote(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
                raise HTTPException(303, headers={"Location": f"/login?next={nxt}"})
            raise HTTPException(401, "Sign in required")
        if request.method != "GET" and not _same_origin(request):
            raise HTTPException(403, "Cross-site request blocked")
        if ROLE_RANK[user["role"]] < ROLE_RANK[min_role]:
            raise HTTPException(403, f"Your role ({user['role']}) can't do this. Ask an admin.")
        CURRENT_USER.set(user)
        REQUEST_CTX.set(RequestCtx(request.url.path, _nav_collapsed(request)))
        request.state.user = user
        return user
    return dep


def current_user():
    return CURRENT_USER.get()


def audit(action: str, target: str = "", detail: str = "", user=None):
    u = user or CURRENT_USER.get()
    q("INSERT INTO audit_log (user_id, action, target, detail) VALUES (%s,%s,%s,%s)",
      (u["id"] if u else None, action, str(target)[:200], str(detail)[:500]))
