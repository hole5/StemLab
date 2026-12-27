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
        f["midi"] = float(np.round(p))       # 收成整半音，不能留半音以下（否则听着是走音）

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


def _scale_set(key: str | None, scale: str | None) -> tuple[int, list[int]] | None:
    """把调名/调式转成 (根音 pitch class, 音级列表)，用于把旋律收进调内。"""
    if not key or not scale:
        return None
    try:
        from .tune import key_pc, scale_steps
        return key_pc(str(key)), scale_steps(str(scale))
    except Exception:
        return None


def musicalize(notes: list[dict], an: dict, key: str | None = None, scale: str | None = None,
               min_note: float = 0.12, phrase_gap: float = 1.6) -> list[dict]:
    """把"逐帧提出来的一串音高"整理成**像人写的一条旋律**：

    1. 起音吸到 1/16 网格（同一格里只留一个音，避免机关枪式重复）；
    2. 音高收到整半音，再收进调内音（差 1 半音以内才动，不破坏旋律走向）；
    3. 大跳（> 9 半音）按八度折返拉近，避免乐器突然窜高一个八度；
    4. 连奏：乐句内每个音延长到下一个音的起音前 20 ms（不再出现"哒…哒…"的断续），
       乐句末收在 1.5 拍内；最短时值 1/8 拍，最长 2 拍；
    5. 力度按乐句弧线走（句中渐强到峰、句末回落），记号式演奏而不是一排平音。
    """
    if not notes:
        return []
    origin, step = _grid(an)
    beat = max(0.12, step * 4.0)
    gap_sec = beat * float(phrase_gap)
    sc = _scale_set(key, scale)

    def _q(t: float) -> float:
        return origin + round((t - origin) / step) * step

    # 1) 网格化起音 + 去重 + 音高归位
    grid_notes: list[dict] = []
    for n in sorted(notes, key=lambda x: float(x["t0"])):
        t0 = _q(float(n["t0"]))
        if t0 < 0:
            t0 = origin
        midi = int(round(float(n["midi"])))
        if sc is not None:
            root, steps = sc
            pc = (midi - root) % 12
            if pc not in steps:                       # 调外音：就近收进调内（±1 半音内）
                for d in (1, -1, 2, -2):
                    if (pc + d) % 12 in steps:
                        midi += d
                        break
        if grid_notes and abs(t0 - grid_notes[-1]["t0"]) < step * 0.5:
            # 同一格里已有音：只留音高更高的那一小段（旋律线通常在最上面）
            if midi > grid_notes[-1]["midi"]:
                grid_notes[-1].update({"midi": midi, "raw": float(n["t1"]) - float(n["t0"])})
            else:
                grid_notes[-1]["raw"] = max(grid_notes[-1]["raw"], float(n["t1"]) - float(n["t0"]))
            continue
        grid_notes.append({"t0": t0, "midi": midi,
                           "raw": max(0.05, float(n["t1"]) - float(n["t0"]))})
    if not grid_notes:
        return []

    # 2) 八度折返：与上一个音差超过 9 半音就按八度拉近
    for i in range(1, len(grid_notes)):
        prev = grid_notes[i - 1]["midi"]
        m = grid_notes[i]["midi"]
        while m - prev > 9:
            m -= 12
        while prev - m > 9:
            m += 12
        grid_notes[i]["midi"] = m

    # 3) 时值：默认到下一个音（连奏），乐句末按原始长度收
    for i, n in enumerate(grid_notes):
        nxt = grid_notes[i + 1] if i + 1 < len(grid_notes) else None
        if nxt is not None and (nxt["t0"] - n["t0"]) <= gap_sec:
            n["t1"] = max(n["t0"] + step, nxt["t0"] - 0.02)      # 连奏：留 20 ms 气口
        else:
            n["t1"] = n["t0"] + min(max(n["raw"], step * 2), beat * 2.0)
        n["t1"] = min(n["t1"], n["t0"] + beat * 2.0)
        if n["t1"] - n["t0"] < max(min_note, step):
            n["t1"] = n["t0"] + max(min_note, step)

    # 4) 力度：按乐句弧线（句中起峰）＋ 音高微调
    phrase_start = 0
    for i in range(len(grid_notes) + 1):
        end = (i == len(grid_notes)) or (i + 1 < len(grid_notes)
                                        and grid_notes[i + 1]["t0"] - grid_notes[i]["t0"] > gap_sec)
        if end and i > phrase_start:
            seg = grid_notes[phrase_start:i + 1]
            k = max(1, len(seg) - 1)
            for j, n in enumerate(seg):
                arc = np.sin(np.pi * (j / k)) if len(seg) > 1 else 0.6
                n["vel"] = int(round(84 + 24 * arc + 1.2 * (n["midi"] - 62)))
                n["vel"] = max(64, min(116, n["vel"]))
            phrase_start = i + 1

    return [{"t0": round(float(n["t0"]), 3), "t1": round(float(n["t1"]), 3),
             "midi": float(n["midi"]), "vel": int(n.get("vel") or 90)} for n in grid_notes]


