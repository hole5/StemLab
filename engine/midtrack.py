"""MIDI 级编辑：把每条器乐轨的音符当"源码"存下来，改音符再局部重渲染回 WAV。

- data/midi/<trackId>.json 存音符 + 渲染配方（乐器、八度位移、电平、声像、段落包络）
- 渲染按小节分块：改一两个音只重渲染 1~2 块，整轨合成 5 ms 级别
- 分块结果缓存在内存（同一轨第二次编辑不用重算所有块）
- 提供标准 SMF 导出

时间轴约定：rec 里全部是绝对秒，和 engine/melody.render 一致。
"""
from __future__ import annotations

import json
import math
import os
import struct
import threading

import numpy as np

from . import audio_io, instruments, project

SR = audio_io.PROJECT_SR
TAIL = 1.4                     # 块尾多渲染一段，接住长音/混响尾巴
MAX_NOTES = 40000

_lock = threading.Lock()
_CACHE: dict[str, dict] = {}
_CACHE_KEEP = 2

# 分块缓存也落盘：进程重启后不用把整轨再算一遍（这是"第一次拖动要等 8 s"的根因）。
# 存 float16（-96 dBFS 量化噪声，听不出来），一条 250 s 的轨约 90 MB；只留最近 3 条轨。
def cache_dir() -> str:
    return os.path.join(project.data_dir(), "midi", "cache")
CACHE_TRACKS = 3
CACHE_TAG = "f16v1"


def dir_path() -> str:
    d = os.path.join(project.data_dir(), "midi")
    os.makedirs(d, exist_ok=True)
    return d


def path_of(track_id: str) -> str:
    tid = "".join(c for c in str(track_id or "") if c.isalnum() or c in "_-")
    return os.path.join(dir_path(), f"{tid}.json")


def load(track_id: str) -> dict | None:
    p = path_of(track_id)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            rec = json.load(f)
    except Exception:
        return None
    if not isinstance(rec, dict) or not isinstance(rec.get("notes"), list):
        return None
    return rec


def save(rec: dict) -> None:
    p = path_of(rec["trackId"])
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, p)


def remove(track_id: str) -> None:
    _CACHE.pop(track_id, None)
    p = path_of(track_id)
    if os.path.isfile(p):
        try:
            os.remove(p)
        except OSError:
            pass
    _CACHE.pop(str(track_id or ""), None)
    drop_disk(track_id)


# ------------------------------------------------------------------ 撤销/重做
_UNDO: dict[str, list] = {}
_REDO: dict[str, list] = {}
_UNDO_KEEP = 20


def _clone(notes: list[dict]) -> list[dict]:
    return [dict(n) for n in notes]


def push_undo(rec: dict) -> None:
    """任何会改音符的动作（拖动、算子、解析）在改之前先记一份快照。"""
    tid = rec.get("trackId") or ""
    st = _UNDO.setdefault(tid, [])
    st.append(_clone(rec.get("notes") or []))
    if len(st) > _UNDO_KEEP:
        del st[0:len(st) - _UNDO_KEEP]
    _REDO[tid] = []


def can_undo(tid: str) -> bool:
    return bool(_UNDO.get(str(tid or "")))


def can_redo(tid: str) -> bool:
    return bool(_REDO.get(str(tid or "")))


def _diff_times(a: list[dict], b: list[dict]) -> list[float]:
    """比较两份音符表，返回"有差异的音所在的时间点"给 render 做局部重渲染。"""
    ma = {n.get("id"): n for n in a}
    mb = {n.get("id"): n for n in b}
    out = []
    for k, n in mb.items():
        o = ma.get(k)
        if o is None or (abs(float(o.get("t0", 0)) - float(n.get("t0", 0))) > 1e-6
                         or abs(float(o.get("t1", 0)) - float(n.get("t1", 0))) > 1e-6
                         or abs(float(o.get("midi", 0)) - float(n.get("midi", 0))) > 1e-6
                         or int(o.get("vel") or 0) != int(n.get("vel") or 0)
                         or (o.get("art") or "") != (n.get("art") or "")):
            out.append(float(n.get("t0") or 0.0))
            out.append(float(n.get("t1") or 0.0))
    for k, n in ma.items():
        if k not in mb:
            out.append(float(n.get("t0") or 0.0))
            out.append(float(n.get("t1") or 0.0))
    return out


