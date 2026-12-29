"""SaaS 请求层：会话上下文、登录、计费、任务、后台管理。

server.py 只在 do_* 里调这里的三类函数：
  saas.enter(self, p, method)   -> 建立上下文（未登录会直接回 401/302）
  saas.handle_get/post/patch    -> 处理新增接口（返回 True 表示已应答）
  saas.guard(self, p, payload)  -> 功能门禁（社区软锁 / 套餐配额）
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from urllib.parse import parse_qs, urlparse

from . import db
from . import accounts
from . import entitlements as ent
from . import jobs as jobs_mod
from . import project as project_mod

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(BASE, "web")
MODE_SAAS = ent.IS_SAAS

STATIC_PREFIXES = ("/css/", "/js/", "/assets/", "/docs/")
PUBLIC_PATHS = {"/login", "/login.html", "/terms", "/privacy", "/legal", "/favicon.ico",
                "/api/billing/plans"}

# 这些接口要先过套餐/软锁门禁（都是 JSON 请求体，可以安全预读）
GATED_PATHS = {"/api/separate", "/api/midi/edit", "/api/midi/ops", "/api/midi/rebuild",
               "/api/mix/auto", "/api/export", "/api/export_stems", "/api/fade_folder",
               "/api/ace/generate", "/api/arrange", "/api/melody", "/api/autoscore"}


def public_host_ok(host: str) -> bool:
    host = (host or "").split(":")[0].strip().lower()
    if host in ("127.0.0.1", "localhost", "[::1]", "::1"):
        return True
    allowed = (os.environ.get("STEMLAB_PUBLIC_HOST") or "").replace(";", ",")
    for h in [x.strip().lower() for x in allowed.split(",") if x.strip()]:
        if host == h or host.endswith("." + h):
            return True
    return False


def is_public(p: str) -> bool:
    if p in PUBLIC_PATHS:
        return True
    if p.startswith("/auth/"):
        return True
    if any(p.startswith(x) for x in STATIC_PREFIXES):
        return True
    return False


def cookie_token(h) -> str | None:
    raw = h.headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == accounts.SESSION_COOKIE:
            return v
    return None


def _secure(h) -> bool:
    proto = (h.headers.get("X-Forwarded-Proto") or "").lower()
    if proto == "https":
        return True
    return bool(os.environ.get("STEMLAB_PUBLIC_URL", "").startswith("https"))


def set_cookie(h, token: str | None) -> str:
    if not token:
        return "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % accounts.SESSION_COOKIE
    sec = "; Secure" if _secure(h) else ""
    return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (
        accounts.SESSION_COOKIE, token, accounts.SESSION_DAYS * 86400, sec)


def client_ip(h) -> str:
    for k in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
        v = (h.headers.get(k) or "").strip()
        if v:
            return v.split(",")[0].strip()
    return (h.client_address or ("",))[0] if isinstance(h.client_address, tuple) else ""


def ua(h) -> str:
    return h.headers.get("User-Agent") or ""


def bootstrap() -> None:
    db.init()
    for code, spec in ent.PLANS.items():
        db.x("INSERT INTO plans(code,name,price_cents,currency,interval,limits) "
             "VALUES(?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name,"
             "price_cents=excluded.price_cents,currency=excluded.currency,"
             "interval=excluded.interval,limits=excluded.limits",
             (code, spec["name"], spec["price_cents"], spec["currency"],
              spec["interval"], db.jdump(spec["limits"])))
    for k, v in (("demucs", 1), ("score_export", 1), ("midi_edit", 1),
                 ("export_hq", 1), ("ace", 1), ("batch", 1)):
        db.x("INSERT INTO feature_flags(key,enabled,scope,value) VALUES(?,?,?,?) "
             "ON CONFLICT(key) DO NOTHING", (k, v, "all", ""))
    jobs_mod.reap()
    ent.refresh_subscriptions()


# ---------------------------------------------------------------- 上下文
def enter(h, p: str, method: str = "GET") -> bool:
    """返回 False 表示已经写好响应，调用方直接 return。"""
    if not MODE_SAAS:
        h.sl_user = None
        h.sl_ws = None
        return True
    token = cookie_token(h)
    user = accounts.session_user(token)
    if user:
        ws = accounts.workspace_of(user)
        project_mod.set_root(ws["root"])
        h.sl_user = user
        h.sl_ws = ws
        h.sl_token = token
        return True
    h.sl_user = None
    h.sl_ws = None
    if is_public(p):
        project_mod.clear_root()
        return True
    if p.startswith("/api/"):
        h._json({"ok": False, "error": "请先登录", "code": "login_required"}, 401)
        return False
    h._send(302, b"", "text/html; charset=utf-8", extra={"Location": "/login"})
    return False


def leave() -> None:
    project_mod.clear_root()


# ---------------------------------------------------------------- 门禁
def feature_for(p: str, payload: dict | None = None, q: dict | None = None) -> str | None:
    payload = payload or {}
    q = q or {}
    if p == "/api/separate":
        return "demucs" if payload.get("engine") == "demucs" else None
    if p in ("/api/midi/edit", "/api/midi/ops", "/api/midi/rebuild"):
        return "midi_edit"
    if p == "/api/mix/auto" and payload.get("apply"):
        return "mix_auto"
    if p == "/api/score/musicxml":
        return "score_export"
    if p == "/api/score":
        fmt = str((q.get("format") or [""])[0]).lower()
        if fmt in ("svg", "musicxml", "pdf"):
            return "score_export"
        return None
    if p == "/api/score/svg":
        return "score_export"
    if p == "/api/export":
        fmt = str(payload.get("format") or "wav").lower()
        return "export_hq" if fmt in ("wav", "flac", "mp3_320", "320", "wav24") else None
    if p == "/api/export_stems":
        return "export_hq"
    if p == "/api/fade_folder":
        return "batch"
    if p == "/api/ace/generate":
        return "ace"
    if p in ("/api/arrange", "/api/melody", "/api/autoscore"):
        parts = payload.get("parts")
        if isinstance(parts, dict) and sum(1 for v in parts.values() if v) > 2:
            return "arrange_full"
        return None
    return None


def _song_key(payload: dict | None, q: dict | None) -> str:
    payload = payload or {}
    q = q or {}
    tid = payload.get("trackId") or (q.get("trackId") or [""])[0]
    if tid:
        return "t:" + str(tid)[:48]
    st = project_mod.load()
    return "p:%s:%d:%s" % (st.get("name") or "", len(st.get("tracks") or []),
                           int((st.get("bpm") or 0) * 10))


def flag_enabled(feature: str) -> bool:
    if not MODE_SAAS or not feature:
        return True
    flag = db.one("SELECT enabled FROM feature_flags WHERE key=?", (feature,))
    return flag is None or bool(int(flag.get("enabled") or 0))


def guard(h, p: str, payload: dict | None = None, q: dict | None = None) -> bool:
    """True = 放行；False = 已回 402/401。"""
    feature = feature_for(p, payload, q)
    if not feature:
        return True
    if MODE_SAAS:
        flag = db.one("SELECT enabled FROM feature_flags WHERE key=?", (feature,))
        if flag is not None and not int(flag.get("enabled") or 0):
            h._json({"ok": False, "error": "这个功能暂时关闭（维护中）",
                     "code": "feature_disabled", "feature": feature}, 402)
            return False
        res = ent.gate(getattr(h, "sl_user", None), feature)
        if not res.get("ok"):
            code = 401 if res.get("code") == "login_required" else 402
            h._json({"ok": False, "error": res.get("msg"), **res}, code)
            return False
        return True
    key = _song_key(payload, q)
    res = ent.community_gate(feature, key)
    if not res.get("ok"):
        h._json({"ok": False, "error": res.get("msg"), **res}, 402)
        return False
    ent.community_consume(feature, key)
    return True


# ---------------------------------------------------------------- 路由：GET
def _serve_html(h, name: str):
    path = os.path.join(WEB, name)
    if not os.path.isfile(path):
        h._err("页面不存在", 404)
        return
    with open(path, "rb") as f:
        body = f.read()
    h._send(200, body, "text/html; charset=utf-8")


def handle_get(h, p: str, q: dict) -> bool:
    if p in ("/login", "/login.html"):
        _serve_html(h, "login.html")
        return True
    if p in ("/terms", "/privacy", "/legal"):
        _serve_html(h, "legal.html")
        return True
    if p == "/admin" or p.startswith("/admin/"):
        user = getattr(h, "sl_user", None)
        if not user or user.get("role") not in ("owner", "admin", "support"):
            h._send(302, b"", "text/html; charset=utf-8",
                    extra={"Location": "/login?err=need_admin"})
            return True
        _serve_html(h, "admin.html")
        return True
    if p == "/auth/google/start":
        r = accounts.google_start(client_ip(h))
        if not r.get("ok"):
            h._send(302, b"", "text/html; charset=utf-8",
                    extra={"Location": "/login?err=" + str(r.get("msg"))[:80]})
        else:
            h._send(302, b"", "text/html; charset=utf-8", extra={"Location": r["url"]})
        return True
    if p == "/auth/google/callback":
        code = (q.get("code") or [""])[0]
        state = (q.get("state") or [""])[0]
        if not code or not state:
            h._send(302, b"", "text/html; charset=utf-8",
                    extra={"Location": "/login?err=google_canceled"})
            return True
        r = accounts.google_callback(code, state, client_ip(h), ua(h))
        if not r.get("ok"):
            msg = str(r.get("msg") or "google_failed").replace(" ", "_")[:80]
            h._send(302, b"", "text/html; charset=utf-8",
                    extra={"Location": "/login?err=" + msg})
            return True
        h._send(302, b"", "text/html; charset=utf-8",
                extra={"Location": "/", "Set-Cookie": set_cookie(h, r["token"])})
        return True
    if p == "/api/me":
        user = getattr(h, "sl_user", None)
        if not user:
            if MODE_SAAS:
                h._json({"ok": False, "error": "请先登录", "code": "login_required"}, 401)
            else:
                st = ent.community_state()
                caps = ent.caps_for_plan(st["plan"])
                # 社区版本机自带全部能力，只受「首数」软锁；caps 用来驱动前端按钮显隐
                caps["features"] = {k: True for k in caps.get("features", {})}
                h._json({"ok": True, "mode": "local", "plan": st["plan"],
                         "community": {k: v for k, v in st.items() if k != "seen"},
                         "caps": caps})
            return True
        h._json({"ok": True, "mode": "saas", **accounts.me(user)})
        return True
    if p == "/api/usage":
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        h._json({"ok": True, "usage": ent.usage_summary(user["id"]),
                 "plan": ent.user_plan(user)})
        return True
    if p == "/api/billing/plans":
        h._json({"ok": True, "plans": [
            {"code": c, "name": s["name"], "price_cents": s["price_cents"],
             "currency": s["currency"], "interval": s["interval"], "limits": s["limits"]}
            for c, s in ent.PLANS.items() if c != "community"]})
        return True
    if p == "/api/jobs":
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        rows = jobs_mod.list_jobs(user["id"], 30)
        h._json({"ok": True, "jobs": rows})
        return True
    if p.startswith("/api/jobs/"):
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        jid = p[len("/api/jobs/"):].strip("/")
        row = jobs_mod.get(jid, user["id"])
        if not row:
            h._err("任务不存在", 404)
        else:
            h._json({"ok": True, "job": row})
        return True
    if p.startswith("/api/admin/"):
        return _admin_get(h, p, q)
    return False


# ---------------------------------------------------------------- 路由：POST
def handle_post(h, p: str, q: dict, payload: dict) -> bool:
    if p == "/auth/email/start":
        r = accounts.email_start(payload.get("email") or "", client_ip(h))
        h._json(r, 200 if r.get("ok") else 429 if "频繁" in str(r.get("msg")) else 400)
        return True
    if p == "/auth/email/verify":
        r = accounts.email_verify(payload.get("email") or "", payload.get("code") or "",
                                  client_ip(h), ua(h))
        if not r.get("ok"):
            h._json(r, 400)
        else:
            import json as _json
            h._send(200, _json.dumps({"ok": True, "role": r["user"]["role"]}).encode(),
                    "application/json; charset=utf-8",
                    extra={"Set-Cookie": set_cookie(h, r["token"])})
        return True
    if p == "/auth/logout":
        accounts.revoke(getattr(h, "sl_token", None) or cookie_token(h))
        h._send(200, b'{"ok": true}', "application/json; charset=utf-8",
                extra={"Set-Cookie": set_cookie(h, None)})
        return True
    if p == "/api/redeem":
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        r = ent.redeem(user["id"], payload.get("code") or "")
        h._json(r, 200 if r.get("ok") else 400)
        return True
    if p == "/api/license":
        r = ent.apply_license(payload.get("code") or "")
        h._json({"ok": r["ok"], "msg": r.get("msg"), "state": ent.community_state()},
                200 if r.get("ok") else 400)
        return True
    if p == "/api/jobs":
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        kind = payload.get("kind") or "separate"
        need = None
        if kind == "separate" and payload.get("engine") == "demucs":
            need = "demucs"
        elif kind == "arrange":
            need = "arrange_full"
        if need:
            if not flag_enabled(need):
                h._json({"ok": False, "error": "这个功能暂时关闭（维护中）",
                         "code": "feature_disabled", "feature": need}, 402)
                return True
            g = ent.gate(user, need)
            if not g.get("ok"):
                h._json({"ok": False, "error": g.get("msg"), **g}, 402)
                return True
        ws = getattr(h, "sl_ws", None)
        r = jobs_mod.submit(user["id"], ws, kind, payload)
        h._json({"ok": True, **r})
        return True
    if p.startswith("/api/jobs/") and p.endswith("/cancel"):
        user = getattr(h, "sl_user", None)
        if not user:
            h._json({"ok": False, "code": "login_required"}, 401)
            return True
        jid = p[len("/api/jobs/"):-len("/cancel")].strip("/")
        ok = jobs_mod.cancel(jid, user["id"])
        h._json({"ok": ok}, 200 if ok else 400)
        return True
    if p.startswith("/api/admin/"):
        return _admin_post(h, p, payload)
    return False


# ---------------------------------------------------------------- 路由：PATCH
def handle_patch(h, p: str, payload: dict) -> bool:
    if p.startswith("/api/admin/"):
        return _admin_post(h, p, payload)
    return False


# ---------------------------------------------------------------- 后台
def _need_admin(h, write: bool = False) -> dict | None:
    user = getattr(h, "sl_user", None)
    if not user:
        h._json({"ok": False, "code": "login_required"}, 401)
        return None
    role = user.get("role")
    if role not in ("owner", "admin", "support"):
        h._json({"ok": False, "error": "需要管理员权限", "code": "forbidden"}, 403)
        return None
    if write and role == "support":
        # 支持角色只能看和加额度，不能改套餐/封禁
        pass
    return user


def _admin_get(h, p: str, q: dict) -> bool:
    user = _need_admin(h)
    if not user:
        return True
    if p == "/api/admin/overview":
        now = time.time()
        total = db.one("SELECT COUNT(*) c FROM users")
        active7 = db.one("SELECT COUNT(*) c FROM users WHERE last_login_at>?", (now - 7 * 86400,))
        paying = db.one("SELECT COUNT(*) c FROM users WHERE plan IN ('pro','studio')")
        jobs_total = db.one("SELECT COUNT(*) c FROM jobs")
        jobs_fail = db.one("SELECT COUNT(*) c FROM jobs WHERE status='failed'")
        gpu = db.one("SELECT COALESCE(SUM(qty),0) s FROM usage_events WHERE kind='demucs_min'")
        mrr = 0
        for r in db.q("SELECT plan, COUNT(*) c FROM users WHERE plan IN ('pro','studio') "
                      "GROUP BY plan"):
            mrr += ent.PLANS.get(r["plan"], {}).get("price_cents", 0) * int(r["c"])
        h._json({"ok": True, "overview": {
            "users": int(total["c"]) if total else 0,
            "active7": int(active7["c"]) if active7 else 0,
            "paying": int(paying["c"]) if paying else 0,
            "mrr_cents": mrr,
            "jobs": int(jobs_total["c"]) if jobs_total else 0,
            "jobs_failed": int(jobs_fail["c"]) if jobs_fail else 0,
            "gpu_minutes": float(gpu["s"]) if gpu else 0}})
        return True
    if p == "/api/admin/users":
        kw = (q.get("q") or [""])[0].strip().lower()
        rows = db.q("SELECT * FROM users ORDER BY created_at DESC LIMIT 200")
        if kw:
            rows = [r for r in rows if kw in (r.get("email") or "").lower()
                    or kw in (r.get("id") or "")]
        for r in rows:
            r["usage"] = ent.usage_summary(r["id"])["items"]
            r["demucs_left"] = ent.remaining(r["id"], ent.user_plan(r), "demucs_min")
        h._json({"ok": True, "users": rows})
        return True
    if p == "/api/admin/orders":
        h._json({"ok": True, "orders": db.q(
            "SELECT * FROM orders ORDER BY created_at DESC LIMIT 200")})
        return True
    if p == "/api/admin/jobs":
        h._json({"ok": True, "jobs": jobs_mod.list_jobs("", 60, all_users=True)})
        return True
    if p == "/api/admin/redeem-codes":
        h._json({"ok": True, "codes": db.q(
            "SELECT * FROM redeem_codes ORDER BY created_at DESC LIMIT 200")})
        return True
    if p == "/api/admin/flags":
        h._json({"ok": True, "flags": db.q("SELECT * FROM feature_flags ORDER BY key")})
        return True
    if p == "/api/admin/audit":
        h._json({"ok": True, "logs": db.q(
            "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT 200")})
        return True
    if p == "/api/admin/plans":
        h._json({"ok": True, "plans": ent.PLANS})
        return True
    return False


def _admin_post(h, p: str, payload: dict) -> bool:
    user = _need_admin(h, write=True)
    if not user:
        return True
    if p == "/api/admin/users" and payload.get("id"):
        return _admin_patch_user(h, payload, user)
    if p.startswith("/api/admin/users/"):
        payload = dict(payload)
        payload["id"] = p[len("/api/admin/users/"):].strip("/")
        return _admin_patch_user(h, payload, user)
    if p == "/api/admin/redeem-codes":
        plan = payload.get("plan") or "pro"
        days = int(payload.get("days") or 30)
        count = max(1, min(200, int(payload.get("count") or 1)))
        max_uses = max(1, int(payload.get("maxUses") or 1))
        expires = int(payload.get("expiresDays") or 0)
        batch = "b_" + time.strftime("%Y%m%d%H%M%S")
        codes = [ent.new_redeem_code(plan, days, max_uses, expires, batch)
                 for _ in range(count)]
        ent.audit(user["id"], "redeem.create", batch, {"count": count, "plan": plan, "days": days})
        h._json({"ok": True, "batch": batch, "codes": codes})
        return True
    if p.startswith("/api/admin/flags/") or p == "/api/admin/flags":
        key = payload.get("key") or p[len("/api/admin/flags/"):].strip("/")
        if not key:
            h._err("缺少 key", 400)
            return True
        enabled = 1 if payload.get("enabled", True) else 0
        db.x("INSERT INTO feature_flags(key,enabled,scope,value) VALUES(?,?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled, scope=excluded.scope,"
             " value=excluded.value",
             (key, enabled, str(payload.get("scope") or "all"), str(payload.get("value") or "")))
        ent.audit(user["id"], "flag.set", key, {"enabled": enabled})
        h._json({"ok": True, "flags": db.q("SELECT * FROM feature_flags ORDER BY key")})
        return True
    if p.startswith("/api/admin/jobs/") and p.endswith("/cancel"):
        jid = p[len("/api/admin/jobs/"):-len("/cancel")].strip("/")
        ok = jobs_mod.cancel(jid, None)
        ent.audit(user["id"], "job.cancel", jid, {})
        h._json({"ok": ok}, 200 if ok else 400)
        return True
    return False


def _admin_patch_user(h, payload: dict, actor: dict) -> bool:
    uid = payload.get("id")
    target = accounts.get_user(uid)
    if not target:
        h._err("用户不存在", 404)
        return True
    plan = payload.get("plan")
    if plan in ("free", "pro", "studio"):
        days = int(payload.get("days") or 30)
        now = time.time()
        if plan == "free":
            db.x("UPDATE subscriptions SET status='canceled' WHERE user_id=? AND status='active'",
                 (uid,))
            db.x("UPDATE users SET plan='free' WHERE id=?", (uid,))
        else:
            db.x("UPDATE subscriptions SET status='superseded' WHERE user_id=? AND status='active'",
                 (uid,))
            db.x("INSERT INTO subscriptions(id,user_id,plan,status,period_start,period_end,"
                 "provider,provider_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 (uuid.uuid4().hex, uid, plan, "active", now, now + days * 86400,
                  "admin", actor["id"], now))
            db.x("UPDATE users SET plan=? WHERE id=?", (plan, uid))
        ent.audit(actor["id"], "user.plan", uid, {"plan": plan, "days": days})
    qa = payload.get("quotaAdd")
    if isinstance(qa, dict) and qa.get("kind"):
        qty = float(qa.get("qty") or 0)
        if qty:
            ent.consume(uid, str(qa["kind"]), -abs(qty), {"by": actor["id"], "grant": True})
            ent.audit(actor["id"], "user.quota", uid, {"kind": qa["kind"], "qty": qty})
    ban = payload.get("ban")
    if isinstance(ban, bool):
        db.x("UPDATE users SET status=? WHERE id=?", ("banned" if ban else "active", uid))
        if ban:
            accounts.revoke_all(uid)
        ent.audit(actor["id"], "user.ban", uid, {"ban": ban})
    if payload.get("resetSessions"):
        accounts.revoke_all(uid)
        ent.audit(actor["id"], "user.sessions", uid, {})
    if payload.get("purge"):
        ws = db.one("SELECT * FROM workspaces WHERE owner_id=?", (uid,))
        if ws and os.path.isdir(ws["root"]):
            shutil.rmtree(ws["root"], ignore_errors=True)
        db.x("UPDATE users SET status='deleted' WHERE id=?", (uid,))
        accounts.revoke_all(uid)
        ent.audit(actor["id"], "user.purge", uid, {})
    h._json({"ok": True, "user": accounts.get_user(uid)})
    return True