def _fit_shift(inst, notes: list[dict], octave: int,
               anchor: float | None = None) -> int:
    """把声部移到这件乐器好听的音域里。

    anchor 不为 None（和声声部）时，**以主旋律的绝对音高为参照**，把本声部挪到
    离主旋律最近的八度上——各声部各按自己音域找位置的话，三度下会被塞到低两个
    八度，和声就散了，听起来还是单音。
    """
    lo, hi = inst.keys
    med = float(np.median([n["midi"] for n in notes])) if notes else 60.0
    shift = int(octave) * 12
    if anchor is not None:
        # 先对齐到主旋律附近（±6 半音内），再保证落在乐器音域里
        while med + shift - anchor > 6:
            shift -= 12
        while anchor - (med + shift) > 6:
            shift += 12
        for _ in range(4):
            if med + shift < lo + 2:
                shift += 12
            elif med + shift > hi - 2:
                shift -= 12
            else:
                break
        return shift
    for _ in range(4):
        if med + shift < lo + 3:
            shift += 12
        elif med + shift > hi - 3:
            shift -= 12
        else:
            break
    return shift


def _scale_pcs(key: str | None, scale: str | None) -> list[int] | None:
    sc = _scale_set(key, scale)
    if sc is None:
        return None
    root, steps = sc
    return sorted({(root + s) % 12 for s in steps})


def diatonic_shift(midi: float, key: str | None, scale: str | None, steps: int) -> int:
    """按"调内音级"上下移动 N 级（steps<0 向下），返回整数 midi。

    和声要的是调内三度/五度，不是"减固定半音"——固定半音在自然小调/五声里会出调外音。
    """
    pcs = _scale_pcs(key, scale)
    if not pcs:
        return int(round(midi)) + int(steps) * 2      # 没调性信息就按全音近似
    base = max(-12, min(120, int(round(midi))))
    cands = [m for m in range(base - 30, base + 31) if m % 12 in pcs]
    if not cands:
        return int(round(midi)) + int(steps) * 2
    i = min(range(len(cands)), key=lambda k: abs(cands[k] - midi))
    j = max(0, min(len(cands) - 1, i + int(steps)))
    return int(cands[j])


def voice_notes(notes: list[dict], key: str | None, scale: str | None,
                steps: int) -> list[dict]:
    """把一条旋律整体生成某个和声声部（steps = 调内音级位移，0 = 同度）。"""
    if steps == 0:
        return [dict(n) for n in notes]
    out = []
    for n in notes:
        m = diatonic_shift(n["midi"], key, scale, steps)
        out.append({"t0": n["t0"], "t1": n["t1"], "midi": float(m),
                    "vel": max(60, min(116, int(n.get("vel") or 90) - 6))})
    return out


LAYOUT_VOICES = {
    # 织体 -> [(调内音级位移, 标签, 相对电平 dB)]
    "solo": [(0, "主旋律", 0.0)],
    "third": [(0, "主旋律", 0.0), (-2, "三度下", -3.0)],
    "third5": [(0, "主旋律", 0.0), (-2, "三度下", -3.0), (-4, "五度下", -6.0)],
    "octave": [(0, "主旋律", 0.0), (-7, "低八度", -3.0)],
    "full": [(0, "主旋律", 0.0), (-2, "三度下", -3.0), (-4, "五度下", -6.0),
             (-7, "低八度", -8.0)],
    "top": [(0, "主旋律", 0.0), (2, "三度上", -3.0), (4, "五度上", -6.0)],
}


ROMAN_DEG = {"i": 0, "ii": 1, "iii": 2, "iv": 3, "v": 4, "vi": 5, "vii": 6, "vii°": 6}
COMP_PATTERNS = {
    "none": "不加伴奏",
    "arp8": "八分琶音（根-三-五-八上下行）",
    "broken": "四分分解（根 三 五 八 各一拍）",
    "stab": "切分砸和弦（1、3 拍 + 反拍）",
    "offbeat": "反拍和弦（每拍后半）",
    "pad": "长音铺底（每小节一个和弦）",
}


