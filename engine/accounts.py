"""账号、会话、Google OAuth、邮箱验证码、工作区。

只用标准库（urllib / hmac / secrets），不引入新依赖。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import smtplib
import time
import urllib.parse
import urllib.request
import uuid
from email.mime.text import MIMEText
from email.utils import formataddr

from . import db
from . import entitlements as ent

SESSION_COOKIE = "sl_session"
SESSION_DAYS = 30


# ---------------------------------------------------------------- 小工具
def _uid(prefix: str = "u") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def public_url() -> str:
    return (os.environ.get("STEMLAB_PUBLIC_URL") or "").rstrip("/")


def owner_emails() -> set[str]:
    raw = os.environ.get("STEMLAB_OWNER_EMAILS") or ""
    return {e.strip().lower() for e in raw.replace(";", ",").split(",") if e.strip()}


def saas_root() -> str:
    return db.root_dir()


# ---------------------------------------------------------------- 用户
def get_user(user_id: str) -> dict | None:
    row = db.one("SELECT * FROM users WHERE id=?", (user_id,))
    return row


def get_user_by_email(email: str) -> dict | None:
    return db.one("SELECT * FROM users WHERE lower(email)=?", ((email or "").lower(),))


def _has_owner() -> bool:
    return bool(db.one("SELECT id FROM users WHERE role='owner' LIMIT 1"))


def create_user(email: str, name: str = "", avatar: str = "", provider: str = "email",
                provider_uid: str | None = None, ip: str = "", ua: str = "") -> dict:
    email = (email or "").strip().lower()
    existing = get_user_by_email(email)
    if existing:
        user = existing
    else:
        uid = _uid("u")
        role = "owner" if (email in owner_emails() or not _has_owner()) else "user"
        db.x("INSERT INTO users(id,email,name,avatar,role,status,plan,created_at,last_login_at,last_ip) "
             "VALUES(?,?,?,?,?,?,?,?,?,?)",
             (uid, email, name or email.split("@")[0], avatar, role, "active", "free",
              time.time(), time.time(), ip))
        user = get_user(uid)
        ensure_workspace(user)
        ent.audit(user["id"], "user.create", user["id"], {"provider": provider}, ip, ua)
    prov_uid = provider_uid or email
    ident = db.one("SELECT * FROM identities WHERE provider=? AND provider_uid=?",
                   (provider, prov_uid))
    if not ident:
        # 同一邮箱在另一 provider 下登录：合并到同一个 user
        db.x("INSERT INTO identities(id,user_id,provider,provider_uid,email,created_at) "
             "VALUES(?,?,?,?,?,?)", (_uid("i"), user["id"], provider, prov_uid, email, time.time()))
    db.x("UPDATE users SET last_login_at=?, last_ip=? WHERE id=?", (time.time(), ip, user["id"]))
    return get_user(user["id"])


def ensure_workspace(user: dict) -> dict:
    ws = db.one("SELECT * FROM workspaces WHERE owner_id=? ORDER BY created_at LIMIT 1",
                (user["id"],))
    if ws:
        os.makedirs(ws["root"], exist_ok=True)
        return ws
    wid = _uid("w")
    root = os.path.join(saas_root(), "users", user["id"], wid)
    os.makedirs(os.path.join(root, "tracks"), exist_ok=True)
    db.x("INSERT INTO workspaces(id,owner_id,name,root,created_at) VALUES(?,?,?,?,?)",
         (wid, user["id"], "我的工作区", root, time.time()))
    return db.one("SELECT * FROM workspaces WHERE id=?", (wid,))


def workspace_of(user: dict) -> dict:
    return ensure_workspace(user)


# ---------------------------------------------------------------- 会话
def login_session(user_id: str, ip: str = "", ua: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.x("INSERT INTO sessions(token_hash,user_id,created_at,expires_at,revoked_at,ip,ua) "
         "VALUES(?,?,?,?,?,?,?)", (_hash(token), user_id, now, now + SESSION_DAYS * 86400,
                                   None, ip, (ua or "")[:300]))
    return token


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    row = db.one("SELECT * FROM sessions WHERE token_hash=?", (_hash(token),))
    if not row:
        return None
    if row.get("revoked_at"):
        return None
    if float(row.get("expires_at") or 0) < time.time():
        return None
    user = get_user(row["user_id"])
    if not user or user.get("status") != "active":
        return None
    return user


def revoke(token: str | None) -> None:
    if token:
        db.x("UPDATE sessions SET revoked_at=? WHERE token_hash=?", (time.time(), _hash(token)))


def revoke_all(user_id: str) -> None:
    db.x("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
         (time.time(), user_id))


# ---------------------------------------------------------------- 邮箱验证码
CODE_TTL = 600
SEND_GAP = int(os.environ.get("STEMLAB_SEND_GAP") or 60)


def _mail_log(line: str) -> None:
    p = os.path.join(saas_root(), "mail.log")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _send_mail(to: str, subject: str, body: str) -> bool:
    host = os.environ.get("STEMLAB_SMTP_HOST")
    if not host:
        _mail_log("[%s] to=%s subject=%s\n%s" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), to, subject, body))
        return False
    port = int(os.environ.get("STEMLAB_SMTP_PORT") or 465)
    user = os.environ.get("STEMLAB_SMTP_USER") or ""
    pwd = os.environ.get("STEMLAB_SMTP_PASS") or ""
    frm = os.environ.get("STEMLAB_SMTP_FROM") or user
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr(("StemLab", frm))
    msg["To"] = to
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            s = smtplib.SMTP(host, port, timeout=15)
            s.starttls()
        if user:
            s.login(user, pwd)
        s.sendmail(frm, [to], msg.as_string())
        s.quit()
        return True
    except Exception as e:
        _mail_log("SMTP 发送失败 %s: %s" % (to, e))
        return False


def email_start(email: str, ip: str = "") -> dict:
    email = (email or "").strip().lower()
    if "@" not in email or len(email) > 200:
        return {"ok": False, "msg": "邮箱格式不对"}
    row = db.one("SELECT * FROM email_codes WHERE email=?", (email,))
    now = time.time()
    if row and now - float(row.get("sent_at") or 0) < SEND_GAP:
        return {"ok": False, "msg": "发送太频繁，%d 秒后再试" % int(
            SEND_GAP - (now - float(row["sent_at"])))}
    cnt = db.one("SELECT COUNT(*) c FROM email_codes WHERE ip=? AND sent_at>?",
                 (ip, now - 3600))
    if cnt and int(cnt["c"]) >= 30:
        return {"ok": False, "msg": "这个网络今天请求太多，请稍后再试"}
    code = "".join(secrets.choice("0123456789") for _ in range(6))
    db.x("INSERT INTO email_codes(email,code_hash,expires_at,tries,sent_at,ip) "
         "VALUES(?,?,?,0,?,?) ON CONFLICT(email) DO UPDATE SET code_hash=excluded.code_hash,"
         "expires_at=excluded.expires_at, tries=0, sent_at=excluded.sent_at, ip=excluded.ip",
         (email, _hash(code), now + CODE_TTL, now, ip))
    _send_mail(email, "StemLab 登录验证码",
               "你的登录验证码是 %s，10 分钟内有效。\n如果不是你本人操作，请忽略这封邮件。" % code)
    out = {"ok": True, "msg": "验证码已发送，10 分钟内有效"}
    if os.environ.get("STEMLAB_DEV_CODES") == "1":
        out["devCode"] = code
    return out


def email_verify(email: str, code: str, ip: str = "", ua: str = "") -> dict:
    email = (email or "").strip().lower()
    code = (code or "").strip()
    row = db.one("SELECT * FROM email_codes WHERE email=?", (email,))
    if not row:
        return {"ok": False, "msg": "请先获取验证码"}
    if float(row.get("expires_at") or 0) < time.time():
        return {"ok": False, "msg": "验证码已过期，重新获取"}
    if int(row.get("tries") or 0) >= 5:
        return {"ok": False, "msg": "错误次数太多，重新获取验证码"}
    if not hmac.compare_digest(str(row["code_hash"]), _hash(code)):
        db.x("UPDATE email_codes SET tries=tries+1 WHERE email=?", (email,))
        return {"ok": False, "msg": "验证码不对"}
    db.x("DELETE FROM email_codes WHERE email=?", (email,))
    user = create_user(email, provider="email", provider_uid=email, ip=ip, ua=ua)
    token = login_session(user["id"], ip, ua)
    return {"ok": True, "user": user, "token": token}


# ---------------------------------------------------------------- Google OAuth
def _google_cfg() -> tuple[str, str, str]:
    cid = os.environ.get("GOOGLE_CLIENT_ID") or ""
    sec = os.environ.get("GOOGLE_CLIENT_SECRET") or ""
    redirect = os.environ.get("GOOGLE_REDIRECT_URI") or (
        (public_url() + "/auth/google/callback") if public_url()
        else "http://127.0.0.1:8770/auth/google/callback")
    return cid, sec, redirect


def google_enabled() -> bool:
    cid, sec, _ = _google_cfg()
    return bool(cid and sec)


def google_start(ip: str = "") -> dict:
    cid, _, redirect = _google_cfg()
    if not cid:
        return {"ok": False, "msg": "服务端还没配置 GOOGLE_CLIENT_ID"}
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = hashlib.sha256(verifier.encode()).digest()
    db.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
         ("gstate:" + state, db.jdump({"verifier": verifier, "exp": time.time() + 600,
                                       "ip": ip})))
    q = urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code",
        "scope": "openid email profile", "state": state,
        "code_challenge": _b64(challenge), "code_challenge_method": "S256",
        "access_type": "online", "prompt": "select_account",
    })
    return {"ok": True, "url": "https://accounts.google.com/o/oauth2/v2/auth?" + q,
            "state": state}


def _b64(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _post_form(url: str, data: dict, timeout: int = 20) -> dict:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _get_json(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def google_callback(code: str, state: str, ip: str = "", ua: str = "") -> dict:
    cid, sec, redirect = _google_cfg()
    kv_key = "gstate:" + (state or "")
    row = db.one("SELECT v FROM kv WHERE k=?", (kv_key,))
    if not row:
        return {"ok": False, "msg": "登录状态已失效，请重新点「用 Google 登录」"}
    info = db.jload(row["v"], {}) or {}
    db.x("DELETE FROM kv WHERE k=?", (kv_key,))
    if float(info.get("exp") or 0) < time.time():
        return {"ok": False, "msg": "登录超时，请重试"}
    try:
        tok = _post_form("https://oauth2.googleapis.com/token", {
            "code": code, "client_id": cid, "client_secret": sec,
            "redirect_uri": redirect, "grant_type": "authorization_code",
            "code_verifier": info.get("verifier") or "",
        })
    except Exception as e:
        return {"ok": False, "msg": "换取 Google 令牌失败：%s" % e}
    idt = tok.get("id_token") or ""
    if not idt:
        return {"ok": False, "msg": "Google 没有返回 id_token"}
    try:
        claims = _get_json("https://oauth2.googleapis.com/tokeninfo?id_token=" +
                           urllib.parse.quote(idt))
    except Exception as e:
        return {"ok": False, "msg": "校验 Google 身份失败：%s" % e}
    if claims.get("aud") != cid:
        return {"ok": False, "msg": "Google 身份不匹配（aud）"}
    if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        return {"ok": False, "msg": "Google 身份不匹配（iss）"}
    if str(claims.get("email_verified")).lower() not in ("true", "1"):
        return {"ok": False, "msg": "Google 邮箱未验证"}
    email = claims.get("email") or ""
    sub = claims.get("sub") or ""
    if not email or not sub:
        return {"ok": False, "msg": "Google 没有返回邮箱"}
    user = create_user(email, name=claims.get("name") or "", avatar=claims.get("picture") or "",
                       provider="google", provider_uid=sub, ip=ip, ua=ua)
    token = login_session(user["id"], ip, ua)
    return {"ok": True, "user": user, "token": token}


# ---------------------------------------------------------------- /api/me
def me(user: dict) -> dict:
    ent.refresh_subscriptions()
    user = get_user(user["id"]) or user
    plan = ent.user_plan(user)
    caps = ent.caps_for_plan(plan)
    ws = ensure_workspace(user)
    return {
        "uid": user["id"], "email": user["email"], "name": user["name"],
        "avatar": user.get("avatar") or "", "role": user["role"],
        "plan": plan, "caps": caps,
        "usage": ent.usage_summary(user["id"]),
        "quota": {"demucs_left": ent.remaining(user["id"], plan, "demucs_min"),
                  "demucs_total": ent.plan_limits(plan).get("demucs_min", 0)},
        "workspace": {"id": ws["id"], "name": ws.get("name") or "我的工作区"},
        "google": google_enabled(),
    }
