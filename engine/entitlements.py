"""套餐、配额、功能门禁；以及社区版（公开仓库）的 50 首软锁。

两种模式共用同一套「能力判断」接口：
  local  -> 社区版软锁（数据目录里的 license.json 计数，不联网、不绑设备）
  saas   -> 读数据库里的 plan / subscription / quota_counters

软锁只锁「导出/保存类」动作，不删除、不损坏任何文件；到额度后功能按钮变成
「输入授权码」，工程仍能打开和导出。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid

from . import db
from . import project as project_mod

MODE = (os.environ.get("STEMLAB_MODE") or "local").strip().lower()
IS_SAAS = MODE == "saas"

# ---------------------------------------------------------------- 套餐定义
PLANS: dict[str, dict] = {
    "free": {
        "name": "Free", "price_cents": 0, "currency": "CNY", "interval": "month",
        "limits": {"projects": 3, "storage_mb": 500, "demucs_min": 0, "export_hq": 0,
                   "score_export": 0, "midi_edit": 0, "mix_auto": 0, "arrange_full": 0,
                   "ace": 0, "batch": 0, "priority": 0, "max_minutes": 3},
    },
    "pro": {
        "name": "Pro", "price_cents": 3900, "currency": "CNY", "interval": "month",
        "limits": {"projects": 30, "storage_mb": 10240, "demucs_min": 60, "export_hq": 1,
                   "score_export": 1, "midi_edit": 1, "mix_auto": 1, "arrange_full": 1,
                   "ace": 1, "batch": 0, "priority": 1, "max_minutes": 15},
    },
    "studio": {
        "name": "Studio", "price_cents": 9900, "currency": "CNY", "interval": "month",
        "limits": {"projects": 0, "storage_mb": 51200, "demucs_min": 300, "export_hq": 1,
                   "score_export": 1, "midi_edit": 1, "mix_auto": 1, "arrange_full": 1,
                   "ace": 1, "batch": 1, "priority": 2, "max_minutes": 15},
    },
    "community": {
        "name": "Community", "price_cents": 0, "currency": "CNY", "interval": "none",
        "limits": {"projects": 0, "storage_mb": 0, "demucs_min": 0, "export_hq": 1,
                   "score_export": 1, "midi_edit": 1, "mix_auto": 1, "arrange_full": 1,
                   "ace": 1, "batch": 1, "priority": 0, "max_minutes": 0},
    },
}

# 需要付费能力的功能 → 最低套餐
FEATURE_PLAN = {
    "demucs": "pro", "score_export": "pro", "midi_edit": "pro", "export_hq": "pro",
    "mix_auto": "pro", "arrange_full": "pro", "ace": "pro", "batch": "studio",
}

# 社区版软锁管的功能 + 免费额度（首）
COMMUNITY_FEATURES = ("demucs", "score_export", "midi_edit", "export_hq")


def free_limit() -> int:
    try:
        return int(os.environ.get("STEMLAB_FREE_SONGS") or 50)
    except ValueError:
        return 50


# ---------------------------------------------------------------- 套餐/能力
def plan_limits(plan: str) -> dict:
    p = PLANS.get(plan or "free") or PLANS["free"]
    return dict(p["limits"])


def caps_for_plan(plan: str) -> dict:
    lim = plan_limits(plan)
    feats = {}
    for f, need in FEATURE_PLAN.items():
        feats[f] = bool(lim.get(f))
    return {"plan": plan, "features": feats, "limits": lim}


def user_plan(user: dict) -> str:
    """订阅过期自动降级（不改库，读时判定；到期由 refresh_subscriptions 落库）。"""
    plan = (user or {}).get("plan") or "free"
    sub = db.one("SELECT * FROM subscriptions WHERE user_id=? AND status='active' "
                 "ORDER BY period_end DESC LIMIT 1", (user["id"],))
    if sub and sub.get("period_end") and sub["period_end"] < time.time():
        plan = "free"
    return plan if plan in PLANS else "free"


def has_feature(plan: str, feature: str) -> bool:
    need = FEATURE_PLAN.get(feature)
    if not need:
        return True
    order = {"free": 0, "pro": 1, "studio": 2}
    return order.get(plan, 0) >= order.get(need, 0)


# ---------------------------------------------------------------- 配额
def period_bounds(user_id: str) -> tuple[float, float]:
    sub = db.one("SELECT * FROM subscriptions WHERE user_id=? AND status='active' "
                 "ORDER BY period_end DESC LIMIT 1", (user_id,))
    if sub and sub.get("period_end"):
        return float(sub.get("period_start") or 0), float(sub["period_end"])
    now = time.time()
    lt = time.localtime(now)
    start = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    nxt = time.mktime((lt.tm_year + (1 if lt.tm_mon == 12 else 0),
                       1 if lt.tm_mon == 12 else lt.tm_mon + 1, 1, 0, 0, 0, 0, 0, -1))
    return start, nxt


def used(user_id: str, kind: str) -> float:
    start, _ = period_bounds(user_id)
    row = db.one("SELECT used FROM quota_counters WHERE user_id=? AND kind=? AND period_start=?",
                 (user_id, kind, start))
    return float(row["used"]) if row else 0.0


def remaining(user_id: str, plan: str, kind: str) -> float:
    lim = plan_limits(plan).get(kind, 0)
    if not lim:
        return 0.0
    return max(0.0, float(lim) - used(user_id, kind))


def consume(user_id: str, kind: str, qty: float, meta: dict | None = None) -> None:
    """qty>0 记为消耗；qty<0 记为管理员加额度（会抵减用量）。"""
    if qty == 0:
        return
    start, end = period_bounds(user_id)
    db.x("INSERT INTO usage_events(id,user_id,kind,qty,meta,created_at) VALUES(?,?,?,?,?,?)",
         (uuid.uuid4().hex, user_id, kind, qty, db.jdump(meta or {}), time.time()))
    db.x("INSERT INTO quota_counters(user_id,kind,period_start,period_end,used) "
         "VALUES(?,?,?,?,?) ON CONFLICT(user_id,kind,period_start) "
         "DO UPDATE SET used=used+excluded.used",
         (user_id, kind, start, end, qty))


def usage_summary(user_id: str) -> dict:
    start, end = period_bounds(user_id)
    rows = db.q("SELECT kind, SUM(qty) q FROM usage_events WHERE user_id=? AND created_at>=? "
                "GROUP BY kind", (user_id, start))
    return {"period_start": start, "period_end": end,
            "items": {r["kind"]: float(r["q"] or 0) for r in rows}}


# ---------------------------------------------------------------- 门禁判定
def gate(user: dict | None, feature: str) -> dict:
    """返回 {ok, code, need, msg, remaining}；ok=False 时调用方回 402。"""
    if not feature:
        return {"ok": True}
    if not IS_SAAS:
        return community_gate(feature)
    if not user:
        return {"ok": False, "code": "login_required", "msg": "请先登录"}
    plan = user_plan(user)
    if has_feature(plan, feature):
        if feature in ("demucs",):
            left = remaining(user["id"], plan, "demucs_min")
            if left <= 0:
                return {"ok": False, "code": "quota_exceeded", "feature": feature,
                        "need": "pack", "remaining": 0,
                        "msg": "本周期 GPU 额度已用完：¥19 加 30 分钟，或升级 Studio"}
        return {"ok": True, "plan": plan}
    need = FEATURE_PLAN.get(feature, "pro")
    return {"ok": False, "code": "upgrade_required", "feature": feature, "need": need,
            "msg": "「%s」需要 %s 套餐" % (feature_zh(feature), PLANS[need]["name"])}


def feature_zh(feature: str) -> str:
    return {"demucs": "高质量分轨（Demucs）", "score_export": "乐谱导出",
            "midi_edit": "音符编辑保存", "export_hq": "高规格导出",
            "mix_auto": "智能混音写回", "arrange_full": "全声部编曲",
            "ace": "AI 生成 loop", "batch": "批量处理"}.get(feature, feature)


# ---------------------------------------------------------------- 社区版软锁
_lic_lock = threading.Lock()
# 授权码用 RSA 签名：仓库里只有公钥，私钥只在作者机器上（%USERPROFILE%\.stemlab\license_key.json）
LICENSE_N = 913764531962831445033346151094919612549133692065885562025903053444034076032847004794550232208866651597020386304208866105620728573127502654800710746015549904771173268585521535134725398305294678398627831742055945332270198355853669906659477202431872040162865773186890120211677723307294230263074549359284177965034935738409745919591563774818903320273817618337864249947783490789066795675755280388667770358219987095578510304429634719768884223345388512469369361934635129
LICENSE_E = 65537
LICENSE_PREFIX = "SL2"
LICENSE_KEY_PATH = os.environ.get("STEMLAB_LICENSE_KEY") or os.path.join(
    os.path.expanduser("~"), ".stemlab", "license_key.json")


def _lic_path() -> str:
    return os.path.join(project_mod.current_root(), "license.json")


def _lic_read() -> dict:
    p = _lic_path()
    if not os.path.isfile(p):
        return {"count": 0, "seen": [], "plan": "community", "exp": 0}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError
        d.setdefault("count", 0)
        d.setdefault("seen", [])
        d.setdefault("plan", "community")
        d.setdefault("exp", 0)
        return d
    except Exception:
        return {"count": 0, "seen": [], "plan": "community", "exp": 0}


def _lic_write(d: dict) -> None:
    p = _lic_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def community_state() -> dict:
    with _lic_lock:
        d = _lic_read()
    limit = free_limit()
    licensed = d.get("plan") in ("pro", "studio") and float(d.get("exp") or 0) > time.time()
    return {"plan": "pro" if licensed else "community",
            "licensed": licensed, "used": int(d.get("count") or 0),
            "limit": limit, "left": max(0, limit - int(d.get("count") or 0)),
            "seen": list(d.get("seen") or []),
            "exp": d.get("exp") or 0}


def community_gate(feature: str, key: str | None = None) -> dict:
    if feature not in COMMUNITY_FEATURES:
        return {"ok": True}
    st = community_state()
    if st["licensed"]:
        return {"ok": True, "plan": st["plan"], "licensed": True}
    key = (key or "").strip()[:64]
    if key and key in (st.get("seen") or []):
        return {"ok": True, "plan": "community", "used": st["used"], "limit": st["limit"]}
    if st["used"] >= st["limit"]:
        return {"ok": False, "code": "license_required", "feature": feature,
                "used": st["used"], "limit": st["limit"],
                "msg": "社区版免费额度已用完（%d 首）：输入授权码解锁，或使用官方托管版。"
                       "已完成的工程仍可打开和导出。" % st["limit"]}
    return {"ok": True, "plan": "community", "used": st["used"], "limit": st["limit"]}


def community_consume(feature: str, key: str | None = None) -> dict:
    """记一次「一首歌」——同一个 key（轨道 id / 工程）只算一次。"""
    if feature not in COMMUNITY_FEATURES:
        return community_state()
    key = (key or "project").strip()[:64] or "project"
    with _lic_lock:
        d = _lic_read()
        seen = list(d.get("seen") or [])
        if key not in seen:
            seen.append(key)
            d["seen"] = seen[-500:]
            d["count"] = int(d.get("count") or 0) + 1
            _lic_write(d)
    return community_state()


def _license_payload(plan: str, days: int) -> dict:
    return {"plan": plan, "exp": int(time.time() + days * 86400), "n": uuid.uuid4().hex[:8]}


def _digest(raw: bytes) -> int:
    return int.from_bytes(hashlib.sha256(raw).digest(), "big")


def sign_license(plan: str, days: int) -> str:
    """签发授权码。需要本机私钥（作者专用），仓库里的代码只有公钥、签不出来。"""
    if not os.path.isfile(LICENSE_KEY_PATH):
        raise RuntimeError("找不到签名私钥 %s；先用 tools/license_keygen.py 生成（不要提交到仓库）"
                           % LICENSE_KEY_PATH)
    with open(LICENSE_KEY_PATH, "r", encoding="utf-8") as f:
        key = json.load(f)
    n, d = int(key["n"]), int(key["d"])
    payload = _license_payload(plan, days)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    sig = pow(_digest(raw), d, n)
    return "%s.%s.%x" % (LICENSE_PREFIX,
                         base64.urlsafe_b64encode(raw).decode().rstrip("="), sig)


def apply_license(code: str) -> dict:
    code = (code or "").strip()
    parts = code.split(".")
    if len(parts) != 3 or parts[0] != LICENSE_PREFIX:
        return {"ok": False, "msg": "授权码格式不对（应形如 SL2.xxxx.yyyy，注意别用旧版 SL1 码）"}
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        payload = json.loads(raw.decode())
        sig = int(parts[2], 16)
    except Exception:
        return {"ok": False, "msg": "授权码解析失败"}
    if pow(sig, LICENSE_E, LICENSE_N) != _digest(raw):
        return {"ok": False, "msg": "授权码无效（签名不匹配）"}
    if payload.get("plan") not in ("pro", "studio"):
        return {"ok": False, "msg": "授权码套餐无效"}
    if float(payload.get("exp") or 0) < time.time():
        return {"ok": False, "msg": "授权码已过期"}
    with _lic_lock:
        d = _lic_read()
        d["plan"] = payload["plan"]
        d["exp"] = payload["exp"]
        _lic_write(d)
    return {"ok": True, "plan": payload["plan"], "exp": payload["exp"],
            "msg": "已解锁 %s，有效期至 %s" % (
                PLANS[payload["plan"]]["name"],
                time.strftime("%Y-%m-%d", time.localtime(payload["exp"])))}


# ---------------------------------------------------------------- 兑换码
def new_redeem_code(plan: str, days: int, max_uses: int = 1, expires_days: int = 0,
                    batch: str = "") -> dict:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(alphabet[uuid.uuid4().int % 32 % len(alphabet)] for _ in range(12))
    code = "SL-" + "-".join(raw[i:i + 4] for i in range(0, 12, 4))
    exp = time.time() + expires_days * 86400 if expires_days else 0
    db.x("INSERT INTO redeem_codes(code,plan,days,max_uses,used,expires_at,batch,created_at) "
         "VALUES(?,?,?,?,0,?,?,?)", (code, plan, days, max_uses, exp, batch, time.time()))
    return {"code": code, "plan": plan, "days": days, "max_uses": max_uses,
            "expires_at": exp}


def redeem(user_id: str, code: str) -> dict:
    code = (code or "").strip().upper()
    row = db.one("SELECT * FROM redeem_codes WHERE code=?", (code,))
    if not row:
        return {"ok": False, "msg": "兑换码不存在"}
    if row["used"] >= row["max_uses"]:
        return {"ok": False, "msg": "兑换码已用完"}
    if row["expires_at"] and row["expires_at"] < time.time():
        return {"ok": False, "msg": "兑换码已过期"}
    now = time.time()
    cur = db.one("SELECT * FROM subscriptions WHERE user_id=? AND status='active' "
                 "ORDER BY period_end DESC LIMIT 1", (user_id,))
    start = max(now, float(cur["period_end"])) if cur and cur.get("period_end") else now
    end = start + int(row["days"]) * 86400
    db.x("UPDATE redeem_codes SET used=used+1 WHERE code=?", (code,))
    db.x("UPDATE subscriptions SET status='superseded' WHERE user_id=? AND status='active'",
         (user_id,))
    db.x("INSERT INTO subscriptions(id,user_id,plan,status,period_start,period_end,"
         "provider,provider_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (uuid.uuid4().hex, user_id, row["plan"], "active", start, end,
          "redeem", code, now))
    db.x("UPDATE users SET plan=? WHERE id=?", (row["plan"], user_id))
    db.x("INSERT INTO orders(id,user_id,amount_cents,currency,provider,provider_ref,plan,"
         "status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (uuid.uuid4().hex, user_id, 0, "CNY", "redeem", code, row["plan"], "paid", now))
    audit(None, "redeem.use", user_id, {"code": code, "plan": row["plan"]})
    return {"ok": True, "plan": row["plan"], "period_end": end,
            "msg": "已开通 %s，有效期至 %s" % (PLANS[row["plan"]]["name"],
                                            time.strftime("%Y-%m-%d", time.localtime(end)))}


def refresh_subscriptions() -> int:
    """过期订阅落库降级（后台定时/请求时都可调）。"""
    now = time.time()
    rows = db.q("SELECT * FROM subscriptions WHERE status='active' AND period_end<?", (now,))
    for r in rows:
        db.x("UPDATE subscriptions SET status='expired' WHERE id=?", (r["id"],))
        db.x("UPDATE users SET plan='free' WHERE id=?", (r["user_id"],))
    return len(rows)


# ---------------------------------------------------------------- 审计
def audit(actor_id: str | None, action: str, target: str = "", meta: dict | None = None,
          ip: str = "", ua: str = "") -> None:
    if not IS_SAAS:
        return
    db.x("INSERT INTO audit_logs(id,actor_id,action,target,meta,ip,ua,created_at) "
         "VALUES(?,?,?,?,?,?,?,?)",
         (uuid.uuid4().hex, actor_id, action, target, db.jdump(meta or {}), ip, ua, time.time()))
