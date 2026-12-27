"""主旋律乐器化：从原曲里把最突出的旋律线（通常是人声主唱）提出来，
再交给采样库里的乐器重新演奏，叠在原曲上当"加旋律/对唱"。

和 autoscore 的区别：autoscore 用的是和弦与时值模板（伴奏层），
这里用的是**原曲自己的音高曲线**，所以节奏与旋律跟原曲是同一句话。

流程：
1. `tune.analyze()` 给出逐帧音高与音符段（YIN）；
2. 八度跳变纠正 + 中值平滑，避免把和声/低音误判成旋律；
3. 起音吸附到原曲 1/16 网格（用 analysis 的 beatTimes），时值吸附到网格整数倍，
   这样出来的音符与原曲节奏严格咬合；
4. 按乐器音域整体移八度，逐音调用采样器（多层力度 + 轮换 + 微失谐）。
"""
from __future__ import annotations

import numpy as np

from . import instruments as instruments_mod

SR = 48000


def _grid(an: dict) -> tuple[float, float]:
    """返回 (网格起点秒, 1/16 步长秒)。没有拍点就按 BPM 推。"""
    bt = [float(t) for t in (an.get("beatTimes") or [])]
    bpm = float(an.get("bpm") or 120.0)
    if len(bt) >= 4:
        diffs = np.diff(np.asarray(bt, dtype=np.float64))
        beat = float(np.median(diffs[diffs > 0.05])) if np.any(diffs > 0.05) else 60.0 / bpm
        fb = an.get("firstBeat")
        origin = float(fb) if fb is not None else float(an.get("beatOffset") or bt[0])
    else:
        beat = 60.0 / bpm
        origin = float(an.get("firstBeat") or an.get("beatOffset") or 0.0)
    return origin, max(0.03, beat / 4.0)


def _median(v: list[float], k: int) -> list[float]:
    if k <= 1 or not v:
        return list(v)
    h = k // 2
    out = []
    for i in range(len(v)):
        a = max(0, i - h)
        b = min(len(v), i + h + 1)
        out.append(float(np.median(v[a:b])))
    return out


def extract(tune: dict, an: dict, min_dur: float = 0.09,
            simplify: float = 0.35, snap: bool = True,
            max_gap: float = 0.06) -> list[dict]:
    """把音高曲线整理成可演奏的音符表 [{t0,t1,midi,vel}]。"""
    raw = [n for n in (tune.get("notes") or []) if float(n["t1"]) - float(n["t0"]) >= min_dur]
    if not raw:
        return []
    raw.sort(key=lambda n: float(n["t0"]))

    # 1) 八度跳变纠正：与最近 7 个音的中值差超过 8.5 半音，按最近的 ±12 拉回来
    med_run: list[float] = []
    fixed = []
    for n in raw:
        m = float(n["midi"])
        if med_run:
            ref = float(np.median(med_run[-7:]))
            while m - ref > 8.5:
                m -= 12.0
            while ref - m > 8.5:
                m += 12.0
        fixed.append({"t0": float(n["t0"]), "t1": float(n["t1"]), "midi": m})
        med_run.append(m)

    # 2) 中值平滑音高（保留时值），去掉颤音/滑音造成的半音抖
    pitches = _median([f["midi"] for f in fixed], 3)
    for f, p in zip(fixed, pitches):
        f["midi"] = float(np.round(p * 2.0) / 2.0)         # 收成半音

    # 3) 合并同音、短间隙
    merged: list[dict] = []
    for f in fixed:
        if merged and abs(merged[-1]["midi"] - f["midi"]) < 0.6 \
                and f["t0"] - merged[-1]["t1"] <= max_gap:
            merged[-1]["t1"] = max(merged[-1]["t1"], f["t1"])
            continue
        if merged and f["t0"] < merged[-1]["t1"]:          # 重叠：留更长的那个
            if (f["t1"] - f["t0"]) > (merged[-1]["t1"] - merged[-1]["t0"]):
                merged[-1] = dict(f)
            continue
        merged.append(dict(f))

    # 4) 简化：simplify 越大，越只留长音（吹管乐器的换气感）
    if simplify > 0:
        keep = []
        for i, f in enumerate(merged):
            dur = f["t1"] - f["t0"]
            if dur < 0.09 + 0.22 * simplify and i > 0 and i + 1 < len(merged):
                prev, nxt = merged[i - 1], merged[i + 1]
                if abs(f["midi"] - prev["midi"]) <= 2 and abs(f["midi"] - nxt["midi"]) <= 2:
                    prev["t1"] = max(prev["t1"], f["t1"])     # 经过音被吸收进前一个音
                    continue
            keep.append(f)
        merged = keep

    # 5) 吸附到原曲 1/16 网格，时值取网格整数倍
    origin, step = _grid(an)
    out = []
    for f in merged:
        t0, t1 = f["t0"], max(f["t1"], f["t0"] + 0.05)
        if snap:
            t0 = origin + round((t0 - origin) / step) * step
            t1 = origin + round((t1 - origin) / step) * step
            if t1 - t0 < step * 0.5:
                t1 = t0 + step
        if t0 < 0:
            t0, t1 = 0.0, t1 - t0
        vel = 96 if (t1 - t0) > 0.35 else 88
        out.append({"t0": round(t0, 3), "t1": round(t1, 3),
                    "midi": float(f["midi"]), "vel": vel})
    return out