def undo(rec: dict) -> tuple[dict, list[float], str]:
    tid = rec.get("trackId") or ""
    st = _UNDO.get(tid) or []
    if not st:
        raise ValueError("没有可撤销的操作了")
    prev = st.pop()
    _REDO.setdefault(tid, []).append(_clone(rec.get("notes") or []))
    dirty = _diff_times(rec.get("notes") or [], prev)
    rec["notes"] = normalize_notes(prev)
    _id_seen(rec["notes"])
    save(rec)
    return rec, dirty, f"撤销（剩 {len(st)} 步可退）"


def redo(rec: dict) -> tuple[dict, list[float], str]:
    tid = rec.get("trackId") or ""
    st = _REDO.get(tid) or []
    if not st:
        raise ValueError("没有可重做的操作了")
    nxt = st.pop()
    _UNDO.setdefault(tid, []).append(_clone(rec.get("notes") or []))
    dirty = _diff_times(rec.get("notes") or [], nxt)
    rec["notes"] = normalize_notes(nxt)
    _id_seen(rec["notes"])
    save(rec)
    return rec, dirty, f"重做（剩 {len(st)} 步可重做）"


# ------------------------------------------------------------------ 音符工具
def _num(v, default, lo=None, hi=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:
        return default
    if lo is not None:
        f = max(lo, f)
    if hi is not None:
        f = min(hi, f)
    return f


def clean_note(n: dict, i: int = 0) -> dict | None:
    try:
        t0 = _num(n.get("t0"), -1.0, 0.0, 36000.0)
        t1 = _num(n.get("t1"), -1.0, 0.0, 36000.0)
        midi = _num(n.get("midi"), -1.0, 0.0, 127.0)
        vel = int(_num(n.get("vel"), 92.0, 20.0, 127.0))
    except Exception:
        return None
    if t0 < 0 or t1 < 0 or midi < 0:
        return None
    if t1 <= t0:
        t1 = t0 + 0.08
    art = str(n.get("art") or "normal")
    if art not in ("normal", "legato", "staccato", "marcato"):
        art = "normal"
    return {"id": str(n.get("id") or f"n{i:05d}"), "t0": round(t0, 3),
            "t1": round(t1, 3), "midi": round(midi, 2), "vel": vel,
            "art": art, "src": str(n.get("src") or "gen")}


def normalize_notes(notes: list) -> list[dict]:
    out = []
    for i, n in enumerate(notes or []):
        if not isinstance(n, dict):
            continue
        c = clean_note(n, i)
        if c:
            out.append(c)
        if len(out) >= MAX_NOTES:
            break
    out.sort(key=lambda n: n["t0"])
    return out


def _id_seen(notes: list[dict]) -> None:
    seen = {}
    for i, n in enumerate(notes):
        nid = str(n.get("id") or "")
        if not nid or nid in seen:
            nid = f"n{seen.get('__next', 0) + i:05d}"
        while nid in seen:
            nid = nid + "x"
        seen[nid] = 1
        n["id"] = nid


# ------------------------------------------------------------------ 渲染
def _blocks_geom(rec: dict) -> tuple[float, int, float]:
    """返回 (块长秒, 块数, 总长秒)。块长 = 一小节，至少 1.0 s。"""
    bs = _num(rec.get("barSec"), 2.0, 0.8, 12.0)
    total = float(rec.get("totalSec") or 0.0)
    if total <= 0:
        last = max((float(n["t1"]) for n in rec.get("notes") or []), default=0.0)
        total = max(4.0, last + 2.5)
    total = _num(total, 4.0, 1.0, 3600.0)
    nb = max(1, int(math.ceil(total / bs - 1e-6)))
    return bs, nb, total


def _sig(rec: dict) -> tuple:
    bs, nb, total = _blocks_geom(rec)
    env = rec.get("env") or {}
    st = env.get("starts") or []
    gn = env.get("gains") or []
    return (round(bs, 4), nb, round(total, 3), rec.get("inst"),
            round(_num(rec.get("shift"), 0.0), 3), int(_num(rec.get("seed"), 90)),
            round(_num(rec.get("level"), 0.5), 5), round(_num(rec.get("pan"), 0.0), 4),
            len(st), round(float(st[0]), 3) if st else 0.0,
            tuple(round(float(x), 4) for x in gn[:8]))


def _env_gain(rec: dict, t: float) -> float:
    env = rec.get("env") or {}
    st = env.get("starts") or []
    gn = env.get("gains") or []
    n = min(len(st), len(gn))
    if n < 1:
        return 1.0
    if n == 1:
        return float(gn[0])
    tt = np.asarray(st[:n], dtype=np.float64)
    gg = np.asarray(gn[:n], dtype=np.float64)
    return float(np.interp(t, tt, gg))


def _render_block(rec: dict, inst, notes: list[dict], a: float, b: float, idx: int) -> np.ndarray:
    level = _num(rec.get("level"), 0.5, 0.0, 4.0)
    pan0 = _num(rec.get("pan"), 0.0, -1.0, 1.0)
    shift = _num(rec.get("shift"), 0.0, -48.0, 48.0)
    seed = int(_num(rec.get("seed"), 90)) + idx * 7919
    rng = np.random.default_rng(seed)
    ln = max(256, int(round((b - a + TAIL) * SR)))
    buf = np.zeros((ln, 2), dtype=np.float32)
    lo, hi = inst.keys
    for n in notes:
        t0 = float(n["t0"])
        if t0 < a - 1e-6 or t0 >= b - 1e-6:
            continue
        midi = float(n["midi"]) + shift
        midi = max(lo, min(hi, midi))
        dur = max(0.06, float(n["t1"]) - t0)
        art = n.get("art") or "normal"
        if art == "staccato":
            dur = min(dur, 0.10)
        vel = int(max(20, min(124, n.get("vel") or 92)))
        jitter = float(rng.normal(0.0, 0.25 * 0.012))
        tail = min(1.4, 0.28 + dur) if art != "staccato" else 0.16
        sig = instruments.play_cached(inst, midi, vel, dur * 1.06, 0.0, tail)
        if sig is None:
            continue
        i = int(max(0.0, (t0 - a) + jitter) * SR)
        if i >= ln:
            continue
        p = pan0 + (float(rng.uniform(-0.08, 0.08)) if abs(pan0) < 1e-6 else 0.0)
        ll = float(np.sqrt((1.0 - p) * 0.5)) * 1.414 * level
        rr = float(np.sqrt((1.0 + p) * 0.5)) * 1.414 * level
        m = min(sig.shape[0], ln - i)
        buf[i:i + m, 0] += sig[:m, 0] * ll
        buf[i:i + m, 1] += sig[:m, 1] * rr
    return buf


def _ensure_cache(rec: dict) -> dict:
    tid = rec["trackId"]
    sig = _sig(rec)
    c = _CACHE.get(tid)
    if c and c["sig"] == sig:
        return c
    _, nb, total = _blocks_geom(rec)
    if c is None and len(_CACHE) >= _CACHE_KEEP:
        _CACHE.pop(next(iter(_CACHE)), None)
    c = {"sig": sig, "blocks": [None] * nb}
    _CACHE[tid] = c
    # 先从磁盘缓存装满：签名一致就整块搬回来，省掉一次整轨重算
    got = _disk_load(tid, sig, nb)
    if got is not None:
        c["blocks"] = got
    else:
        _disk_reset(tid, sig, nb)
    return c


# ---------------------------------------------------------------- 磁盘块缓存
def _safe(tid: str) -> str:
    return "".join(ch for ch in str(tid or "") if ch.isalnum() or ch in "_-") or "x"


def _cdir(tid: str) -> str:
    return os.path.join(cache_dir(), _safe(tid))


def _sig_list(sig: tuple) -> list:
    return [list(x) if isinstance(x, tuple) else x for x in sig]


def _disk_reset(tid: str, sig: tuple, nb: int) -> None:
    d = _cdir(tid)
    try:
        if os.path.isdir(d):
            for f in os.listdir(d):
                os.remove(os.path.join(d, f))
        os.makedirs(d, exist_ok=True)
        meta = {"tag": CACHE_TAG, "sig": _sig_list(sig), "nb": int(nb),
                "sr": int(SR), "blen": int(round((_blocks_geom_bare(sig) + TAIL) * SR))}
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        _disk_prune(keep=tid)
    except OSError:
        pass


def _blocks_geom_bare(sig: tuple) -> float:
    return float(sig[0]) if sig else 2.0


def _disk_meta(tid: str) -> dict | None:
    p = os.path.join(_cdir(tid), "meta.json")
    try:
        with open(p, encoding="utf-8") as f:
            m = json.load(f)
        return m if m.get("tag") == CACHE_TAG else None
    except (OSError, ValueError):
        return None


def _disk_load(tid: str, sig: tuple, nb: int) -> list | None:
    m = _disk_meta(tid)
    if not m or m.get("nb") != nb or m.get("sig") != _sig_list(sig):
        return None
    d = _cdir(tid)
    blen = int(m.get("blen") or 0)
    if blen <= 0:
        return None
    out = []
    for j in range(nb):
        p = os.path.join(d, f"b{j:04d}.f16")
        try:
            raw = np.fromfile(p, dtype=np.float16)
        except OSError:
            return None
        if raw.size != blen * 2:
            return None
        out.append(raw.reshape(blen, 2).astype(np.float32))
    try:
        os.utime(d, None)   # 刷新 mtime，给 LRU 用
    except OSError:
        pass
    return out


def _disk_save(tid: str, j: int, blk: np.ndarray) -> None:
    try:
        d = _cdir(tid)
        if not os.path.isdir(d):
            return
        arr = np.ascontiguousarray(blk, dtype=np.float16)
        arr.tofile(os.path.join(d, f"b{j:04d}.f16"))
    except OSError:
        pass


def _disk_prune(keep: str = "") -> None:
    """只留最近 CACHE_TRACKS 条轨的块缓存（按目录 mtime），控制磁盘占用。"""
    try:
        if not os.path.isdir(cache_dir()):
            return
        dirs = [os.path.join(cache_dir(), x) for x in os.listdir(cache_dir())]
        dirs = [d for d in dirs if os.path.isdir(d)]
        dirs.sort(key=lambda d: os.path.getmtime(d), reverse=True)
        for d in dirs[CACHE_TRACKS:]:
            if os.path.basename(d) == _safe(keep):
                continue
            for f in os.listdir(d):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass
            try:
                os.rmdir(d)
            except OSError:
                pass
    except OSError:
        pass


def drop_disk(tid: str) -> None:
    d = _cdir(tid)
    try:
        for f in os.listdir(d):
            os.remove(os.path.join(d, f))
        os.rmdir(d)
    except OSError:
        pass


def render(rec: dict, notes: list[dict] | None = None, dirty: list[float] | None = None,
           force: bool = False) -> dict:
    """渲染整轨；dirty 给的是"被改动音符的时间范围"（会换算成块编号，只重算这些块）。"""
    notes = notes if notes is not None else rec.get("notes") or []
    inst = instruments.get(rec.get("inst") or "")
    if inst is None:
        raise ValueError("乐器采样缺失：" + str(rec.get("inst")))
    bs, nb, total = _blocks_geom(rec)
    c = _ensure_cache(rec)
    if force:
        c["blocks"] = [None] * nb
    todo = []
    if dirty is None or all(b is None for b in c["blocks"]):
        todo = list(range(nb))
    else:
        seen = set()
        for t in dirty:
            k = int(max(0.0, float(t) - TAIL) / bs)
            for j in (k - 1, k, k + 1):
                if 0 <= j < nb and j not in seen:
                    seen.add(j)
                    todo.append(j)
        # 首块永远补算，保证前奏有东西
        if 0 not in seen and c["blocks"][0] is None:
            todo.append(0)
    played = 0
    for j in sorted(set(todo)):
        a, b = j * bs, (j + 1) * bs
        blk = _render_block(rec, inst, notes, a, b, j)
        g = _env_gain(rec, (a + b) * 0.5)
        if abs(g - 1.0) > 1e-4:
            blk = blk * np.float32(g)
        c["blocks"][j] = blk
        _disk_save(rec["trackId"], j, blk)
        played += 1
    n_out = max(256, int(round(total * SR)))
    out = np.zeros((n_out, 2), dtype=np.float32)
    for j, blk in enumerate(c["blocks"]):
        if blk is None:
            continue
        i0 = int(round(j * bs * SR))
        if i0 >= n_out:
            continue
        m = min(blk.shape[0], n_out - i0)
        out[i0:i0 + m] += blk[:m]
    norm = _num(rec.get("norm"), 1.0, 0.05, 20.0)
    if abs(norm - 1.0) > 1e-4:
        out *= np.float32(norm)
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > 0.98:
        out *= np.float32(0.98 / peak)
        peak = float(np.max(np.abs(out)))
    return {"buf": out, "peak": peak, "blocks": played, "total": total,
            "idx": sorted(set(todo)), "bs": bs}


def prewarm(rec: dict) -> bool:
    """在后台把这条轨的块补齐（打开编辑器时调一次），这样第一次拖动就是几十毫秒级。"""
    try:
        inst = instruments.get(rec.get("inst") or "")
        if inst is None:
            return False
        c = _ensure_cache(rec)
        _, nb, _ = _blocks_geom(rec)
        bs = _blocks_geom(rec)[0]
        if all(b is not None for b in c["blocks"]):
            return True
        for j in range(nb):
            if c["blocks"][j] is None:
                blk = _render_block(rec, inst, rec.get("notes") or [], j * bs, (j + 1) * bs, j)
                g = _env_gain(rec, (j + 0.5) * bs)
                if abs(g - 1.0) > 1e-4:
                    blk = blk * np.float32(g)
                c["blocks"][j] = blk
                _disk_save(rec["trackId"], j, blk)
        return True
    except Exception:
        return False


def write_track(rec: dict, notes: list[dict] | None = None,
                dirty: list[float] | None = None, force: bool = False) -> dict:
    res = render(rec, notes=notes, dirty=dirty, force=force)
    p = os.path.join(project.tracks_dir(), rec["file"])
    sr = SR
    blocks = _CACHE.get(rec["trackId"], {}).get("blocks") or []
    complete = bool(blocks) and all(b is not None for b in blocks)
    if not complete:
        # 缓存不全（刚重启/换过轨）：内容有洞，必须整轨重算再整轨写，
        # 不能拿"只有几个块"的缓冲去覆盖原文件，否则整首会变成静音坑
        res = render(rec, notes=notes, dirty=None, force=True)
        blocks = _CACHE.get(rec["trackId"], {}).get("blocks") or []
        complete = bool(blocks) and all(b is not None for b in blocks)
        force = True
    buf = res["buf"]
    patched = False
    idx = res.get("idx") or []
    if not force and complete and idx and len(idx) < len(blocks):
        # 只改了几个小节：把这几块的样本直接盖回原文件（几十毫秒），不整轨重写
        bs = float(res.get("bs") or 1.7)
        ranges = []
        for j in idx:
            a = int(round(j * bs * sr))
            b = int(round((j * bs + bs + TAIL) * sr))
            if ranges and a <= ranges[-1][1] + 8:
                ranges[-1] = (ranges[-1][0], max(ranges[-1][1], b))
            else:
                ranges.append((a, b))
        n = buf.shape[0]
        patched = True
        for a, b in ranges:
            a = max(0, min(n, a))
            b = max(a, min(n, b))
            if b - a <= 0:
                continue
            if not audio_io.patch_wav_region(p, buf[a:b], a, sr, 24):
                patched = False
                break
    if not patched:
        audio_io.write_wav(p, buf, sr, 24)
    dur = audio_io.duration_of(buf, sr)
    state = project.load()
    tr = project.find(state, rec["trackId"])
    if tr:
        tr["duration"] = round(float(dur), 4)
        project.save(state)
    res.pop("buf", None)
    res.pop("idx", None)
    res.pop("bs", None)
    res["duration"] = dur
    res["partial"] = patched
    return res


def create(track: dict, inst_id: str, notes: list[dict], *, kind: str, tag: str,
           level: float, pan: float = 0.0, seed: int = 90, shift: float | None = None,
           env: dict | None = None, bar_sec: float = 2.0, total: float = 0.0,
           write: bool = True, ref_peak: float | None = None,
           key: str | None = None, scale: str | None = None) -> dict:
    """新建一条轨的音符源，并把 WAV 渲染出来（调用方已把轨道加进工程）。"""
    if shift is None:
        inst = instruments.get(inst_id)
        if inst is not None and notes:
            from . import melody as melody_mod
            shift = melody_mod._fit_shift(inst, notes, 0)
    notes = normalize_notes(notes)
    _id_seen(notes)
    rec = {"trackId": track["id"], "file": track["file"], "inst": inst_id,
           "kind": kind, "tag": tag, "seed": int(seed),
           "shift": round(float(shift or 0.0), 3),
           "level": round(float(level), 5), "pan": round(float(pan), 4),
           "barSec": round(float(bar_sec), 4),
           "totalSec": round(max(float(total or 0),
                                max((n["t1"] for n in notes), default=0) + 2.5), 3),
           "env": env if isinstance(env, dict) else None, "norm": 1.0,
           "key": key, "scale": scale, "notes": notes}
    save(rec)
    # 估峰值：write=True 全轨渲染；write=False（生成端已有音频）只抽 8 块估,
    # 别为了一个归一化系数把整轨再渲染一遍
    c = _ensure_cache(rec)
    bs_, nb, _ = _blocks_geom(rec)
    inst_obj = instruments.get(inst_id)
    if inst_obj is None:
        return rec
    idxs = list(range(nb)) if write else sorted(set(
        [0, nb - 1] + list(range(0, nb, max(1, nb // 8)))))
    peak = 1e-6
    for j in idxs:
        blk = c["blocks"][j]
        if blk is None:
            a, b = j * bs_, (j + 1) * bs_
            blk = _render_block(rec, inst_obj, notes, a, b, j)
            g = _env_gain(rec, (a + b) * 0.5)
            if abs(g - 1.0) > 1e-4:
                blk = blk * np.float32(g)
            c["blocks"][j] = blk
        if blk.size:
            peak = max(peak, float(np.max(np.abs(blk))))
    if ref_peak is not None and float(ref_peak) > 1e-6:
        # 已有音频是别的渲染器出来的：把归一化系数对齐到那条轨的实际峰值，
        # 这样第一次改音符时响度不会突然跳一档
        rec["norm"] = round(min(8.0, max(0.05, float(ref_peak) / peak)), 5)
    else:
        rec["norm"] = round(min(8.0, max(0.05, 0.70 / peak)), 5)
    save(rec)
    _UNDO[rec["trackId"]] = []
    _REDO[rec["trackId"]] = []
    if write:
        write_track(rec)
    return rec


# ------------------------------------------------------------------ 算子
def _span(notes: list[dict]) -> list[float]:
    if not notes:
        return [0.0]
    return [min(n["t0"] for n in notes), max(n["t1"] for n in notes)]


def op(rec: dict, spec: dict) -> tuple[dict, list[float], str]:
    """批量算符。返回 (rec, 影响时间范围, 说明)。"""
    notes = rec.get("notes") or []
    name = str(spec.get("op") or "").strip()
    if name not in ("quantize", "humanize", "performance", "velcurve", "transpose",
                    "scalefit", "legato", "thin", "dynamics"):
        raise ValueError("未知算子：" + name)
    push_undo(rec)
    beat = _num(rec.get("barSec"), 2.0, 0.4, 12.0) / 4.0
    before = _span(notes)
    msg = name
    if name == "quantize":
        grid = _num(spec.get("grid"), 16, 1, 96)
        strength = _num(spec.get("strength"), 1.0, 0.0, 1.0)
        step = max(0.02, rec.get("barSec", 2.0) / 4.0 / (grid / 4.0))
        for n in notes:
            for k in ("t0", "t1"):
                t = float(n[k])
                snapped = round(t / step) * step
                n[k] = round(t + (snapped - t) * strength, 3)
        msg = f"量化 1/{int(grid)}（强度 {strength:.0%}）"
    elif name == "humanize":
        amt = _num(spec.get("ms"), 6.0, 0.0, 40.0)
        rng = np.random.default_rng(int(_num(spec.get("seed"), 7)))
        for n in notes:
            d = float(rng.normal(0.0, amt / 1000.0))
            n["t0"] = round(max(0.0, float(n["t0"]) + d), 3)
            n["t1"] = round(max(float(n["t0"]) + 0.05, float(n["t1"]) + d), 3)
        msg = f"时间人性化 ±{amt:.0f} ms"
    elif name == "performance":
        from . import performance as perf
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else None
        strength = _num(spec.get("strength"), 1.0, 0.0, 1.0)
        sw = _num(spec.get("swing"), 0.12, 0.0, 0.4)
        perf.apply(notes, an, kind=str(rec.get("kind") or "lead"),
                   strength=strength, swing_amount=sw)
        msg = "演奏化（重音 + 乐句弧线 + 摇摆 + 气口 + 奏法）"
    elif name == "velcurve":
        amt = _num(spec.get("amount"), 0.35, -1.0, 1.0)     # >0 拉大动态，<0 压平
        vs = [float(n.get("vel") or 92) for n in notes] or [92.0]
        mid = sum(vs) / len(vs)
        for n in notes:
            v = float(n.get("vel") or 92)
            n["vel"] = int(max(30, min(124, round(mid + (v - mid) * (1.0 + amt)))))
        msg = f"力度曲线 {'拉大' if amt >= 0 else '压平'}动态 {abs(amt):.0%}"
    elif name == "transpose":
        semis = int(_num(spec.get("semis"), 0, -24, 24))
        for n in notes:
            n["midi"] = round(max(0.0, min(127.0, float(n["midi"]) + semis)), 2)
        msg = f"移调 {semis:+d} 半音"
    elif name == "scalefit":
        from . import melody as melody_mod
        key = spec.get("key") or rec.get("key")
        scale = spec.get("scale") or rec.get("scale")
        pcs = melody_mod._scale_pcs(key, scale)
        if pcs:
            for n in notes:
                m = int(round(float(n["midi"])))
                best = min(pcs, key=lambda pc: min((m - pc) % 12, (pc - m) % 12))
                dm = (m - best) % 12
                if dm:
                    cand = m - dm if dm <= 6 else m + (12 - dm)
                    n["midi"] = float(max(0, min(127, cand)))
        msg = "吸附到调内音"
    elif name == "legato":
        out = sorted(notes, key=lambda n: float(n["t0"]))
        for i, n in enumerate(out[:-1]):
            nxt = out[i + 1]
            gap = float(nxt["t0"]) - float(n["t1"])
            if -0.02 <= gap <= 0.12:
                n["t1"] = round(float(nxt["t0"]) - 0.01, 3)
                n["art"] = "legato"
        msg = "连奏（相邻音接上，去掉缝隙）"
    elif name == "thin":
        rate = _num(spec.get("rate"), 0.25, 0.0, 0.9)
        if notes:
            keep = []
            rng = np.random.default_rng(int(_num(spec.get("seed"), 11)))
            for n in sorted(notes, key=lambda x: float(x["t0"])):
                short = (float(n["t1"]) - float(n["t0"])) < beat * 0.4
                if short and float(rng.random()) < rate and len(keep) > 1:
                    continue
                keep.append(n)
            notes[:] = keep
        msg = f"抽稀 {rate:.0%} 的碎音"
    elif name == "dynamics":
        db = _num(spec.get("db"), 0.0, -18.0, 18.0)
        g = 10.0 ** (db / 20.0)
        for n in notes:
            n["vel"] = int(max(30, min(124, round(float(n.get("vel") or 92) * g))))
        msg = f"整体力度 {db:+.1f} dB"
    else:
        raise ValueError("未知算子：" + name)
    notes = normalize_notes(notes)
    _id_seen(notes)
    rec["notes"] = notes
    after = _span(notes)
    save(rec)
    return rec, [before[0], before[1], after[0], after[1]], msg


def patch_notes(rec: dict, edits: list[dict], delete_ids: list[str] | None = None,
                add: list[dict] | None = None) -> tuple[dict, list[float]]:
    """单音编辑：改已有音（按 id 匹配）、删几个、加几个。返回受影响时间。"""
    push_undo(rec)
    notes = rec.get("notes") or []
    by_id = {n["id"]: n for n in notes}
    dirty = []
    for e in edits or []:
        if not isinstance(e, dict):
            continue
        nid = str(e.get("id") or "")
        n = by_id.get(nid)
        if n is None:
            continue
        dirty += [float(n["t0"]), float(n["t1"])]
        patch = {k: e[k] for k in ("t0", "t1", "midi", "vel", "art") if k in e}
        if not patch:
            continue
        merged = dict(n)
        merged.update(patch)
        c = clean_note(merged, 0)
        if c:
            c["id"] = nid
            c["src"] = n.get("src") or "edit"
            n.update(c)
            dirty += [float(n["t0"]), float(n["t1"])]
    drop = set(str(x) for x in (delete_ids or []))
    if drop:
        for n in notes:
            if n["id"] in drop:
                dirty += [float(n["t0"]), float(n["t1"])]
        notes = [n for n in notes if n["id"] not in drop]
    for raw in add or []:
        if not isinstance(raw, dict):
            continue
        c = clean_note(raw, len(notes))
        if c:
            c["src"] = "edit"
            notes.append(c)
            dirty += [float(c["t0"]), float(c["t1"])]
    notes = normalize_notes(notes)
    _id_seen(notes)
    rec["notes"] = notes
    save(rec)
    return rec, dirty or [0.0, float(rec.get("totalSec") or 4.0)]


# ------------------------------------------------------------------ SMF 导出
def to_smf(rec: dict, name: str | None = None) -> bytes:
    notes = rec.get("notes") or []
    bar = _num(rec.get("barSec"), 2.0, 0.3, 12.0)
    bpm = 60.0 / max(0.05, bar / 4.0)
    tpq = 480
    tempo = int(round(60_000_000.0 / bpm))
    ev = []
    for n in notes:
        t0 = float(n["t0"])
        t1 = max(t0 + 0.03, float(n["t1"]))
        p = int(max(0, min(127, round(float(n["midi"])))))
        v = int(max(1, min(127, n.get("vel") or 92)))
        ev.append((int(round(t0 * bpm / 60.0 * tpq)), 0x90, p, v))
        ev.append((int(round(t1 * bpm / 60.0 * tpq)), 0x80, p, 0))
    ev.sort(key=lambda e: (e[0], e[1]))
    body = bytearray()
    body += b"\x00\xff\x51\x03" + struct.pack(">I", tempo)[1:]
    name_b = (name or rec.get("tag") or "StemLab").encode("utf-8")[:60]
    body += b"\x00\xff\x03" + bytes([len(name_b)]) + name_b
    last = 0
    for t, st, p, v in ev:
        d = t - last
        last = t
        body += _vlq(d) + bytes([st, p, v])
    body += _vlq(0) + b"\xff\x2f\x00"
    head = b"MThd" + struct.pack(">IHHH", 6, 0, 1, tpq)
    return head + b"MTrk" + struct.pack(">I", len(body)) + bytes(body)


def _vlq(v: int) -> bytes:
    v = int(max(0, v))
    out = [v & 0x7F]
    v >>= 7
    while v:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    return bytes(reversed(out))
