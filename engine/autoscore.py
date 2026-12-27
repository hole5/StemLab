"""一键智能配乐：分析原曲 → 生成 4/8 小节伴奏 loop → 按段落平铺对齐原曲。

思路（不训模型，纯规则 + 真实音源）：
1. `analysis.analyze()` 拿到 速度 / 第一小节位置 / 调性 / 和弦循环 / 段落能量；
2. 用编曲器只渲染"一个循环单元"（4 或 8 小节），整首 146 小节全量渲染太慢，
   而且流行歌本来就是循环的；
3. 把这个 loop 从原曲第一小节头开始平铺到整首结尾，接缝处做 40 ms 等功率交叉淡化；
4. 按段落能量给不同增益（副歌抬一点、主歌压一点），段落交界 120 ms 斜坡；
5. 结尾做淡出，避免"结尾突然断"。

所有音色都来自项目自带真实采样库，输出 48 kHz 立体声 float32。
"""
from __future__ import annotations

import hashlib
import json
import os

import numpy as np

from . import arranger
from .audio_io import PROJECT_SR
from . import project as project_mod

DEFAULT_PARTS = {"drums": True, "bass": True, "chords": True, "arp": True, "pad": False, "lead": False}


def _xfade_tile(loop: np.ndarray, total: int, xfade: int) -> np.ndarray:
    """把 loop 等功率交叉淡化地铺满 total 个采样点（每段尾巴淡出、下一段头淡入）。"""
    n = loop.shape[0]
    ch = loop.shape[1] if loop.ndim > 1 else 1
    out = np.zeros((total, ch), dtype=np.float32)
    if n <= 4:
        return out
    k = int(min(max(1, xfade), n // 4))
    ramp = np.linspace(0.0, 1.0, k, dtype=np.float32)[:, None]
    fin = np.sin(ramp * np.pi / 2.0) ** 2
    fout = np.cos(ramp * np.pi / 2.0) ** 2
    pos = 0
    first = True
    while pos < total:
        seg = loop.copy()
        seg[n - k:] *= fout
        if not first:
            seg[:k] *= fin
        take = min(n, total - pos)
        out[pos:pos + take] += seg[:take]
        if take < n:
            break
        pos += n - k
        first = False
    return out


def _render_loop(an: dict, genre: str, p: dict, humanize: float,
                 tb: dict) -> tuple[np.ndarray, float | None]:
    """渲染一个循环单元并缓存。返回 (loop 立体声, bar_dur 或 None=命中缓存)。"""
    bpm = float(an["bpm"])
    key = str(an["key"])
    scale = str(an["scale"])
    loop_romans = list(an.get("loop") or ["I", "V", "vi", "IV"])
    loop_bars = int(an.get("loopBars") or len(loop_romans) or 4)
    loop_romans = loop_romans[:loop_bars]
    if len(loop_romans) < loop_bars:                     # 和弦表不够就循环补齐
        loop_romans = (loop_romans * loop_bars)[:loop_bars]
    prog = "|".join(loop_romans)                         # '|' 是编曲器的分隔符，罗马数字里没有它
    groove = an.get("groove") if isinstance(an.get("groove"), dict) else None

    # 一个循环单元的渲染要 20 秒上下，参数没变就直接复用上次的 loop
    # GROOVE_VER：编曲/鼓型逻辑一改就换号，避免命中旧算法生成的 loop
    sig = json.dumps({"v": 4, "bpm": round(bpm, 3), "key": key, "scale": scale, "genre": genre,
                      "bars": loop_bars, "prog": prog, "parts": p,
                      "hum": round(humanize, 3), "tb": tb, "grv": groove},
                     sort_keys=True, ensure_ascii=False)
    tag = hashlib.md5(sig.encode("utf-8")).hexdigest()[:16]
    cache_dir = os.path.join(project_mod.DATA, "cache")
    cache_path = os.path.join(cache_dir, f"loop_{tag}.npy")
    loop = None
    if os.path.isfile(cache_path):
        try:
            loop = np.load(cache_path).astype(np.float32)
        except Exception:
            loop = None
    if loop is not None:
        return loop, None

    res = arranger.arrange(
        bpm, key, scale, genre, loop_bars, prog, p,
        use_samples=True, humanize=humanize, use_instruments=True,
        chords_inst=str(tb.get("chords") or "auto"),
        lead_inst=str(tb.get("lead") or "auto"),
        pad_inst=str(tb.get("pad") or "auto"),
        bass_inst=str(tb.get("bass") or "auto"),
        groove=groove,
    )
    bar_dur = float(res["bar_dur"])
    for y in res["tracks"].values():
        y = np.asarray(y, dtype=np.float32)
        if loop is None:
            loop = y.copy()
        else:
            n = min(loop.shape[0], y.shape[0])
            if loop.ndim > y.ndim:
                loop[:n] += y[:n, None] if y.ndim == 1 else y[:n]
            elif loop.ndim < y.ndim:
                loop = np.repeat(loop[:, None], y.shape[1], axis=1)
                loop[:n] += y[:n]
            else:
                loop[:n] += y[:n]
    if loop is None:
        raise ValueError("编曲没有产出任何声部")
    if loop.ndim == 1:
        loop = np.repeat(loop[:, None], 2, axis=1)
    try:
        os.makedirs(cache_dir, exist_ok=True)
        np.save(cache_path, loop)
    except Exception:
        pass
    return loop, bar_dur


def _fit_loop(loop: np.ndarray, bar_dur: float | None, an: dict, sr: int) -> np.ndarray:
    """把 loop 长度对齐成整小节，保证平铺后小节线不漂。"""
    if loop.ndim == 1:
        loop = np.repeat(loop[:, None], 2, axis=1)
    loop_bars = int(an.get("loopBars") or len(an.get("loop") or []) or 4)
    if bar_dur is None:                                 # 命中缓存：按分析出来的小节长度推
        bar_dur = float(an.get("barSeconds") or (loop.shape[0] / sr / max(1, loop_bars)))
    exact = int(round(loop_bars * bar_dur * sr))
    if loop.shape[0] >= exact:
        return loop[:exact]
    return np.pad(loop, ((0, exact - loop.shape[0]), (0, 0)))


def _tile_and_shape(loop: np.ndarray, an: dict, level_db: float, chorus_db: float,
                    fade_out: float, sr: int) -> tuple[np.ndarray, np.ndarray, int, float]:
    """平铺 + 段落增益 + 首尾淡化。返回 (音频, 增益曲线, start 采样点, bar_dur)。"""
    bar_dur = float(an.get("barSeconds") or 0.0)
    loop_bars = int(an.get("loopBars") or len(an.get("loop") or []) or 4)
    if bar_dur <= 0:
        bar_dur = loop.shape[0] / sr / max(1, loop_bars)
    dur = float(an.get("duration") or (loop.shape[0] / sr))
    offset = max(0.0, float(an.get("beatOffset") or 0.0))
    total = int(round(dur * sr))
    ch = loop.shape[1]
    y = np.zeros((total, ch), dtype=np.float32)
    start = int(round(offset * sr))
    if start >= total:
        start = 0
    xfade = int(0.04 * sr)
    y[start:] = _xfade_tile(loop, total - start, xfade)

    # ---- 段落增益：主歌压、副歌抬，交界处 120 ms 斜坡
    gain = np.zeros(total, dtype=np.float32)
    secs = an.get("sections") or [{"startBar": 0, "endBar": int(an.get("bars") or loop_bars), "level": "A"}]
    base = 10.0 ** (level_db / 20.0)
    ramp = max(2, int(0.12 * sr))
    cur = base
    gain[:] = base
    for s in secs:
        t0 = start + int(round(float(s["startBar"]) * bar_dur * sr))
        t1 = start + int(round(float(s["endBar"]) * bar_dur * sr))
        t0 = max(0, min(total, t0))
        t1 = max(t0, min(total, t1))
        if t1 <= t0:
            continue
        tgt = base * (10.0 ** (chorus_db / 20.0) if s.get("level") == "B" else 1.0)
        if t0 - ramp >= 0:
            gain[t0 - ramp:t0] = np.linspace(cur, tgt, ramp, dtype=np.float32)
        gain[t0:t1] = tgt
        cur = tgt
    y *= gain[:, None]

    # ---- 结尾淡出（默认 2.5 s），顺手压一下起点的咔哒
    fo = int(min(total, max(0.2, fade_out) * sr))
    if fo > 0:
        y[-fo:] *= (np.linspace(1.0, 0.0, fo, dtype=np.float32) ** 1.2)[:, None]
    fi = int(0.05 * sr)
    if start + fi < total:
        y[start:start + fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    return y, gain, start, bar_dur


def _meta(an: dict, p: dict, genre: str, level_db: float, chorus_db: float,
          start: int, total: int, sr: int, secs_len: int, y: np.ndarray) -> dict:
    return {
        "bpm": round(float(an["bpm"]), 2),
        "key": str(an["key"]),
        "scale": str(an["scale"]),
        "bars": int(an.get("bars") or 0),
        "loopBars": int(an.get("loopBars") or 0),
        "loop": list(an.get("loop") or []),
        "progression": "|".join(list(an.get("loop") or [])),
        "start": round(start / sr, 3),
        "duration": round(total / sr, 3),
        "parts": [k for k, v in p.items() if v],
        "genre": genre,
        "levelDb": level_db,
        "chorusDb": chorus_db,
        "sections": secs_len,
        "peak": round(float(np.max(np.abs(y))), 3),
        "groove": bool(an.get("groove")),
    }


def _timeline_meta(meta: dict) -> dict:
    """音频里已经带着"第一小节之前的那点静音"，所以放到时间线上的起点必须是 0，
    否则会把已经对齐好的内容再往后推一个第一小节位置（整整差半小节，最容易听起来"不匹配"）。"""
    off = float(meta.get("start") or 0.0)
    meta["audioOffset"] = off
    meta["start"] = 0.0
    return meta


def build(an: dict, genre: str = "pop", parts: dict | None = None,
          level_db: float = -10.0, chorus_db: float = 1.5,
          fade_out: float = 2.5, humanize: float = 0.35,
          timbres: dict | None = None, sr: int = PROJECT_SR) -> tuple[np.ndarray, dict]:
    """返回 (配乐音频, 说明信息)。an 是 analysis.analyze() 的输出。"""
    p = dict(DEFAULT_PARTS)
    if parts:
        p.update({k: bool(v) for k, v in parts.items()})
    tb = timbres or {}
    loop, bar_dur = _render_loop(an, genre, p, humanize, tb)
    loop = _fit_loop(loop, bar_dur, an, sr)
    y, _gain, start, _bd = _tile_and_shape(loop, an, level_db, chorus_db, fade_out, sr)
    peak = float(np.max(np.abs(y))) or 1.0
    if peak > 0.99:                                    # 留一点余量，避免导出前就削波
        y *= 0.99 / peak
    secs = an.get("sections") or []
    return y, _timeline_meta(_meta(an, p, genre, level_db, chorus_db, start, y.shape[0], sr, len(secs), y))


def build_stems(an: dict, genre: str = "pop", parts: dict | None = None,
                level_db: float = -10.0, chorus_db: float = 1.5,
                fade_out: float = 2.5, humanize: float = 0.35,
                timbres: dict | None = None,
                sr: int = PROJECT_SR) -> tuple[dict[str, np.ndarray], dict]:
    """分轨版：每个声部各渲染一条，共用同一份段落增益与首尾淡化，混起来就是 build() 的效果。
    好处是混音台里每件乐器一条轨，可以单独推子 / 静音 / 独奏、单独换音色重做。"""
    p = dict(DEFAULT_PARTS)
    if parts:
        p.update({k: bool(v) for k, v in parts.items()})
    on = [k for k, v in p.items() if v]
    if not on:
        raise ValueError("至少要选一个声部")
    tb = timbres or {}
    stems: dict[str, np.ndarray] = {}
    peaks = []
    bar_dur_ref = None
    for k in on:
        try:
            only = {kk: (kk == k) for kk in p}          # 只渲染这一件，别的声部必须显式关掉
            loop, bd = _render_loop(an, genre, only, humanize, tb)
        except ValueError:
            continue                                    # 该风格没有这个声部（例如 rock 无琶音）
        if bd:
            bar_dur_ref = bd
        loop = _fit_loop(loop, bd, an, sr)
        y, gain, start, _bd = _tile_and_shape(loop, an, level_db, chorus_db, fade_out, sr)
        stems[k] = y
        peaks.append(float(np.max(np.abs(y))))
    if not stems:
        raise ValueError("编曲没有产出任何声部")
    # 单条轨不削波即可；但几条叠起来要给混音留余量，否则推子一推就爆
    for k in list(stems):
        pk = float(np.max(np.abs(stems[k]))) or 1.0
        if pk > 0.98:
            stems[k] *= 0.98 / pk
    mix = np.zeros_like(next(iter(stems.values())))
    for y in stems.values():
        mix += y
    mixpk = float(np.max(np.abs(mix))) or 1.0
    if mixpk > 0.9:
        k = 0.9 / mixpk
        for key in list(stems):
            stems[key] *= k
        mix = mix * k
    secs = an.get("sections") or []
    total = mix.shape[0]
    start = int(round(max(0.0, float(an.get("beatOffset") or 0.0)) * sr))
    meta = _meta(an, p, genre, level_db, chorus_db, start, total, sr, len(secs), mix)
    meta["stems"] = list(stems.keys())
    return stems, _timeline_meta(meta)


# ============================================================ 逐小节对齐版
# 旧版做法：渲染一个 4/8 小节 loop，然后等长复制到结尾。
# 两个致命问题：
#   ① 和弦只用"循环槽位和弦"，副歌换和弦、桥段转调它一点都不知道；
#   ② 平铺靠"小节长度 × 小节数"，只要 BPM 估偏 0.05，几十秒后鼓点就整拍跑掉。
# 下面这版改成：按分析出来的**真实拍点**切小节（每小节长度可能不等），
# 每一小节用自己的和弦、自己的段落强度单独渲染，再按当小节的真实起点落进去。
# 这样鼓点永远落在原曲的小节线上，和声也跟原曲逐小节走。

_VERSE_THIN = ("arp", "pad", "lead")


def _bar_grid(an: dict, dur: float) -> list[tuple[float, float]]:
    """用真实拍点切小节。返回 [(t0, t1), ...]，长度可能彼此不等。"""
    bt = [float(t) for t in (an.get("beatTimes") or [])]
    fb = an.get("firstBeat")
    fb = float(fb) if fb is not None else float(an.get("beatOffset") or 0.0)
    grid: list[tuple[float, float]] = []
    if len(bt) >= 8:
        i0 = 0
        while i0 < len(bt) and bt[i0] < fb - 1e-3:
            i0 += 1
        k = 0
        while True:
            a = i0 + 4 * k
            if a >= len(bt) or bt[a] >= dur - 0.15:
                break
            t0 = bt[a]
            b = a + 4
            t1 = bt[b] if b < len(bt) else dur
            t1 = min(t1, dur)
            if t1 - t0 < 0.3:                       # 尾巴不够一小节，丢掉
                break
            grid.append((t0, t1))
            k += 1
    if len(grid) < 2:                               # 没有拍点就退回等长网格
        bar = float(an.get("barSeconds") or 2.0) or 2.0
        t = fb
        grid = []
        while t < dur - 0.3:
            grid.append((t, min(dur, t + bar)))
            t += bar
    return grid


def _bar_chords(an: dict, n_bars: int) -> list[str]:
    cb = [str(x) for x in (an.get("chordsPerBar") or []) if x]
    loop = [str(x) for x in (an.get("loop") or []) if x] or ["I", "V", "vi", "IV"]
    out = []
    for i in range(n_bars):
        out.append(cb[i] if i < len(cb) else loop[i % len(loop)])
    return out


def _bar_levels(an: dict, n_bars: int) -> list[str]:
    lv = ["A"] * n_bars
    for s in an.get("sections") or []:
        try:
            a = int(s.get("startBar") or 0)
            b = int(s.get("endBar") or 0)
        except Exception:
            continue
        for i in range(max(0, a), min(n_bars, b)):
            lv[i] = str(s.get("level") or "A")
    return lv


def _parts_for_level(level: str, p: dict) -> dict:
    """主歌减配（去掉琶音/铺底/旋律，避免整首一直在响），副歌按用户选择全上。"""
    if level == "B":
        return dict(p)
    q = dict(p)
    for k in _VERSE_THIN:
        q[k] = False
    if not any(q.get(k) for k in ("drums", "bass", "chords")):
        return dict(p)                              # 用户只选了轻薄声部，尊重原选择
    return q


def _gain_curve(total: int, start: int, grid: list, levels: list, level_db: float,
                chorus_db: float, sr: int) -> np.ndarray:
    base = 10.0 ** (level_db / 20.0)
    g = np.full(total, base, dtype=np.float32)
    ramp = max(2, int(0.12 * sr))
    cur = base
    for i, (t0, _t1) in enumerate(grid):
        tgt = base * (10.0 ** (chorus_db / 20.0) if levels[i] == "B" else 1.0)
        a = max(0, min(total, start + int(round(t0 * sr))))
        if a - ramp >= 0:
            g[a - ramp:a] = np.linspace(cur, tgt, ramp, dtype=np.float32)
        g[a:] = tgt
        cur = tgt
    return g


def build_stems_aligned(an: dict, genre: str = "pop", parts: dict | None = None,
                        level_db: float = -10.0, chorus_db: float = 1.5,
                        fade_out: float = 2.5, humanize: float = 0.35,
                        timbres: dict | None = None, sparse: bool = False,
                        sr: int = PROJECT_SR) -> tuple[dict[str, np.ndarray], dict]:
    """逐小节对齐版分轨。每小节用自己的和弦 + 真实小节长度渲染，鼓点落在原曲小节线上。

    sparse=True 是"点缀/加花"模式：不铺满，只在每 4 小节末和副歌奇数小节的后半段塞一小句
    短乐句（琶音/旋律），其余全留白——给已经很满的成品歌加层次用。
    """
    p = dict(DEFAULT_PARTS)
    if parts:
        p.update({k: bool(v) for k, v in parts.items()})
    on = [k for k, v in p.items() if v]
    if not on:
        raise ValueError("至少要选一个声部")
    dur = float(an.get("duration") or 0.0)
    if dur <= 0:
        raise ValueError("分析结果里没有时长")
    grid = _bar_grid(an, dur)
    if len(grid) < 1:
        raise ValueError("没有测到小节网格")
    total = int(round(dur * sr))
    start = int(round(grid[0][0] * sr))
    out = {k: np.zeros((total, 2), dtype=np.float32) for k in on}
    romans = _bar_chords(an, len(grid))
    levels = _bar_levels(an, len(grid))
    tb = timbres or {}
    groove = an.get("groove") if isinstance(an.get("groove"), dict) else None
    cache: dict = {}
    n_bars = len(grid)
    ornaments = 0
    for i, (t0, t1) in enumerate(grid):
        barsec = max(0.3, t1 - t0)
        if sparse:
            # 只在少数小节加一句，别跟原曲抢
            pr = {k: False for k in p}
            hit_this = (i % 4 == 2) or (levels[i] == "B" and i % 2 == 1)
            if hit_this:
                pr["arp"] = True if "arp" in p else False
                pr["lead"] = bool(p.get("lead"))
                if not (pr["arp"] or pr["lead"]):
                    pr["arp"] = True
                ornaments += 1
        else:
            pr = _parts_for_level(levels[i], p)
        thin = (not sparse) and levels[i] != "B"
        crash = (not sparse) and i > 0 and levels[i] == "B" and levels[i - 1] != "B"
        fill = (not sparse) and (((i + 1 < n_bars) and levels[i + 1] != levels[i]) or i % 8 == 7)
        use_on = [k for k in on if pr.get(k)]
        if not use_on:
            continue
        # 整首用同一个整数速度渲染（各小节实际长度差个几毫秒无所谓——落点是按真实拍点算的，
        # 不会累积漂移），这样才能复用渲染结果，不然 145 个小节要渲染 145 次
        bpm_q = max(40.0, min(220.0, float(round(float(an.get("bpm") or 120.0)))))
        key = (romans[i], bpm_q, tuple(sorted((k, bool(pr.get(k))) for k in p)),
               tuple(sorted((str(a), str(b)) for a, b in tb.items())), round(humanize, 2),
               bool(crash), bool(fill), bool(thin))
        got = cache.get(key)
        if got is None:
            only = {k: bool(pr.get(k)) for k in p}
            try:
                res = arranger.arrange(
                    bpm_q, str(an["key"]), str(an["scale"]), genre, 1, romans[i], only,
                    use_samples=True, humanize=humanize, use_instruments=True,
                    chords_inst=str(tb.get("chords") or "auto"),
                    lead_inst=str(tb.get("lead") or "auto"),
                    pad_inst=str(tb.get("pad") or "auto"),
                    bass_inst=str(tb.get("bass") or "auto"),
                    groove=groove, crash=crash, fill=fill, thin=thin)
                got = dict(res["tracks"])
            except ValueError:
                got = {}
            cache[key] = got
        a = int(round(t0 * sr))
        if a >= total:
            break
        for k in use_on:
            y = got.get(k)
            if y is None:
                continue
            y = np.asarray(y, dtype=np.float32)
            if y.ndim == 1:
                y = np.repeat(y[:, None], 2, axis=1)
            L = min(y.shape[0], total - a)
            if sparse:
                # 只留小节后 45%，前面全留白，避免"又变成一条长音"
                cut = int(L * 0.55)
                L -= cut
                if L > 64:
                    y = y[cut:]
                    m = min(int(0.02 * sr), L)
                    y[:m] *= np.linspace(0.0, 1.0, m, dtype=np.float32)[:, None]
                else:
                    continue
            if L > 0:
                out[k][a:a + L] += y[:L]           # 尾巴自然溢到下一小节，不做硬切
    stems = {k: v for k, v in out.items() if float(np.max(np.abs(v))) > 1e-6}
    if not stems:
        raise ValueError("编曲没有产出任何声部")
    g = _gain_curve(total, start, grid, levels, level_db, chorus_db, sr)
    for k in list(stems):
        stems[k] *= g[:, None]
    fo = int(min(total, max(0.2, fade_out) * sr))
    fi = int(0.05 * sr)
    for k in list(stems):
        if fo > 0:
            stems[k][-fo:] *= (np.linspace(1.0, 0.0, fo, dtype=np.float32) ** 1.2)[:, None]
        s0 = max(0, start)
        if s0 + fi < total:
            stems[k][s0:s0 + fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
        pk = float(np.max(np.abs(stems[k]))) or 1.0
        if pk > 0.98:
            stems[k] *= 0.98 / pk
    mix = np.zeros((total, 2), dtype=np.float32)
    for y in stems.values():
        mix += y
    mpk = float(np.max(np.abs(mix))) or 1.0
    if mpk > 0.9:
        kf = 0.9 / mpk
        for k in list(stems):
            stems[k] *= kf
        mix *= kf
    meta = _meta(an, p, genre, level_db, chorus_db, start, total, sr,
                 len(an.get("sections") or []), mix)
    meta["stems"] = list(stems.keys())
    meta["align"] = True
    meta["barCount"] = len(grid)
    meta["barLenMin"] = round(min(t1 - t0 for t0, t1 in grid), 3)
    meta["barLenMax"] = round(max(t1 - t0 for t0, t1 in grid), 3)
    meta["chordChanges"] = sum(1 for i in range(1, len(romans)) if romans[i] != romans[i - 1])
    meta["sparse"] = bool(sparse)
    meta["ornaments"] = int(ornaments)
    meta["fills"] = sum(1 for i in range(len(grid))
                        if ((i + 1 < len(grid) and levels[i + 1] != levels[i]) or i % 8 == 7))
    return stems, _timeline_meta(meta)
