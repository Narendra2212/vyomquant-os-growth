"""Sign-in, invites, account and team management pages."""
import os
import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import auth
from .auth import ROLE_HELP, ROLE_RANK, _h, audit, require_role
from .db import one, q
from .ui import STYLE, admin_page, esc

router = APIRouter()
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")
PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")


def _bare(title: str, inner: str) -> str:
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{esc(title)} · VyomQuant Growth</title><style>{STYLE}</style></head><body>
<main style="max-width:420px;padding-top:9vh"><div style="font-weight:700;font-size:20px;margin-bottom:14px">Vyom<span style="color:var(--accent)">Quant</span> Growth</div>
<div class=card>{inner}</div></main></body></html>"""


def _safe_next(nxt: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/admin"


# ---------------- sign in / out ----------------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/admin", error: str = ""):
    if auth.session_user(request):
        return RedirectResponse(_safe_next(next), status_code=303)
    err = f"<div class=badbox>{esc(error)}</div>" if error else ""
    return _bare("Sign in", f"""<h1 style="margin-top:0">Sign in</h1>{err}
<form method=post action="/login"><input type=hidden name=next value="{esc(_safe_next(next))}">
<label>Email</label><input name=login autocomplete=username required autofocus>
<label style="display:block;margin-top:10px">Password</label><input name=password type=password autocomplete=current-password required>
<button style="margin-top:14px;width:100%">Sign in</button></form>
<p class=muted style="margin-bottom:0">No account? Ask your team owner for an invite link.</p>""")


@router.post("/login")
def login(request: Request, login: str = Form(...), password: str = Form(...), next: str = Form("/admin")):
    login = login.strip().lower()
    if auth.throttled(login, request):
        return RedirectResponse("/login?error=Too+many+attempts.+Wait+15+minutes.", status_code=303)
    u = one("SELECT * FROM users WHERE email=%s AND active", (login,))
    ok = bool(u) and auth.verify_password(password, u["password_hash"])
    auth.record_attempt(login, request, ok)
    if not ok:
        return RedirectResponse(f"/login?error=Wrong+email+or+password.&next={_safe_next(next)}", status_code=303)
    token = auth.create_session(u["id"], request)
    audit("login", u["email"], user=u)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    auth.set_session_cookie(resp, token, request)
    return resp


@router.post("/logout")
def logout(request: Request):
    signed_in = auth.session_user(request)
    if signed_in:
        audit("logout", signed_in["email"], user=signed_in)   # R12.1
    auth.end_session(request)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.SESSION_COOKIE, path="/")
    return resp


# ---------------- invites ----------------

def _invite_user(uid: int) -> str:
    token = secrets.token_urlsafe(24)
    q(f"""UPDATE users SET invite_token_hash=%s, invite_expires_at=now() + interval '{auth.INVITE_DAYS} days' WHERE id=%s""",
      (_h(token), uid))
    return f"{PUBLIC_URL}/invite/{token}"


def _invited(token: str):
    return one("SELECT * FROM users WHERE invite_token_hash=%s AND invite_expires_at > now() AND active", (_h(token),))


@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_page(token: str, error: str = ""):
    u = _invited(token)
    if not u:
        return _bare("Invite", "<h1 style='margin-top:0'>Link expired</h1><p>Ask your team owner for a new invite link.</p>")
    err = f"<div class=badbox>{esc(error)}</div>" if error else ""
    return _bare("Set your password", f"""<h1 style="margin-top:0">Welcome, {esc(u['name'])}</h1>
<p class=muted>You're joining as <b>{esc(u['role'])}</b>: {esc(ROLE_HELP[u['role']])}. Sign in with <b>{esc(u['email'])}</b>.</p>{err}
<form method=post><label>Choose a password (at least {auth.MIN_PASSWORD} characters)</label>
<input name=password type=password autocomplete=new-password required minlength={auth.MIN_PASSWORD}>
<label style="display:block;margin-top:10px">Repeat password</label><input name=password2 type=password autocomplete=new-password required>
<button style="margin-top:14px;width:100%">Set password and sign in</button></form>""")


@router.post("/invite/{token}")
def invite_accept(token: str, request: Request, password: str = Form(...), password2: str = Form(...)):
    u = _invited(token)
    if not u:
        raise HTTPException(400, "Invite expired")
    problem = auth.password_problem(password) or (None if password == password2 else "Passwords don't match.")
    if problem:
        return RedirectResponse(f"/invite/{token}?error={problem.replace(' ', '+')}", status_code=303)
    q("UPDATE users SET password_hash=%s, invite_token_hash=NULL, invite_expires_at=NULL WHERE id=%s",
      (auth.hash_password(password), u["id"]))
    q("DELETE FROM sessions WHERE user_id=%s", (u["id"],))
    audit("invite_accepted", u["email"], user=u)
    resp = RedirectResponse("/admin", status_code=303)
    auth.set_session_cookie(resp, auth.create_session(u["id"], request), request)
    return resp


# ---------------- my account ----------------

@router.get("/account", response_class=HTMLResponse)
def account(user=Depends(require_role("viewer")), msg: str = "", error: str = ""):
    note = (f"<div class=flash>{esc(msg)}</div>" if msg else "") + (f"<div class=badbox>{esc(error)}</div>" if error else "")
    body = f"""<h1>My account</h1>{note}<div class=card><b>{esc(user['name'])}</b> <span class=muted>{esc(user['email'])}</span>