def _fit_shift(inst, notes: list[dict], octave: int) -> int:
    """把旋律整体移到这件乐器好听的音域里（用户选的八度优先，其次自动就近）。"""
    lo, hi = inst.keys
    med = float(np.median([n["midi"] for n in notes])) if notes else 60.0
    shift = int(octave) * 12
    for _ in range(4):
        if med + shift < lo + 3:
            shift += 12
        elif med + shift > hi - 3:
            shift -= 12
        else:
            break
    return shift


def render(notes: list[dict], inst_id: str, octave: int = 0, level: float = 0.7,
           humanize: float = 0.25, pan: float = 0.0, tail_sec: float = 1.2,
           seed: int = 20261227, sr: int = SR) -> np.ndarray | None:
    """把音符表用一件乐器渲染成立体声轨（长度覆盖到最后一个音 + tail）。"""
    inst = instruments_mod.get(inst_id)
    if inst is None or not notes:
        return None
    shift = _fit_shift(inst, notes, octave)
    rng = np.random.default_rng(seed)
    end = max(n["t1"] for n in notes) + tail_sec
    total = max(1, int(round(end * sr)))
    buf = np.zeros((total, 2), dtype=np.float32)
    l = np.sqrt((1.0 - pan) * 0.5) * 1.414
    r = np.sqrt((1.0 + pan) * 0.5) * 1.414
    for n in notes:
        midi = float(n["midi"]) + shift
        midi = max(inst.keys[0], min(inst.keys[1], midi))
        dur = max(0.06, float(n["t1"]) - float(n["t0"]))
        vel = int(max(40, min(124, n.get("vel") or 92)))
        jitter = float(rng.normal(0.0, humanize * 0.012)) if humanize > 0 else 0.0
        sig = inst.play(midi, vel, dur * 1.06, rng, gain=1.0,
                        detune_cents=float(rng.normal(0.0, humanize * 6.0)),
                        tail=min(1.4, 0.35 + dur), pan=0.0)
        if sig is None:
            continue
        i = int(max(0.0, float(n["t0"]) + jitter) * sr)
        if i >= total:
            continue
        sig = np.asarray(sig, dtype=np.float32)
        if sig.ndim == 1:
            seg = sig[:, None]
            buf[i:i + seg.shape[0], 0] += seg[:, 0] * l * level
            buf[i:i + seg.shape[0], 1] += seg[:, 0] * r * level
        else:
            m = min(sig.shape[0], total - i)
            buf[i:i + m, 0] += sig[:m, 0] * l * level
            buf[i:i + m, 1] += sig[:m, 1] * r * level
    pk = float(np.max(np.abs(buf)))
    if pk > 0.7:
        buf *= 0.7 / pk
    return buf if pk > 1e-6 else None