def _bars_grid(an: dict) -> dict:
    """返回 {"starts": [每小节真实起点秒...], "barSec": 中位小节长度, "n": 小节数}。

    伴奏必须落在**真实小节线上**：BPM 四舍五入到 137.81 后按 barSec 硬乘，
    146 小节下来能漂两秒，前奏一过就全错开了。
    """
    bts = [float(t) for t in (an.get("beatTimes") or [])]
    bars = int(an.get("bars") or 0)
    bar_sec = float(an.get("barSeconds") or 0)
    fb = an.get("firstBeat")
    starts: list[float] = []
    if bts and fb:
        i0 = min(range(len(bts)), key=lambda i: abs(bts[i] - float(fb)))
        i = i0
        while i < len(bts):
            starts.append(bts[i])
            i += 4
        diffs = np.diff(np.asarray(starts, dtype=np.float64)) if len(starts) > 2 else np.array([])
        if not bar_sec:
            bar_sec = float(np.median(diffs)) if diffs.size else 60.0 / float(an.get("bpm") or 120.0) * 4.0
        return {"starts": starts, "barSec": bar_sec, "n": bars or len(starts) or 1}
    origin = float(fb or an.get("beatOffset") or 0.0)
    bar_sec = bar_sec or (60.0 / float(an.get("bpm") or 120.0) * 4.0)
    n = max(1, bars or 1)
    return {"starts": [origin + i * bar_sec for i in range(n)], "barSec": bar_sec, "n": n}


def chord_tones(roman: str, key: str | None, scale: str | None,
                base: int = 48) -> list[float]:
    """罗马数字和弦 → 三个音（调内三和弦），以 base 附近的根音为基准。"""
    raw = str(roman or "I").strip().lower().replace("°", "")
    deg = ROMAN_DEG.get(raw, 0)
    sc = _scale_set(key, scale)
    if sc:
        root_pc, steps = sc
        pc = (root_pc + steps[deg % len(steps)]) % 12    # 调内第 deg 级音的绝对音高类
    else:
        pc = (deg * 2) % 12
    root = base + ((pc - (base % 12)) % 12)
    return [float(diatonic_shift(root, key, scale, 0)),
            float(diatonic_shift(root, key, scale, 2)),
            float(diatonic_shift(root, key, scale, 4))]


def comp_notes(an: dict, key: str | None, scale: str | None, pattern: str = "arp8",
               base: int = 48, level_lift: int = 0) -> list[dict]:
    """按原曲**逐小节和弦**生成节奏型伴奏音符表（不加任何随机，纯规则）。"""
    pat = str(pattern or "none")
    if pat == "none":
        return []
    chords = [str(c) for c in (an.get("chordsPerBar") or an.get("chords") or [])]
    if not chords:
        return []
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(chords), nbars) if nbars else len(chords)
    n = min(n, len(starts))
    step = bar_sec / 16.0
    out: list[dict] = []
    for b in range(n):
        tones = chord_tones(chords[b], key, scale, base=base)
        r, th, fi = tones[0], tones[1], tones[2]
        t0 = float(starts[b])
        slots = 16
        if b + 1 < len(starts):                      # 用真实小节长度，不按 BPM 硬乘
            bar_len = max(bar_sec * 0.5, float(starts[b + 1]) - t0)
            step = bar_len / slots
        else:
            bar_len = bar_sec
            step = bar_len / slots
        def put(slot: int, midi: float, dur_slot: float, vel: int):
            out.append({"t0": round(t0 + slot * step, 3),
                        "t1": round(t0 + slot * step + max(0.08, dur_slot * step), 3),
                        "midi": float(midi),
                        "vel": max(56, min(118, vel + level_lift))})
        if pat == "arp8":
            seq = [r, th, fi, r + 12, fi, th, r, th]           # 上下行八分
            for k, m in enumerate(seq):
                put(k * 2, m, 1.55, 92 if k in (0, 4) else 80)
        elif pat == "broken":
            for k, m in enumerate([r, th, fi, r + 12]):
                put(k * 4, m, 3.4, 92 if k == 0 else 82)
        elif pat == "stab":
            for slot in (0, 6, 8, 14):
                for m in (r, th, fi):
                    put(slot, m, 1.2, 100 if slot in (0, 8) else 86)
        elif pat == "offbeat":
            for slot in (2, 6, 10, 14):
                for m in (r, th, fi):
                    put(slot, m, 1.1, 90)
        elif pat == "pad":
            for m in (r, th, fi, r + 12):
                put(0, m, 15.4, 74)
    return out


def render(notes: list[dict], inst_id: str, octave: int = 0, level: float = 0.7,
           humanize: float = 0.25, pan: float = 0.0, tail_sec: float = 1.2,
           seed: int = 20261227, sr: int = SR, shift: int | None = None,
           anchor: float | None = None) -> np.ndarray | None:
    """把音符表用一件乐器渲染成立体声轨（长度覆盖到最后一个音 + tail）。

    shift 不为 None 时用外部给定的八度位移（多声部合成时必须共用同一个，
    否则各声部会各自移八度，和声关系就散了）。
    anchor 给和声声部用：以主旋律的绝对音高为参照就近选八度。
    """
    inst = instruments_mod.get(inst_id)
    if inst is None or not notes:
        return None
    if shift is None:
        shift = _fit_shift(inst, notes, octave, anchor=anchor)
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
