"""请求钩子（社区版）：没有账号、没有计费、没有后台，只有 50 首软锁。

server.py 与商业版共用，靠替换这个文件切成社区版。
"""
from __future__ import annotations

from . import lock

MODE = "local"

AUTO_OPEN = True
STOP_HINT = "关闭本窗口即停止服务"


def default_host() -> str:
    return "127.0.0.1"


def wants_post(p: str) -> bool:
    return p == "/api/license"


def export_provenance(h, res: dict, payload: dict) -> None:
    """社区版没有云端的签名与导出台账（那是商业能力），导出只写简单来源标签。"""
    return None


def open_block_msg(p: str) -> str:
    return ""


def extra_banner() -> list[str]:
    return []

# 需要记「一首歌」的写接口（与商业版同一个集合）
GATED_PATHS = {"/api/separate", "/api/midi/edit", "/api/midi/ops", "/api/midi/rebuild",
               "/api/mix/auto", "/api/export", "/api/export_stems", "/api/fade_folder",
               "/api/ace/generate", "/api/arrange", "/api/melody", "/api/autoscore"}

_FEATURE = {
    "/api/separate": "demucs",
    "/api/midi/edit": "midi_edit", "/api/midi/ops": "midi_edit", "/api/midi/rebuild": "midi_edit",
    "/api/mix/auto": "mix_auto",
    "/api/export": "export_hq", "/api/export_stems": "export_hq", "/api/fade_folder": "export_hq",
    "/api/ace/generate": "ace", "/api/arrange": "arrange_full",
    "/api/melody": "melody", "/api/autoscore": "autoscore",
}


def public_host_ok(host: str) -> bool:
    return True


def enter(h, p: str, method: str = "GET") -> bool:
    h.sl_user = None
    h.sl_ws = None
    return True


def leave() -> None:
    return None


def bootstrap() -> None:
    return None


def cookie_token(h) -> str | None:
    return None


def set_cookie(h, token: str) -> str:
    return ""


def is_public(p: str) -> bool:
    return True


def _song_key(payload: dict | None, q: dict | None) -> str:
    payload = payload or {}
    q = q or {}
    tid = payload.get("trackId") or (q.get("trackId") or [""])[0]
    if tid:
        return "t:" + str(tid)[:48]
    st = lock.project_mod.load()
    return "p:%s:%d:%s" % (st.get("name") or "", len(st.get("tracks") or []),
                           int((st.get("bpm") or 0) * 10))


def guard(h, p: str, payload: dict | None = None, q: dict | None = None) -> bool:
    feature = _FEATURE.get(p)
    if not feature:
        return True
    key = _song_key(payload, q)
    res = lock.gate(feature, key)
    if not res.get("ok"):
        h._json({"ok": False, "error": res.get("msg"), **res}, 402)
        return False
    lock.consume(feature, key)
    return True


def handle_get(h, p: str, q: dict) -> bool:
    if p == "/api/me":
        h._json({"ok": True, "mode": "local", "community": lock.state()})
        return True
    return False


def handle_post(h, p: str, q: dict, payload: dict) -> bool:
    if p == "/api/license":
        r = lock.apply_license((payload or {}).get("code") or "")
        h._json(r, 200 if r.get("ok") else 400)
        return True
    return False


def handle_patch(h, p: str, payload: dict) -> bool:
    return False
