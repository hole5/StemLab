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
    "groove": "跟原曲节奏指纹（鼓点在哪就在哪落）",
    "none": "不加伴奏",
    "arp8": "八分琶音（根-三-五-八上下行）",
    "broken": "四分分解（根 三 五 八 各一拍）",
    "stab": "切分砸和弦（1、3 拍 + 反拍）",
    "offbeat": "反拍和弦（每拍后半）",
    "pad": "长音铺底（每小节一个和弦）",
}


def energy_plan(an: dict) -> dict:
    """把原曲的段落与响度变成一张**编曲能量表**（逐小节 0~1），给各层做"进/退"用。

    这是让配乐有"高低起伏、高潮感"的关键：编曲不能全曲一个密度通到底，
    得跟着原曲的能量走——主歌收着、副歌铺满、段落收尾加一道过门（fill），
    前奏/尾奏低能量区不进场（留呼吸）。

    返回：
      e       逐小节能量 0~1（段内按 rmsDb 归一 + 段等级补偿）
      level   逐小节 "A"(主歌级) / "B"(副歌级)
      seg     逐小节所属段落序号
      start   是否段落第一小节
      end     是否段落最后一小节
      intro   是否属于开头低能量段（前奏）
      outro   是否属于结尾低能量段（尾奏）
    """
    g = _bars_grid(an)
    n = int(g["n"])
    secs = [s for s in (an.get("sections") or []) if isinstance(s, dict)]
    if not secs:
        return {"e": [0.55] * n, "level": ["A"] * n, "seg": [0] * n,
                "start": [i == 0 for i in range(n)],
                "end": [i == n - 1 for i in range(n)],
                "intro": [False] * n, "outro": [False] * n, "starts": g["starts"]}
    dbs = [float(s.get("rmsDb") or 0.0) for s in secs]
    lo, hi = min(dbs), max(dbs)
    span = max(1.0, hi - lo)
    e = [0.55] * n
    level = ["A"] * n
    seg = [0] * n
    start = [False] * n
    end = [False] * n
    for si, s in enumerate(secs):
        b0 = max(0, int(s.get("startBar") or 0))
        b1 = min(n - 1, int(s.get("endBar") or (b0 + 1)) - 1)
        lv = str(s.get("level") or "A").upper()[:1] or "A"
        # 段落等级本身也参与能量（副歌即使 rms 没高出多少也要更满）
        lvl_boost = 0.22 if lv == "B" else 0.0
        base = (float(s.get("rmsDb") or lo) - lo) / span
        for b in range(b0, b1 + 1):
            # 段内做一点前松后紧，句子更有推进感
            pos = (b - b0) / max(1, (b1 - b0))
            e[b] = max(0.0, min(1.0, 0.35 * base + 0.45 + lvl_boost + 0.12 * pos))
            level[b] = lv
            seg[b] = si
            start[b] = (b == b0)
            end[b] = (b == b1)
    intro = [False] * n
    outro = [False] * n
    # 前奏/尾奏：只有"短段 + 明显更轻"才算。长段（比如 52 小节的开头主歌）不能整段哑掉。
    avg = float(np.mean(e)) if e else 0.55
    short = max(4, int(round(0.12 * n)))
    b0 = max(0, int(secs[0].get("startBar") or 0))
    b1 = min(n - 1, int(secs[0].get("endBar") or 1) - 1)
    if 2 <= (b1 - b0 + 1) <= short and all(e[b] < avg - 0.06 for b in range(b0, b1 + 1)):
        for b in range(b0, b1 + 1):
            intro[b] = True
    b0 = max(0, int(secs[-1].get("startBar") or 0))
    b1 = min(n - 1, int(secs[-1].get("endBar") or n) - 1)
    if 2 <= (b1 - b0 + 1) <= short and all(e[b] < avg - 0.06 for b in range(b0, b1 + 1)):
        for b in range(b0, b1 + 1):
            outro[b] = True
    return {"e": e, "level": level, "seg": seg, "start": start,
            "end": end, "intro": intro, "outro": outro, "starts": g["starts"]}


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