<div class=muted>Role: {esc(user['role'])}: {esc(ROLE_HELP[user['role']])}</div></div>
<form method=post class=card><b>Change password</b>
<label style="display:block;margin-top:8px">Current password</label><input name=current type=password required autocomplete=current-password>
<label style="display:block;margin-top:8px">New password</label><input name=password type=password required minlength={auth.MIN_PASSWORD} autocomplete=new-password>
<label style="display:block;margin-top:8px">Repeat new password</label><input name=password2 type=password required autocomplete=new-password>
<button style="margin-top:12px">Change password</button>
<div class=muted style="margin-top:8px">Changing your password signs out your other devices.</div></form>
<form method=post action="/logout"><button class=ghost>Sign out</button></form>"""
    return admin_page("My account", body, "account")


@router.post("/account")
def account_update(request: Request, user=Depends(require_role("viewer")), current: str = Form(...),
                   password: str = Form(...), password2: str = Form(...)):
    row = one("SELECT password_hash FROM users WHERE id=%s", (user["id"],))
    if not auth.verify_password(current, row["password_hash"]):
        return RedirectResponse("/account?error=Current+password+is+wrong.", status_code=303)
    problem = auth.password_problem(password) or (None if password == password2 else "Passwords don't match.")
    if problem:
        return RedirectResponse(f"/account?error={problem.replace(' ', '+')}", status_code=303)
    q("UPDATE users SET password_hash=%s WHERE id=%s", (auth.hash_password(password), user["id"]))
    q("DELETE FROM sessions WHERE user_id=%s", (user["id"],))
    audit("password_changed", user["email"])
    resp = RedirectResponse("/account?msg=Password+changed.", status_code=303)
    auth.set_session_cookie(resp, auth.create_session(user["id"], request), request)
    return resp


# ---------------- team management (owner) ----------------

@router.get("/admin/team", response_class=HTMLResponse)
def team_page(user=Depends(require_role("owner")), link: str = "", for_: str = "", error: str = ""):
    users = q(f"""SELECT id, email, name, role, active, password_hash IS NOT NULL AS joined,
                    to_char(last_login_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') last_login,
                    invite_expires_at > now() AS invite_open FROM users ORDER BY active DESC, id""")
    roles = list(ROLE_RANK)[::-1]
    rows = []
    for u in users:
        sel = "".join(f'<option {"selected" if r == u["role"] else ""}>{r}</option>' for r in roles)
        state = "active" if u["active"] and u["joined"] else ("invited" if u["active"] else "deactivated")
        me = u["id"] == user["id"]
        rows.append(f"""<tr><td><b>{esc(u['name'])}</b>{' <span class=pill>you</span>' if me else ''}<div class=muted>{esc(u['email'])}</div></td>
<td><span class="pill {'ok' if state == 'active' else 'warn' if state == 'invited' else 'bad'}">{state}</span></td>
<td class=muted>{esc(u['last_login'] or 'never')}</td>
<td>{'' if me else f'''<form method=post action="/admin/team/{u['id']}" class=row>
<select name=role style="width:auto">{sel}</select><button name=action value=role class=ghost>Save role</button>
<button name=action value=invite class=ghost>{'New invite link' if not u['joined'] else 'Reset password link'}</button>
<button name=action value={'deactivate' if u['active'] else 'reactivate'} class={'bad' if u['active'] else 'ok'}>{'Deactivate' if u['active'] else 'Reactivate'}</button></form>'''}</td></tr>""")
    flash = ""
    if link:
        flash = f"""<div class=card style="border-color:var(--ok)"><b>Invite link for {esc(for_)}</b> <span class=muted>(valid {auth.INVITE_DAYS} days, works once)</span>
<div class=row style="margin-top:8px"><input value="{esc(link)}" readonly onclick="this.select()" style="flex:1">
<button type=button class=ghost onclick="navigator.clipboard.writeText('{esc(link)}');this.textContent='Copied'">Copy</button></div>
<div class=muted style="margin-top:6px">Send it to them privately (WhatsApp, Slack, email). It isn't shown again.</div></div>"""
    if error:
        flash += f"<div class=badbox>{esc(error)}</div>"
    role_opts = "".join(f'<option value="{r}" {"selected" if r == "editor" else ""}>{r}: {ROLE_HELP[r]}</option>' for r in roles)
    body = f"""<h1>Team</h1>{flash}
<form method=post action="/admin/team" class=card><b>Invite a team member</b>
<div class=two style="margin-top:8px"><div><label>Name</label><input name=name required></div>
<div><label>Email</label><input name=email type=email required></div></div>
<label style="display:block;margin-top:8px">Role</label><select name=role>{role_opts}</select>
<button style="margin-top:12px">Create invite link</button></form>
<div class=card><table><tr><th>Member</th><th>Status</th><th>Last sign-in</th><th></th></tr>{''.join(rows)}</table></div>
<p><a href="/admin/activity">Activity log →</a></p>"""
    return admin_page("Team", body, "team")


@router.post("/admin/team")
def team_invite(user=Depends(require_role("owner")), name: str = Form(...), email: str = Form(...), role: str = Form("editor")):
    email = email.strip().lower()
    if role not in ROLE_RANK or "@" not in email:
        raise HTTPException(400, "Invalid email or role")
    if one("SELECT 1 FROM users WHERE email=%s", (email,)):
        return RedirectResponse("/admin/team?error=That+email+is+already+on+the+team.", status_code=303)
    # The new person joins the workspace the inviter is in now (see workspaces.py).
    org_id = user.get("org_id") or 1
    u = one("INSERT INTO users (email, name, role, org_id) VALUES (%s,%s,%s,%s) RETURNING id",
            (email, name.strip()[:80], role, org_id))
    q("INSERT INTO org_memberships (user_id, org_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
      (u["id"], org_id))
    link = _invite_user(u["id"])
    audit("user_invited", email, role)
    return RedirectResponse(f"/admin/team?link={link}&for_={email}", status_code=303)


@router.post("/admin/team/{uid}")
def team_update(uid: int, user=Depends(require_role("owner")), action: str = Form(...), role: str = Form("")):
    target = one("SELECT * FROM users WHERE id=%s", (uid,))
    if not target or uid == user["id"]:
        raise HTTPException(400, "You can't change your own account here")
    if action == "role":
        if role not in ROLE_RANK:
            raise HTTPException(400, "bad role")
        q("UPDATE users SET role=%s WHERE id=%s", (role, uid))
        audit("role_changed", target["email"], f"{target['role']} -> {role}")
    elif action == "deactivate":
        q("UPDATE users SET active=false, invite_token_hash=NULL WHERE id=%s", (uid,))
        q("DELETE FROM sessions WHERE user_id=%s", (uid,))
        audit("user_deactivated", target["email"])
    elif action == "reactivate":
        q("UPDATE users SET active=true WHERE id=%s", (uid,))
        audit("user_reactivated", target["email"])
    elif action == "invite":
        link = _invite_user(uid)
        audit("invite_link_issued", target["email"])
        return RedirectResponse(f"/admin/team?link={link}&for_={target['email']}", status_code=303)
    return RedirectResponse("/admin/team", status_code=303)


@router.get("/admin/activity", response_class=HTMLResponse)
def activity(user=Depends(require_role("admin"))):
    rows = q(f"""SELECT to_char(a.at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') at, coalesce(u.name, 'system') who,
                   a.action, a.target, a.detail FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
                 ORDER BY a.at DESC LIMIT 300""")
    tr = "".join(f"<tr><td class=muted>{r['at']}</td><td>{esc(r['who'])}</td><td><span class=pill>{esc(r['action'])}</span></td>"
                 f"<td>{esc(r['target'])}</td><td class=muted>{esc(r['detail'])}</td></tr>" for r in rows)
    return admin_page("Activity", f"<h1>Activity log</h1><div class=card><table><tr><th>When</th><th>Who</th><th>Action</th>"
                                  f"<th>Target</th><th>Detail</th></tr>{tr or '<tr><td class=muted>No activity yet</td></tr>'}</table></div>", "activity")
