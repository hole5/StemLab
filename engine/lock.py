"""社区版 50 首软锁（公开仓库里只有这一份授权逻辑）。

- 不联网、不上报、不绑设备，只在本机 `data/license.json` 记「解锁过的新歌首数」
- 同一个轨道 / 同一个工程重复操作只算一次
- 额度用完返回 402 license_required，前端弹「输入授权码」
- 授权码是作者用 RSA 私钥签的，这里只有公钥，验得出来但签不出来
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time

from . import project as project_mod

DEFAULT_FREE = 50
COMMUNITY_FEATURES = ("demucs", "score_export", "midi_edit", "export_hq")
LICENSE_PREFIX = "SL2"
# 公钥（可以公开）：私钥只在作者机器上
LICENSE_N = 913764531962831445033346151094919612549133692065885562025903053444034076032847004794550232208866651597020386304208866105620728573127502654800710746015549904771173268585521535134725398305294678398627831742055945332270198355853669906659477202431872040162865773186890120211677723307294230263074549359284177965034935738409745919591563774818903320273817618337864249947783490789066795675755280388667770358219987095578510304429634719768884223345388512469369361934635129
LICENSE_E = 65537

_lock = threading.Lock()


def free_limit() -> int:
    try:
        return max(1, int(os.environ.get("STEMLAB_FREE_SONGS") or DEFAULT_FREE))
    except ValueError:
        return DEFAULT_FREE


def _path() -> str:
    return os.path.join(project_mod.data_dir(), "license.json")


def _read() -> dict:
    p = _path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write(d: dict) -> None:
    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def state() -> dict:
    with _lock:
        d = _read()
    limit = free_limit()
    used = int(d.get("count") or 0)
    licensed = d.get("plan") in ("pro", "studio") and float(d.get("exp") or 0) > time.time()
    return {"plan": "pro" if licensed else "community", "licensed": licensed,
            "used": used, "limit": limit, "left": max(0, limit - used),
            "exp": d.get("exp") or 0}


def gate(feature: str, key: str | None = None) -> dict:
    if feature not in COMMUNITY_FEATURES:
        return {"ok": True}
    st = state()
    if st["licensed"]:
        return {"ok": True, "plan": st["plan"], "licensed": True}
    key = (key or "").strip()[:64]
    with _lock:
        d = _read()
        seen = list(d.get("seen") or [])
    if key and key in seen:
        return {"ok": True, "plan": "community", "used": st["used"], "limit": st["limit"]}
    if st["used"] >= st["limit"]:
        return {"ok": False, "code": "license_required", "feature": feature,
                "used": st["used"], "limit": st["limit"],
                "msg": "社区版免费额度已用完（%d 首）：输入授权码解锁，或向作者索取授权码。"
                       "已完成的工程仍可打开和导出。" % st["limit"]}
    return {"ok": True, "plan": "community", "used": st["used"], "limit": st["limit"]}


def consume(feature: str, key: str | None = None) -> dict:
    if feature not in COMMUNITY_FEATURES:
        return state()
    key = (key or "project").strip()[:64] or "project"
    with _lock:
        d = _read()
        seen = list(d.get("seen") or [])
        if key not in seen:
            seen.append(key)
            d["seen"] = seen[-500:]
            d["count"] = int(d.get("count") or 0) + 1
            _write(d)
    return state()


def apply_license(code: str) -> dict:
    code = (code or "").strip()
    parts = code.split(".")
    if len(parts) != 3 or parts[0] != LICENSE_PREFIX:
        return {"ok": False, "msg": "授权码格式不对（应形如 SL2.xxxx.yyyy）"}
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        payload = json.loads(raw.decode())
        sig = int(parts[2], 16)
    except Exception:
        return {"ok": False, "msg": "授权码解析失败"}
    digest = int.from_bytes(hashlib.sha256(raw).digest(), "big")
    if pow(sig, LICENSE_E, LICENSE_N) != digest:
        return {"ok": False, "msg": "授权码无效（签名不匹配）"}
    if payload.get("plan") not in ("pro", "studio"):
        return {"ok": False, "msg": "授权码无效"}
    if float(payload.get("exp") or 0) < time.time():
        return {"ok": False, "msg": "授权码已过期"}
    with _lock:
        d = _read()
        d["plan"] = payload["plan"]
        d["exp"] = payload["exp"]
        _write(d)
    return {"ok": True, "plan": payload["plan"], "exp": payload["exp"],
            "msg": "已解锁，有效期至 %s" % time.strftime("%Y-%m-%d",
                                                    time.localtime(payload["exp"]))}