def _groove_weights(an: dict) -> list[float] | None:
    """原曲每小节 16 格的节奏权重（0–1）。trust=False 或长度不对就当没有。"""
    g = an.get("groove") or {}
    arr = g.get("all") or []
    if len(arr) < 16 or not g.get("trust"):
        return None
    return [max(0.0, float(x)) for x in arr[:16]]


def _section_of(an: dict, nbars: int) -> list[str]:
    """每小节属于哪个段落（"A" 主歌 / "B" 副歌）。"""
    secs = an.get("sections") or []
    out = ["A"] * max(1, nbars)
    for s in secs:
        try:
            a, b, lv = int(s.get("startBar") or 0), int(s.get("endBar") or 0), str(s.get("level") or "A")
        except Exception:
            continue
        for i in range(max(0, a), min(len(out), b)):
            out[i] = lv
    return out


def comp_notes(an: dict, key: str | None, scale: str | None, pattern: str = "groove",
               base: int = 48, level_lift: int = 0, humanize: float = 0.012,
               seed: int = 7, plan: dict | None = None) -> list[dict]:
    """按原曲**逐小节和弦 + 真实节奏指纹**生成伴奏音符表。

    pattern="groove"（默认）时不再是"每小节固定八分琶音"，而是：
    - 取原曲该小节 16 格权重最高的一批格子当作落点（鼓在哪响就在哪响）；
    - 主歌自动稀疏（最多 4 个落点、电平压低），副歌加密（最多 7 个）；
    - 时值连接到下一个落点（留 20 ms 气口），不再是一颗颗断开的单音；
    - 力度跟着格子权重与拍位重音走，最后加 ±12 ms 微时序抖动（人弹的手感）。
    """
    pat = str(pattern or "none")
    if pat == "none":
        return []
    chords = [str(c) for c in (an.get("chordsPerBar") or an.get("chords") or [])]
    if not chords:
        return []
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(chords), nbars, len(starts))
    if n <= 0:
        return []
    levels = _section_of(an, n)
    w = _groove_weights(an)
    rng = np.random.default_rng(int(seed) + 17)
    out: list[dict] = []

    def put(t0, t1, midi, vel, slot=None):
        # 微演奏细节：正拍略"抢"、反拍略"拖"，中间拍位随机，像人手上的松紧
        swing = 0.0
        if slot is not None:
            if slot % 4 == 0:
                swing = -0.006
            elif slot % 4 == 2:
                swing = 0.012
        jt = (float(rng.normal(0.0, humanize)) if humanize > 0 else 0.0) + swing
        out.append({"t0": round(max(0.0, t0 + jt), 3),
                    "t1": round(max(t0 + 0.09, t1 + jt), 3),
                    "midi": float(midi),
                    "vel": int(max(52, min(120, vel + level_lift)))})

    for b in range(n):
        t0 = float(starts[b])
        bar_len = max(bar_sec * 0.6, (float(starts[b + 1]) - t0) if b + 1 < len(starts) else bar_sec)
        step = bar_len / 16.0
        lv = levels[b] if b < len(levels) else "A"
        tones = chord_tones(chords[b], key, scale, base=base)
        r, th, fi = tones[0], tones[1], tones[2]
        octv = r + 12
        if pat == "groove" and w:
            if plan and (plan["intro"][b] or plan["outro"][b]):
                continue                                        # 前奏/尾奏低能量区留呼吸，伴奏不进场
            en = plan["e"][b] if plan else (0.55 if lv == "A" else 0.85)
            # 1) 落点数量跟能量走：收的地方 3 个、满的地方 6~7 个（同一个鼓点按原曲响）
            want = int(max(2, min(7, round(2 + 5.0 * en)))) if lv == "B" else int(max(2, min(5, round(1 + 4.0 * en))))
            idx = sorted(range(16), key=lambda i: -w[i])
            slots = sorted(set(idx[:want] + [0]))               # 小节头一定要有
            # 2) 去重相邻过密的落点（避免机关枪）
            keep = []
            for s in slots:
                if keep and s - keep[-1] < 2:
                    continue
                keep.append(s)
            # 3) 上下行琶音，每小节反向一次，听感不机械
            seq = [r, th, fi, octv, fi, th] if b % 2 == 0 else [octv, fi, th, r, th, fi]
            gain = 0.60 + 0.50 * en                             # 力度随能量（收/放，跨度约 6 dB）
            arc = (0.93, 1.02, 1.07, 0.96)[b % 4]               # 四小节乐句力度弧线（人弹的呼吸）
            for j, s in enumerate(keep):
                nxt = keep[j + 1] if j + 1 < len(keep) else 16
                accent = 1.15 if s in (0, 8) else (1.0 if w[s] > 0.7 else 0.86)
                vel = int((82 if lv == "A" else 92) * accent * gain * arc + 12 * w[s])
                put(t0 + s * step, t0 + nxt * step - 0.02, seq[j % len(seq)], vel, slot=s)
            # 4) 段落收尾过门（fill）：最后一小节最后半拍走一个上行四连音，接下一段
            if plan and plan["end"][b] and b < n - 1 and en > 0.35:
                run = [th, fi, octv, octv + 2]
                for k, m in enumerate(run):
                    st = t0 + (12 + k) * step
                    put(st, t0 + (13 + k) * step - 0.01, m, int(96 + 6 * k), slot=12 + k)
        elif pat == "arp8":
            seq = [r, th, fi, octv, fi, th, r, th]
            for k, m in enumerate(seq):
                put(t0 + k * 2 * step, t0 + (k + 1) * 2 * step - 0.02, m, 92 if k in (0, 4) else 80)
        elif pat == "broken":
            for k, m in enumerate([r, th, fi, octv]):
                put(t0 + k * 4 * step, t0 + (k + 1) * 4 * step - 0.02, m, 92 if k == 0 else 82)
        elif pat == "stab":
            for slot in (0, 6, 8, 14):
                for m in (r, th, fi):
                    put(t0 + slot * step, t0 + slot * step + 3 * step, m, 100 if slot in (0, 8) else 86)
        elif pat == "offbeat":
            for slot in (2, 6, 10, 14):
                for m in (r, th, fi):
                    put(t0 + slot * step, t0 + slot * step + 3 * step, m, 90)
        elif pat == "pad":
            for m in (r, th, fi, octv):
                put(t0, t0 + bar_len - 0.02, m, 74)
    return out


