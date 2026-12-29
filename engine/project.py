"""工程状态管理：轨道清单、颜色分配、落盘到 data/project.json。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import uuid

from . import fx as fxmod

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# STEMLAB_DATA 可以把整套工程数据指到别的目录（测试、多工程隔离都用它）
DATA = os.environ.get("STEMLAB_DATA") or os.path.join(BASE, "data")
TRACK_DIR = os.path.join(DATA, "tracks")
EXPORT_DIR = os.path.join(DATA, "exports")
PREVIEW_DIR = os.path.join(DATA, "_preview")
BACKUP_DIR = os.path.join(DATA, "backups")
STATE_PATH = os.path.join(DATA, "project.json")

# ---------------------------------------------------------------- 多租户
# SaaS 模式下每个用户/工作区有自己的数据根目录。ThreadingHTTPServer 每个请求
# 独占一个线程，所以用 threading.local 保存「当前请求的数据根」即可；
# 后台任务线程自己 set 一次。未设置时回落到上面的单机常量（local 模式行为不变）。
_ctx = threading.local()


def current_root() -> str:
    return getattr(_ctx, "root", None) or DATA


def set_root(root: str | None) -> None:
    if root:
        _ctx.root = os.path.abspath(root)
    else:
        _ctx.root = None


def clear_root() -> None:
    _ctx.root = None


def data_dir() -> str:
    r = current_root()
    return r if r == DATA else r


def tracks_dir() -> str:
    return os.path.join(current_root(), "tracks")


def exports_dir() -> str:
    return os.path.join(current_root(), "exports")


def previews_dir() -> str:
    return os.path.join(current_root(), "_preview")


def backups_dir() -> str:
    return os.path.join(current_root(), "backups")


def state_path() -> str:
    return os.path.join(current_root(), "project.json")

PALETTE = ["#7C5CFF", "#22D3EE", "#F472B6", "#34D399", "#FBBF24",
           "#60A5FA", "#A78BFA", "#FB7185", "#2DD4BF", "#F59E0B"]

_lock = threading.Lock()


def _empty() -> dict:
    return {"name": "未命名工程", "bpm": 96, "sample_rate": 48000, "tracks": [],
            "master_fx": fxmod.default_master_fx()}


def ensure_dirs() -> None:
    for d in (data_dir(), tracks_dir(), exports_dir(), previews_dir(), backups_dir()):
        os.makedirs(d, exist_ok=True)


def snapshot(reason: str = "auto", keep: int = 12) -> str:
    """把当前 project.json 存档一份到 data\\backups，删除/重置前调用，最多留 keep 份。"""
    ensure_dirs()
    if not os.path.isfile(state_path()):
        return ""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{reason}.json"
    dst = os.path.join(backups_dir(), name)
    try:
        shutil.copy2(state_path(), dst)
    except OSError:
        return ""
    try:
        olds = sorted(f for f in os.listdir(backups_dir()) if f.endswith(".json"))
        for f in olds[:-keep] if len(olds) > keep else []:
            try:
                os.remove(os.path.join(backups_dir(), f))
            except OSError:
                pass
    except OSError:
        pass
    return dst


def load() -> dict:
    ensure_dirs()
    if not os.path.isfile(state_path()):
        return _empty()
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception as e:
        # 工程文件坏了别静默清零：先另存一份坏档，方便事后捞轨道，再起个空工程
        try:
            bad = state_path() + ".bad-" + time.strftime("%Y%m%d_%H%M%S")
            shutil.copy2(state_path(), bad)
            sys.stderr.write(f"[project] 工程文件读取失败（{e}），已备份到 {bad}\n")
        except Exception:
            pass
        return _empty()
    if not isinstance(st, dict):
        return _empty()
    st.setdefault("tracks", [])
    st.setdefault("bpm", 96)
    st.setdefault("name", "未命名工程")
    bpm = _num(st.get("bpm"), 96.0, 40.0, 220.0)
    st["bpm"] = bpm
    # 老工程没有 fx 字段：补默认值，保证前后端结构一致
    st["master_fx"] = fxmod.sanitize_master_fx(st.get("master_fx"))
    for tr in st["tracks"]:
        if not isinstance(tr, dict):
            continue
        tr["fx"] = fxmod.sanitize_track_fx(tr.get("fx"))
    return st


def save(state: dict) -> None:
    ensure_dirs()
    tmp = state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, state_path())


def new_id(prefix: str = "tr") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def next_color(state: dict) -> str:
    return PALETTE[len(state.get("tracks", [])) % len(PALETTE)]


def add_track(state: dict, *, name: str, file: str, duration: float, kind: str = "audio",
              color: str | None = None, start: float = 0.0, gain: float = 1.0) -> dict:
    tr = {
        "id": new_id(),
        "name": name,
        "file": file,
        "kind": kind,
        "color": color or next_color(state),
        "duration": round(float(duration), 4),
        "start": round(float(start), 4),
        "gain": float(gain),
        "pan": 0.0,
        "mute": False,
        "solo": False,
        "fx": fxmod.default_track_fx(),
    }
    with _lock:
        state["tracks"].append(tr)
        save(state)
    return tr


def _num(v, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
        return default
    if lo is not None:
        f = max(lo, f)
    if hi is not None:
        f = min(hi, f)
    return f


def update_track(state: dict, track_id: str, patch: dict) -> dict | None:
    allowed = {"name", "gain", "pan", "mute", "solo", "start", "color", "fx"}
    with _lock:
        for tr in state["tracks"]:
            if tr["id"] == track_id:
                for k, v in patch.items():
                    if k not in allowed:
                        continue
                    if k == "fx":
                        # 深合并：只传一个效果器也能改，其余保留
                        cur = fxmod.sanitize_track_fx(tr.get("fx"))
                        if isinstance(v, dict):
                            for grp, sub in v.items():
                                if grp in cur and isinstance(sub, dict):
                                    cur[grp].update(sub)
                        tr["fx"] = fxmod.sanitize_track_fx(cur)
                    elif k == "gain":
                        tr[k] = _num(v, 1.0, 0.0, 2.0)
                    elif k == "pan":
                        tr[k] = _num(v, 0.0, -1.0, 1.0)
                    elif k == "start":
                        tr[k] = _num(v, 0.0, 0.0, 36000.0)
                    elif k in ("mute", "solo"):
                        tr[k] = bool(v)
                    elif k == "name":
                        nm = str(v).strip()[:40]
                        if nm:
                            tr[k] = nm
                    elif k == "color":
                        cv = str(v).strip()
                        if cv.startswith("#") and len(cv) in (4, 7):
                            tr[k] = cv
                save(state)
                return tr
    return None


def update_master_fx(state: dict, patch: dict) -> dict:
    """母带/总线效果器（限幅 + 混响总线）的深合并更新。"""
    with _lock:
        cur = fxmod.sanitize_master_fx(state.get("master_fx"))
        if isinstance(patch, dict):
            for grp, sub in patch.items():
                if grp in cur and isinstance(sub, dict):
                    cur[grp].update(sub)
        state["master_fx"] = fxmod.sanitize_master_fx(cur)
        save(state)
        return state["master_fx"]


def delete_track(state: dict, track_id: str, delete_file: bool = True) -> bool:
    with _lock:
        keep, drop = [], None
        for tr in state["tracks"]:
            (drop := tr) if tr["id"] == track_id else keep.append(tr)
        if drop is None:
            return False
        snapshot("before-delete")
        state["tracks"] = keep
        save(state)
    if delete_file:
        p = os.path.join(tracks_dir(), drop["file"])
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    return True


def find(state: dict, track_id: str) -> dict | None:
    return next((t for t in state["tracks"] if t["id"] == track_id), None)


def reset(state: dict) -> dict:
    """清空工程：连 data\\tracks 里的孤儿音频一起删掉，回到干净状态。删前先存档。"""
    with _lock:
        if state.get("tracks"):
            snapshot("before-reset")
        for tr in state.get("tracks", []):
            p = os.path.join(tracks_dir(), tr["file"])
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        # 工程里已无引用的残留文件（中断的导出/旧测试留下的）也一并清掉
        try:
            for f in os.listdir(tracks_dir()):
                if f.lower().endswith((".wav", ".mp3", ".flac")):
                    try:
                        os.remove(os.path.join(tracks_dir(), f))
                    except OSError:
                        pass
        except OSError:
            pass
        fresh = _empty()
        save(fresh)
        return fresh