def bass_notes(an: dict, key: str | None, scale: str | None, base: int = 33,
               style: str = "hold", humanize: float = 0.01, seed: int = 11,
               plan: dict | None = None) -> list[dict]:
    """低音线：每小节一个持续根音（不是断开的单音），乐句末加一个五度推进。"""
    chords = [str(c) for c in (an.get("chordsPerBar") or an.get("chords") or [])]
    if not chords:
        return []
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(chords), nbars, len(starts))
    rng = np.random.default_rng(int(seed))
    out: list[dict] = []
    for b in range(n):
        t0 = float(starts[b])
        bar_len = max(bar_sec * 0.6, (float(starts[b + 1]) - t0) if b + 1 < len(starts) else bar_sec)
        tones = chord_tones(chords[b], key, scale, base=base)
        root = tones[0]
        en = plan["e"][b] if plan else 0.6
        if plan and (plan["intro"][b] or plan["outro"][b]):
            continue                                        # 前奏/尾奏：低音不进场，留白
        hot = bool(plan and plan["level"][b] == "B") or en > 0.8
        if hot:
            # 副歌/高能量段：八分弹跳（根-八度-根-五度），贝斯真正在"推"着走
            pat = [root, root + 12, root, root + 7]
            for k, m in enumerate(pat):
                d = bar_len / 4.0
                out.append({"t0": round(t0 + k * d, 3),
                            "t1": round(t0 + (k + 1) * d - 0.03, 3),
                            "midi": float(m), "vel": int(84 + (10 if k % 2 == 0 else 0) + 14 * en)})
        else:
            out.append({"t0": round(t0, 3), "t1": round(t0 + bar_len * 0.92, 3),
                        "midi": float(root), "vel": int(76 + 14 * en)})
            if style == "root5" and b % 4 == 3:             # 乐句末：最后一个四分给五度
                fifth = tones[2] if tones[2] - root <= 8 else tones[2] - 12
                out.append({"t0": round(t0 + bar_len * 0.75, 3),
                            "t1": round(t0 + bar_len * 0.95, 3),
                            "midi": float(fifth), "vel": 82})
    return out


def sustain_notes(an: dict, key: str | None, scale: str | None, base: int = 55,
                  per_bars: int = 1, overlap: float = 0.04, humanize: float = 0.008,
                  seed: int = 13, plan: dict | None = None) -> list[dict]:
    """和弦垫：每个和弦**持续一整小节**（可两小节一换），相邻重叠几十毫秒，连着不断。"""
    chords = [str(c) for c in (an.get("chordsPerBar") or an.get("chords") or [])]
    if not chords:
        return []
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(chords), nbars, len(starts))
    rng = np.random.default_rng(int(seed))
    out: list[dict] = []
    b = 0
    while b < n:
        end_b = min(n, b + max(1, int(per_bars)))
        t0 = float(starts[b])
        t1 = float(starts[end_b]) if end_b < len(starts) else t0 + bar_sec * (end_b - b)
        tones = chord_tones(chords[b], key, scale, base=base)
        en = plan["e"][b] if plan else 0.6
        thin = bool(plan and (plan["intro"][b] or plan["outro"][b]))
        hot = bool(plan and plan["level"][b] == "B") and not thin
        notes_b = tones[:2] if thin else tones                      # 前奏/尾奏只留根音+三音，留出空气
        if hot:
            notes_b = notes_b + [m + 12 for m in tones[:2]]         # 副歌叠一个高八度，铺满不闷
        for m in notes_b:
            jt = float(rng.normal(0.0, humanize)) if humanize > 0 else 0.0
            vel = 52 if thin else int(54 + 30 * en)
            out.append({"t0": round(t0 + jt, 3), "t1": round(t1 + overlap, 3),
                        "midi": float(m), "vel": int(max(48, min(96, vel)))})
        b = end_b
    return out


def drum_notes(an: dict, plan: dict | None = None, humanize: float = 0.008,
               seed: int = 31) -> list[dict]:
    """鼓组轨：直接吃原曲的**逐小节鼓点指纹**（kick/snare/hat 三路 16 格权重）。

    编曲的"高潮感"多半是鼓给的，所以鼓自己也要有段落：
    - 底鼓、军鼓按原曲权重落点（鼓在哪响就在哪响），副歌补正拍底鼓；
    - 踩镲：主歌四分/八分，副歌十六分并且强弱交替，段尾换开镲；
    - **爆点**：每个副歌第一小节砸一记吊镲（crash 49）；
    - **过门 fill**：段落最后一小节最后一拍，按 小嗵→中嗵→落地嗵 下行收，
      副歌还要多一拍军鼓加花；
    - 前奏/尾奏只留踩镲与轻底鼓（留白），尾奏鼓逐小节变轻。
    GM 键位：36 底鼓 / 38 军鼓 / 40 边击 / 41 落地嗵 / 42 闭镲 / 44 踩镲 / 46 开镲 /
             48 中嗵 / 49 吊镲 / 51 叮叮镲
    """
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(starts), int(nbars or len(starts)))
    if n <= 0:
        return []
    grv = an.get("groove") if isinstance(an.get("groove"), dict) else {}
    kick = list(grv.get("kick") or [])[:16]
    snare = list(grv.get("snare") or [])[:16]
    hat = list(grv.get("hat") or [])[:16]
    trust = bool(grv.get("trust"))
    if not (kick or snare or hat):
        kick = [1.0 if i in (0, 8, 11) else 0.0 for i in range(16)]
        snare = [1.0 if i in (4, 12) else 0.0 for i in range(16)]
        hat = [0.8 if i % 2 == 0 else 0.3 for i in range(16)]
    rng = np.random.default_rng(int(seed))
    out: list[dict] = []

    def put(t, key, vel, dur=0.18, swing=0.0):
        jt = float(rng.normal(0.0, humanize)) if humanize > 0 else 0.0
        out.append({"t0": round(max(0.0, t + swing + jt), 3),
                    "t1": round(max(0.05, t + swing + jt + dur), 3),
                    "midi": float(key), "vel": int(max(18, min(126, vel)))})

    # 最后一个副歌段的小节区间（用来做"最后一遍加花"）
    last_chorus = None
    if plan:
        bs = [b for b in range(n) if plan["level"][b] == "B"]
        if bs:
            e_last = max(bs, key=lambda b: plan["e"][b])
            b0 = e_last
            while b0 - 1 >= 0 and plan["level"][b0 - 1] == "B":
                b0 -= 1
            b1 = e_last
            while b1 + 1 < n and plan["level"][b1 + 1] == "B":
                b1 += 1
            last_chorus = (b0, b1)

    for b in range(n):
        t0 = float(starts[b])
        bar_len = max(bar_sec * 0.6, (float(starts[b + 1]) - t0) if b + 1 < len(starts) else bar_sec)
        step = bar_len / 16.0
        en = plan["e"][b] if plan else 0.6
        hot = bool(plan and plan["level"][b] == "B")
        thin = bool(plan and (plan["intro"][b] or plan["outro"][b]))
        if trust:
            kicks = [s for s in range(16) if kick[s] >= 0.45]
            snares = [s for s in range(16) if snare[s] >= 0.5]
            hats = [s for s in range(16) if hat[s] >= 0.30]
        else:
            kicks = [0, 8, 11]
            snares = [4, 12]
            hats = [s for s in range(0, 16, 2)]
        if thin:
            # 前奏/尾奏：只留轻踩镲 + 一小节一记底鼓，给后面留空间
            put(t0, 36, int(58 + 10 * en), 0.3)
            for s in range(0, 16, 4):
                put(t0 + s * step, 42, int(48 + 14 * en), 0.09)
            continue
        # 底鼓
        ks = sorted(set(kicks[:4] if hot else kicks[:3] + [0]))
        for s in ks:
            accent = 1.12 if s in (0, 8) else 1.0
            put(t0 + s * step, 36, int((96 if hot else 86) * accent * (0.85 + 0.3 * en)), 0.22)
        if hot and 8 not in ks:
            put(t0 + 8 * step, 36, int(100 + 8 * en), 0.22)
        # 军鼓
        for s in snares[:3]:
            put(t0 + s * step, 38, int((100 if hot else 92) * (0.85 + 0.28 * en)), 0.16)
        if hot:                                         # 副歌军鼓加幽灵音
            for s in (snares[0] + 3 if snares else 7, 15):
                if 0 <= s < 16:
                    put(t0 + s * step, 38, int(58 + 12 * en), 0.1)
        # 踩镲
        if hot:
            for s in range(16):
                if s % 2 == 0:
                    put(t0 + s * step, 42, int((74 + 14 * en) * (1.08 if s % 4 == 0 else 0.9)), 0.08)
                elif hat and hat[s] > 0.5:
                    put(t0 + s * step, 42, int(52 + 14 * en), 0.06, swing=0.008)
            if b % 4 == 3:
                put(t0 + 14 * step, 46, int(86 + 10 * en), 0.34)      # 段内四小节换开镲
        else:
            for s in hats[:6]:
                put(t0 + s * step, 42, int((62 + 16 * en) * (1.06 if s % 4 == 0 else 0.9)), 0.08)
        # 爆点：副歌第一小节砸吊镲
        if plan and plan["start"][b] and hot:
            put(t0, 49, 118, 1.2, swing=-0.006)
        elif plan and plan["start"][b] and plan["e"][b] > 0.8:
            put(t0, 51, 96, 0.6)
        # 过门 fill：段落最后一小节
        if plan and plan["end"][b] and not thin:
            toms = [48, 45, 41]
            n_fill = 4 + (2 if hot else 0)
            for k in range(n_fill):
                s = 16 - n_fill + k
                put(t0 + s * step, toms[min(len(toms) - 1, k * len(toms) // max(1, n_fill))],
                    int(96 + 6 * k), 0.12)
            if hot:
                put(t0 + 15 * step, 38, 106, 0.1)
        # 最后一遍副歌：末尾两拍再来一串军鼓+嗵鼓加花
        if last_chorus and plan["end"][b] and last_chorus[0] <= b <= last_chorus[1]:
            seq = [(38, 100), (45, 104), (48, 108), (41, 112), (38, 116), (49, 120)]
            for k, (key, vel) in enumerate(seq):
                s = 8 + k
                put(t0 + s * step, key, vel, 0.13)
    return out


def _diatonic_step(midi: int, pcs: list[int], steps: int) -> int:
    """按调内音级走 steps 步（正=上行，负=下行），返回最近的调内音。"""
    m = int(round(midi))
    s = 0
    guard = 0
    while s < abs(steps) and guard < 48:
        m += 1 if steps > 0 else -1
        if (m % 12) in pcs:
            s += 1
        guard += 1
    while (m % 12) not in pcs:
        m += 1 if steps > 0 else -1
    return m


def counter_notes(lead: list[dict], an: dict, key: str | None, scale: str | None,
                  base: int = 57, max_slots: int = 3, humanize: float = 0.012,
                  seed: int = 23, plan: dict | None = None) -> list[dict]:
    """对位副旋律：另一件乐器**在主旋律没起音的地方接话**。

    人工编曲不会让俩乐器从头到尾齐奏，第二件乐器要挑空位说话：
    - 按原曲鼓点权重找可以落子的 1/16 拍位，跳过主旋律正在起音的拍位（不撞句头）；
    - 主歌每小节最多 1~2 个落点、副歌 3 个，彼此至少隔 3 个拍位（不机关枪）；
    - 音高在调内音阶上做**拱形级进**（先上行后下行），句尾归到本小节和弦音；
    - 时值连到下一个落点（legato 留 20 ms 气口），力度比主旋律轻，站到伴奏一侧。
    """
    pcs = _scale_pcs(key, scale)
    chords = [str(c) for c in (an.get("chordsPerBar") or an.get("chords") or [])]
    if not pcs or not chords:
        return []
    g = _bars_grid(an)
    starts, bar_sec, nbars = g["starts"], g["barSec"], g["n"]
    n = min(len(chords), nbars, len(starts))
    if n <= 0:
        return []
    levels = _section_of(an, n)
    w = _groove_weights(an)
    onsets = sorted(float(x["t0"]) for x in lead if x.get("midi") is not None)
    rng = np.random.default_rng(int(seed))
    out: list[dict] = []
    prev = int(base)
    prev_up = True
    for b in range(n):
        t0 = float(starts[b])
        bar_len = max(bar_sec * 0.6, (float(starts[b + 1]) - t0) if b + 1 < len(starts) else bar_sec)
        step = bar_len / 16.0
        lv = levels[b] if b < len(levels) else "A"
        if plan and plan["outro"][b]:
            continue                                            # 尾奏：对位退出，只留主旋律收尾
        en = plan["e"][b] if plan else (0.55 if lv == "A" else 0.85)
        want = int(min(max_slots, max(2, round(1.4 + 2.0 * en))))
        reg = 12 if (en > 0.88 and b < n - 1) else 0            # 高能量段把对位移到高八度，顶上去
        base_b = base + reg
        tones = chord_tones(chords[b], key, scale, base=base)
        pool = sorted({int(t + 12 * o) for t in tones for o in (-1, 0, 1)
                       if base_b - 7 <= int(t + 12 * o) <= base_b + 12})
        lo, hi = base_b - 7, base_b + 12
        # 候选拍位：鼓点权重高的格子，且主旋律在这一拍没有起音
        cand = []
        for s in range(16):
            ts = t0 + s * step
            if any(abs(o - ts) < step * 0.55 for o in onsets):
                continue
            if s == 0 and b == 0:
                continue
            cand.append((-(w[s] if w else 0.5), s))
        cand.sort()
        slots: list[int] = []
        for _wt, s in cand:
            if len(slots) >= want:
                break
            if all(abs(s - q) >= 3 for q in slots):
                slots.append(s)
        slots.sort()
        if not slots:
            continue
        cnt = len(slots)
        if b == 0:
            up = True
        else:
            # 乐句方向：大多少节反向一次，偶尔连着同向（人写旋律不是交替开关）
            up = (not prev_up) if rng.random() < 0.72 else prev_up
        prev_up = up
        mag = 2 if rng.random() < 0.3 else 1
        start = min(pool, key=lambda t: abs(t - prev))
        if start == prev:                                   # 别原地重复，先级进一格
            start = _diatonic_step(start, pcs, mag if up else -mag)
        cur = int(max(lo, min(hi, start)))
        for k, s in enumerate(slots):
            last = (k == cnt - 1)
            if cnt == 1:
                # 一小节只说一句话时，级进离开上一句，不要每小节一个同音
                cur = int(max(lo, min(hi, _diatonic_step(cur, pcs, mag if up else -mag))))
            elif last and (b % 4 == 3):
                cur = int(round(min(pool, key=lambda t: abs(t - cur))))     # 四小节乐句尾才归到和弦音
            elif last:
                cur = int(max(lo, min(hi, _diatonic_step(cur, pcs, mag if up else -mag))))
            else:
                # 前半句上行 / 后半句下行 → 拱形乐句
                dirn = (mag if k < cnt / 2.0 else -mag) if up else (-mag if k < cnt / 2.0 else mag)
                cur = _diatonic_step(cur, pcs, dirn)
            cur = int(max(lo, min(hi, cur)))
            t1s = slots[k + 1] if k + 1 < len(slots) else 16
            jt = float(rng.normal(0.0, humanize)) if humanize > 0 else 0.0
            t = t0 + s * step + jt
            out.append({"t0": round(max(0.0, t), 3),
                        "t1": round(max(t + 0.12, t0 + t1s * step - 0.02 + jt), 3),
                        "midi": float(cur),
                        "vel": int(56 + 18 * en) - (4 if last else 0)})
            prev = cur
    return out

def render(notes: list[dict], inst_id: str, octave: int = 0, level: float = 0.7,
           humanize: float = 0.25, pan: float = 0.0, tail_sec: float = 1.2,
           seed: int = 20261227, sr: int = SR, shift: int | None = None,
           anchor: float | None = None, env: dict | None = None) -> np.ndarray | None:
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
    if env and env.get("starts"):
        # 段落增益曲线：主歌收、副歌放（逐小节线性插值 + 40 ms 平滑，避免"台阶"）
        st = np.asarray(env["starts"], dtype=np.float64)
        gv = np.asarray(env["gains"], dtype=np.float64)
        tt = np.arange(buf.shape[0], dtype=np.float64) / float(sr)
        if st.size >= 2:
            gains = np.interp(tt, st, gv, left=gv[0], right=gv[-1])
        else:
            gains = np.full_like(tt, float(gv[0]) if gv.size else 1.0)
        w = max(1, int(0.04 * sr))
        kern = np.ones(w, dtype=np.float64) / w
        gains = np.convolve(gains, kern, mode="same")
        buf = (buf * gains[:, None]).astype(np.float32)
    pk = float(np.max(np.abs(buf)))
    if pk > 0.7:
        buf *= 0.7 / pk
    return buf if pk > 1e-6 else None













