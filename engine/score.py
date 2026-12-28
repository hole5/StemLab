"""五线谱：把一条轨道的音符源（或音频解析出的旋律）排成可点选、可导出的乐谱。

设计要点
--------
- **音符从哪来**：优先用这条轨自己的音符源（`data/midi/<trackId>.json`，MIDI 级编辑得到的那份），
  没有就用它对音频做过的主旋律提取缓存（`data/analysis/mel_<trackId>_*.json`）。
  两个都没有就直接报错并告诉用户先「解析音符」——不在这里偷偷跑几十秒的提取。
- **小节与拍**：一律用该曲分析缓存里的 `firstBeat` / `barSeconds` / `chords` / `sections`，
  不重新猜速度；拍号栏写 4/4（这些歌都是 4/4，分析出来的 bar 也就是 4 拍）。
- **量化**：内部统一 16 格/小节（16 分音符），`grid` 只是吸附精度（8/16/32）。
  起点吸附到网格、时值不足一格补成一格；越过小节线的音拆成「连音」两段。
- **音名拼写**：按调号选升降（F 大调用 Bb 而不是 A#），同小节内重复同音不再重复写临时记号。
- **版面**：按每小节音符密度算小节宽，再装箱成若干行（system）；一行里画谱号、调号、拍号、
  小节线、小节号、和弦标记、段落色带、符干/符尾/连桁/延音线/加线。
- 每个音符组 `<g class="nt" data-i="音符id" data-t="绝对秒">`、每个小节 `<g class="bar" data-bar data-t>`
  带上时间，前端点一下就定位；SVG 里自带 `<style>`，单独另存也能看。
"""

from __future__ import annotations

import math

LETTERS = ["C", "D", "E", "F", "G", "A", "B"]
LETTER_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
SHARP_ORDER = ["F", "C", "G", "D", "A", "E", "B"]
FLAT_ORDER = ["B", "E", "A", "D", "G", "C", "F"]

KEY_SIG = {
    "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7,
    "F": -1, "Bb": -2, "Eb": -3, "Ab": -4, "Db": -5, "Gb": -6, "Cb": -7,
    "Am": 0, "Em": 1, "Bm": 2, "F#m": 3, "C#m": 4, "G#m": 5, "D#m": 6,
    "Dm": -1, "Gm": -2, "Cm": -3, "Fm": -4, "Bbm": -5, "Ebm": -6,
}

# 16 分音符为一格，一小节 4/4 = 16 格
TPB = 16
# 时值 → (符号名, 附点, 是否中空符头)
DUR_SYM = {
    16: ("whole", 0, True), 12: ("half", 1, True), 8: ("half", 0, True),
    6: ("quarter", 1, False), 4: ("quarter", 0, False), 3: ("eighth", 1, False),
    2: ("eighth", 0, False), 1: ("16th", 0, False),
}
STEPS = [16, 12, 8, 6, 4, 3, 2, 1]

# 谱号：底线对应的音（高音谱表底线 E4，低音谱表底线 G2）
CLEF_REF = {"treble": ("E", 4), "bass": ("G", 2)}
CLEF_GLYPH = {"treble": "\U0001D11E", "bass": "\U0001D122"}  # 𝄞 𝄢
SHARP_GLYPH, FLAT_GLYPH, NAT_GLYPH = "\u266F", "\u266D", "\u266E"

# 调号里各个临时记号画在哪一级（按谱号给「字母+八度」）
SHARP_POS = {
    "treble": [("F", 5), ("C", 5), ("G", 5), ("D", 5), ("A", 4), ("E", 5), ("B", 4)],
    "bass": [("F", 3), ("C", 3), ("G", 3), ("D", 3), ("A", 2), ("E", 3), ("B", 2)],
}
FLAT_POS = {
    "treble": [("B", 4), ("E", 5), ("A", 4), ("D", 5), ("G", 4), ("C", 5), ("F", 4)],
    "bass": [("B", 2), ("E", 3), ("A", 2), ("D", 3), ("G", 2), ("C", 3), ("F", 2)],
}


def _sig_of(key: str, scale: str) -> int:
    k = (key or "C").strip()
    sc = (scale or "major").lower()
    if k.endswith("m"):
        base = k
    elif sc.startswith("min"):
        base = k + "m"
    else:
        base = k
    if base in KEY_SIG:
        return KEY_SIG[base]
    if k in KEY_SIG:
        return KEY_SIG[k]
    return 0


def _sig_map(n: int) -> dict:
    """调号 → {字母: 默认临时记号(-1/0/+1)}"""
    m = {c: 0 for c in LETTERS}
    if n > 0:
        for c in SHARP_ORDER[:n]:
            m[c] = 1
    elif n < 0:
        for c in FLAT_ORDER[:-n]:
            m[c] = -1
    return m


def spell(midi: float, sig_n: int) -> tuple[str, int, int]:
    """MIDI 音高 → (字母, 八度, 临时记号)。按调号优先，其次少记号。"""
    pc = int(round(midi)) % 12
    octv = int(round(midi)) // 12 - 1
    want = _sig_map(sig_n)
    cands = []
    for li, L in enumerate(LETTERS):
        diff = (pc - LETTER_PC[L]) % 12
        if diff == 0:
            acc = 0
        elif diff == 1:
            acc = 1
        elif diff == 11:
            acc = -1
        else:
            continue
        oct2 = octv
        if acc == 1 and LETTER_PC[L] == 11:  # B# 落在下一八度记谱
            oct2 -= 1
        score = 0
        if acc == want[L]:
            score -= 4
        if acc == 0:
            score -= 1
        if acc != 0 and (acc > 0) == (sig_n > 0) and sig_n != 0:
            score -= 1
        score += abs(diff) * 0.0
        cands.append((score, li, L, oct2, acc))
    if not cands:
        return ("C", octv, 0)
    cands.sort()
    _, _, L, oct2, acc = cands[0]
    return (L, oct2, acc)


def ladder(L: str, octv: int) -> int:
    """自然音级序号（C0=0），用来算谱表上的高度。"""
    return octv * 7 + LETTERS.index(L)


def _decompose(ticks: int) -> list[int]:
    out = []
    rem = int(ticks)
    while rem > 0:
        for s in STEPS:
            if s <= rem:
                out.append(s)
                rem -= s
                break
        else:
            out.append(rem)
            break
    return out


def _quantize(notes: list, an: dict, grid: int) -> tuple[list, float, float, int]:
    bar = float(an.get("barSeconds") or 2.0)
    first = float(an.get("firstBeat") or 0.0)
    step = max(0.5, TPB / float(max(4, min(64, grid))))
    out = []
    for i, n in enumerate(notes or []):
        try:
            t0 = float(n.get("t0"))
            t1 = float(n.get("t1"))
            midi = float(n.get("midi"))
        except (TypeError, ValueError):
            continue
        if t1 <= t0 or midi <= 0:
            continue
        rel = max(0.0, t0 - first)
        bar_i = int(rel // bar)
        pos = (rel - bar_i * bar) / bar * TPB
        pos = min(TPB - step, max(0.0, round(pos / step) * step))
        dur = max(step, round((t1 - t0) / bar * TPB / step) * step)
        out.append({"id": str(n.get("id") or f"s{i:05d}"), "bar": bar_i,
                    "pos": int(round(pos)), "dur": int(round(dur)),
                    "midi": float(midi), "vel": int(n.get("vel") or 90),
                    "t0": t0})
    # 同一位置同一个音只留一次（解析会出重音）
    seen = {}
    for n in sorted(out, key=lambda x: (x["bar"], x["pos"], -x["dur"], x["midi"])):
        k = (n["bar"], n["pos"], int(round(n["midi"])))
        if k in seen:
            seen[k]["dur"] = max(seen[k]["dur"], n["dur"])
            continue
        seen[k] = n
    ev = list(seen.values())
    ev.sort(key=lambda x: (x["bar"], x["pos"], x["midi"]))
    # 按 (小节, 位置) 聚成和弦事件
    groups = {}
    for n in ev:
        groups.setdefault((n["bar"], n["pos"]), []).append(n)
    events = []
    for (b, p), ns in sorted(groups.items()):
        ns.sort(key=lambda x: x["midi"])
        dur = max(n["dur"] for n in ns)
        events.append({"bar": b, "pos": p, "dur": min(TPB - p, dur),
                       "pitches": [n["midi"] for n in ns],
                       "ids": [n["id"] for n in ns], "t0": min(n["t0"] for n in ns),
                       "vel": max(n["vel"] for n in ns)})
    return events, bar, first, TPB


def build(track: dict, notes: list, an: dict, *, grid: int = 16, clef: str = "auto",
          chords: bool = True, sections: bool = True, theme: str = "dark",
          width: int = 1180, max_bars: int = 400) -> dict:
    """排出一份乐谱：返回 {svg, meta, measures}。"""
    an = an or {}
    bar_sec = float(an.get("barSeconds") or 2.0)
    first = float(an.get("firstBeat") or 0.0)
    key = str(an.get("key") or "C")
    scale = str(an.get("scale") or "major")
    sig_n = _sig_of(key, scale)
    events, _, _, _ = _quantize(notes, an, grid)
    if not events:
        raise ValueError("这条轨没有可排谱的音符")

    nb = max(events[-1]["bar"] + 1, int(an.get("bars") or 0) or 0)
    nb = min(max(nb, 1), max_bars)
    events = [e for e in events if e["bar"] < nb]

    # 谱号：按音符中位数
    lo = min(p for e in events for p in e["pitches"])
    hi = max(p for e in events for p in e["pitches"])
    if clef not in ("treble", "bass"):
        mid = sorted([p for e in events for p in e["pitches"]])
        median = mid[len(mid) // 2]
        clef = "bass" if median < 55 else "treble"

    # 调号位置 → 谱表高度
    ref_L, ref_o = CLEF_REF[clef]
    ref_d = ladder(ref_L, ref_o)
    step_of = lambda L, o: ladder(L, o) - ref_d

    # 拆时值 + 跨小节拆连音
    split = []
    for e in events:
        rem = e["dur"]
        pos = e["pos"]
        parts = []
        while rem > 0:
            room = TPB - pos
            take = min(rem, room)
            for d in _decompose(take):
                parts.append({"pos": pos, "dur": d, "tie": True})
                pos += d
            rem -= take
            pos = 0
        if parts:
            parts[-1]["tie"] = False
            split.append({**e, "parts": parts})

    by_bar = {}
    for e in split:
        by_bar.setdefault(e["bar"], []).append(e)

    # 版面：每小节宽度按音符数
    LG = 10.0
    ML, MR, MT = 96.0, 26.0, 22.0
    avail = width - ML - MR
    mw = {}
    for b in range(nb):
        cnt = len(by_bar.get(b, []))
        w = 60.0 + 13.0 * cnt
        mw[b] = max(86.0, min(232.0, w))

    systems = []
    cur, acc = [], 0.0
    for b in range(nb):
        w = mw[b]
        if cur and acc + w > avail:
            systems.append(cur)
            cur, acc = [], 0.0
        cur.append(b)
        acc += w
    if cur:
        systems.append(cur)

    dark = theme != "light"
    C = {
        "line": "rgba(255,255,255,.62)" if dark else "rgba(20,20,30,.78)",
        "sub": "rgba(255,255,255,.34)" if dark else "rgba(20,20,30,.40)",
        "note": "#d8ccff" if dark else "#2b1d5c",
        "accent": "#7c5cff",
        "chord": "#9fe6c0" if dark else "#0f7a4d",
        "bar": "rgba(255,255,255,.30)" if dark else "rgba(20,20,30,.30)",
        "text": "rgba(255,255,255,.80)" if dark else "rgba(20,20,30,.86)",
    }

    SYS_H = 132.0
    y0 = 72.0   # 底线（E4 / G2）在本行内的 y
    height = MT + SYS_H * len(systems) + 16

    font_sans = "'Segoe UI','Inter','Helvetica Neue',system-ui,sans-serif"
    font_music = "'Segoe UI Symbol','Cambria Math','Bravura',serif"

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {int(width)} {int(height)}" '
        f'width="{int(width)}" height="{int(height)}" class="score-svg" role="img">',
        "<style>"
        f".score-svg text{{font-family:{font_sans};fill:{C['text']};}}"
        f".score-svg .mus{{font-family:{font_music};}}"
        f".score-svg .lg{{stroke:{C['line']};stroke-width:1.15;}}"
        f".score-svg .lg.thin{{stroke:{C['sub']};stroke-width:.8;}}"
        f".score-svg .bl{{stroke:{C['bar']};stroke-width:1;}}"
        f".score-svg .bl.heavy{{stroke:{C['line']};stroke-width:2.6;}}"
        f".score-svg .nh{{fill:{C['note']};}}"
        f".score-svg .nh.open{{fill:none;stroke:{C['note']};stroke-width:1.5;}}"
        f".score-svg .st{{stroke:{C['note']};stroke-width:1.5;}}"
        f".score-svg .bm{{fill:{C['note']};}}"
        f".score-svg .rst{{font-family:{font_music};fill:{C['note']};font-size:24px;opacity:.9;}}"
        f".score-svg .ac{{font-family:{font_music};fill:{C['note']};font-size:17px;}}"
        f".score-svg .tie{{fill:none;stroke:{C['note']};stroke-width:1.1;}}"
        f".score-svg .num{{fill:{C['sub']};font-size:9.5px;}}"
        f".score-svg .chd{{fill:{C['chord']};font-size:11.5px;font-weight:600;}}"
        f".score-svg .sec{{fill:{C['text']};font-size:10px;font-weight:600;letter-spacing:.4px;}}"
        f".score-svg .bar-g{{cursor:pointer;}}"
        f".score-svg .bar-g:hover .barhit{{fill:{C['accent']};fill-opacity:.05;}}"
        f".score-svg .nt-g{{cursor:pointer;}}"
        f".score-svg .nt-g .hit{{fill:transparent;}}"
        f".score-svg .nt-g:hover .nh,.score-svg .nt-g:hover .st{{stroke:{C['accent']};stroke-width:2.2;}}"
        f".score-svg .nt-g:hover .nh{{fill:{C['accent']};}}"
        "</style>",
    ]

    chord_names = an.get("chordNames") or []
    secs = an.get("sections") or []
    sec_by_bar = {}
    if sections:
        for s in secs:
            try:
                a, b = int(s.get("startBar", 0)), int(s.get("endBar", 0))
            except (TypeError, ValueError):
                continue
            for i in range(max(0, a), min(nb, b)):
                sec_by_bar[i] = s

    measures_meta = []
    for si, bars in enumerate(systems):
        sy = MT + si * SYS_H
        staff_top = sy + y0 - 4 * LG  # 最上面一条线
        # 本行宽度均分剩余空间
        total = sum(mw[b] for b in bars)
        extra = max(0.0, (avail - total) / max(1, len(bars)))
        xs, x = [], ML
        for b in bars:
            xs.append(x)
            x += mw[b] + extra
        line_right = x - extra

        # 五线
        for k in range(5):
            yy = staff_top + k * LG
            out.append(f'<line class="lg" x1="{ML:.1f}" y1="{yy:.1f}" x2="{line_right:.1f}" y2="{yy:.1f}"/>')
        # 左侧谱号
        cy = staff_top + LG * 2  # 第二线（从下往上第一条？高音谱号绕第二线）
        gsz = 61 if clef == "treble" else 47
        gy = staff_top + LG * 2.72 if clef == "treble" else staff_top + LG * 2.55
        out.append(f'<text class="mus" x="{ML - 66:.1f}" y="{gy:.1f}" font-size="{gsz}" '
                   f'style="fill:{C["note"]}">{CLEF_GLYPH[clef]}</text>')
        # 调号
        kx = ML - 30
        if sig_n != 0:
            pos = SHARP_POS if sig_n > 0 else FLAT_POS
            gl = SHARP_GLYPH if sig_n > 0 else FLAT_GLYPH
            for j in range(abs(sig_n)):
                L, o = pos[clef][j]
                st = step_of(L, o)
                yy = staff_top + 4 * LG - st * (LG / 2)
                out.append(f'<text class="ac" x="{kx:.1f}" y="{yy + 5.5:.1f}">{gl}</text>')
                kx += 9.5
        # 拍号（只第一行）
        if si == 0:
            tx = kx + 6
            out.append(f'<text x="{tx:.1f}" y="{staff_top + LG * 1.55:.1f}" font-size="17" '
                       f'font-weight="700" text-anchor="middle" style="fill:{C["note"]}">4</text>')
            out.append(f'<text x="{tx:.1f}" y="{staff_top + LG * 3.55:.1f}" font-size="17" '
                       f'font-weight="700" text-anchor="middle" style="fill:{C["note"]}">4</text>')
            note_start = tx + 12
        else:
            note_start = kx + 8

        for mi, b in enumerate(bars):
            mx = xs[mi]
            mwid = mw[b] + extra
            bar_t = first + b * bar_sec
            measures_meta.append({"bar": b, "t": round(bar_t, 3), "w": round(mwid, 1)})
            out.append(f'<g class="bar-g" data-bar="{b}" data-t="{bar_t:.3f}">')
            # 本小节音符最高到哪一级：决定和弦/段落行要不要再往上挪，别被音符压住
            evs = by_bar.get(b, [])
            top_st_bar = -99
            for e in evs:
                for p in e["pitches"]:
                    _L, _o, _a = spell(p, sig_n)
                    top_st_bar = max(top_st_bar, step_of(_L, _o))
            lift = min(30.0, max(0.0, (top_st_bar - 8.0)) * (LG / 2) + (6.0 if top_st_bar > 8 else 0.0))
            out.append(f'<rect class="barhit" x="{mx:.1f}" y="{staff_top - 30 - lift:.1f}" '
                       f'width="{mwid:.1f}" height="{4 * LG + 60 + lift:.1f}" fill="transparent"/>')
            # 小节号
            if mi == 0 or b % 4 == 0:
                out.append(f'<text class="num" x="{mx + 2.5:.1f}" y="{staff_top - 27 - lift:.1f}">{b + 1}</text>')
            # 段落色带
            sec = sec_by_bar.get(b)
            if sec and int(sec.get("startBar", -1)) == b:
                out.append(f'<text class="sec" x="{mx + 2:.1f}" y="{staff_top - 45 - lift:.1f}">▍{sec.get("label") or ""}</text>')
            # 和弦
            if chords and b < len(chord_names) and chord_names[b]:
                out.append(f'<text class="chd" x="{mx + 2.5:.1f}" y="{staff_top - 10 - lift:.1f}">{chord_names[b]}</text>')

            # 空小节：全休止符
            if not evs:
                out.append(f'<text class="rst" x="{mx + mwid / 2 - 7:.1f}" y="{staff_top + LG * 1.9:.1f}">\U0001D13B</text>')
            inner = max(10.0, mwid - 16.0)
            x0 = mx + 10.0
            prev_acc = {}

            # 先算每个事件第一段的 x，便于连桁
            placed = []
            for e in sorted(evs, key=lambda z: z["pos"]):
                px = x0 + e["pos"] / TPB * inner
                placed.append((e, px))

            beams = _beam_groups(placed, clef, step_of, sig_n)

            for e, px in placed:
                t = e["t0"]
                ids = " ".join(e["ids"])
                out.append(f'<g class="nt-g" data-i="{ids}" data-t="{t:.3f}">')
                any_open = False
                up_all = None
                for k, p in enumerate(e["pitches"]):
                    L, o, accn = spell(p, sig_n)
                    st = step_of(L, o)
                    yy = staff_top + 4 * LG - st * (LG / 2)
                    kind, dot, hollow = DUR_SYM.get(e["parts"][0]["dur"], ("quarter", 0, False))
                    # 加线
                    if st < 0:
                        s = -2
                        while s >= st:
                            ly = staff_top + 4 * LG - s * (LG / 2)
                            out.append(f'<line class="lg thin" x1="{px - 9:.1f}" y1="{ly:.1f}" x2="{px + 9:.1f}" y2="{ly:.1f}"/>')
                            s -= 2
                    elif st > 8:
                        s = 10
                        while s <= st:
                            ly = staff_top + 4 * LG - s * (LG / 2)
                            out.append(f'<line class="lg thin" x1="{px - 9:.1f}" y1="{ly:.1f}" x2="{px + 9:.1f}" y2="{ly:.1f}"/>')
                            s += 2
                    # 临时记号
                    cur_acc = prev_acc.get((L, o), _sig_map(sig_n)[L])
                    if accn != cur_acc:
                        gl = SHARP_GLYPH if accn > 0 else (FLAT_GLYPH if accn < 0 else NAT_GLYPH)
                        out.append(f'<text class="ac" x="{px - 17:.1f}" y="{yy + 5.5:.1f}">{gl}</text>')
                        prev_acc[(L, o)] = accn
                    cls = "nh open" if hollow else "nh"
                    out.append(f'<ellipse class="{cls}" cx="{px:.1f}" cy="{yy:.1f}" rx="5.5" ry="3.9" '
                               f'transform="rotate(-18 {px:.1f} {yy:.1f})"/>')
                    out.append(f'<rect class="hit" x="{px - 9:.1f}" y="{yy - 10:.1f}" width="18" height="20"/>')
                    any_open = any_open or hollow
                    up_all = (st if up_all is None else up_all)
                # 符干：方向和长度按最高/最低音
                sts = []
                for p in e["pitches"]:
                    L, o, _a = spell(p, sig_n)
                    sts.append(step_of(L, o))
                up = (sum(sts) / len(sts)) < 4.0
                top_st, bot_st = min(sts), max(sts)
                y_top = staff_top + 4 * LG - top_st * (LG / 2)
                y_bot = staff_top + 4 * LG - bot_st * (LG / 2)
                kind, dot, hollow = DUR_SYM.get(e["parts"][0]["dur"], ("quarter", 0, False))
                stem = 30.0
                if kind != "whole":
                    if up:
                        sx, sy1, sy2 = px + 5.0, y_top, y_top - stem
                    else:
                        sx, sy1, sy2 = px - 5.0, y_bot, y_bot + stem
                    out.append(f'<line class="st" x1="{sx:.1f}" y1="{sy1:.1f}" x2="{sx:.1f}" y2="{sy2:.1f}"/>')
                if dot:
                    dy = (y_top + y_bot) / 2
                    out.append(f'<circle cx="{px + 9:.1f}" cy="{dy:.1f}" r="1.7" fill="{C["note"]}"/>')
                out.append("</g>")
                # 延音线（拆出来的后半段）
                if len(e["parts"]) > 1:
                    for j in range(len(e["parts"]) - 1):
                        p1 = e["parts"][j]
                        xa = x0 + p1["pos"] / TPB * inner
                        xb = x0 + (p1["pos"] + p1["dur"]) / TPB * inner
                        yy = (y_top + y_bot) / 2 + (7 if up else -7)
                        out.append(f'<path class="tie" d="M{xa + 8:.1f},{yy:.1f} Q{(xa + xb) / 2:.1f},{yy + (5 if up else -5):.1f} {xb - 2:.1f},{yy:.1f}"/>')
                # 未连桁的八分/十六分符尾
                bm = beams.get(id(e))
                if bm is None and kind in ("eighth", "16th"):
                    nflag = 1 if kind == "eighth" else 2
                    for f in range(nflag):
                        fy = (sy2 + f * 7.0) if up else (sy2 - f * 7.0)
                        d = (f"M{sx:.1f},{fy:.1f} c 7,5 8,11 3,17 c 3,-7 0,-12 -3,-16 z" if up
                             else f"M{sx:.1f},{fy:.1f} c -7,-5 -8,-11 -3,-17 c -3,7 0,12 3,16 z")
                        out.append(f'<path class="bm" d="{d}"/>')
            # 连桁
            for grp in beams.values():
                _draw_beam(out, grp, staff_top, LG, C, step_of, sig_n)

            # 小节线
            is_last = (si == len(systems) - 1 and mi == len(bars) - 1)
            bx = mx + mwid
            if is_last:
                out.append(f'<line class="bl heavy" x1="{bx - 4:.1f}" y1="{staff_top:.1f}" x2="{bx - 4:.1f}" y2="{staff_top + 4 * LG:.1f}"/>')
                out.append(f'<line class="bl" x1="{bx - 1:.1f}" y1="{staff_top:.1f}" x2="{bx - 1:.1f}" y2="{staff_top + 4 * LG:.1f}"/>')
            else:
                out.append(f'<line class="bl" x1="{bx:.1f}" y1="{staff_top:.1f}" x2="{bx:.1f}" y2="{staff_top + 4 * LG:.1f}"/>')
            out.append("</g>")
    out.append("</svg>")
    svg = "\n".join(out)

    return {
        "svg": svg,
        "meta": {
            "trackId": track.get("id"), "name": track.get("name") or "",
            "key": key, "scale": scale, "sig": sig_n, "clef": clef,
            "barSeconds": round(bar_sec, 4), "firstBeat": round(first, 4),
            "bars": nb, "systems": len(systems), "grid": grid,
            "notes": sum(len(e["pitches"]) for e in split),
            "events": len(split),
            "range": [lo, hi], "seconds": round(nb * bar_sec + first, 2),
            "width": width, "height": int(height),
        },
        "measures": measures_meta,
    }


def _beam_groups(placed, clef, step_of, sig_n):
    """把同一拍里首尾相接的八分/十六分归成一个连桁组。key = id(event)。"""
    groups = {}
    beat = {}
    for e, px in placed:
        if e["parts"][0]["dur"] <= 2:
            beat.setdefault(e["pos"] // 4, []).append((e, px))
    for _bs, lst in beat.items():
        lst.sort(key=lambda z: z[1])
        cur = []
        for e, px in lst:
            if cur:
                prev = cur[-1][0]
                pend = prev["pos"] + prev["parts"][0]["dur"]
                if e["pos"] != pend:          # 中间有空档，断开
                    if len(cur) > 1:
                        groups[id(cur[0][0])] = cur
                    cur = []
            cur.append((e, px))
        if len(cur) > 1:
            groups[id(cur[0][0])] = cur
    return groups


def _draw_beam(out, grp, staff_top, LG, C, step_of, sig_n):
    pts = []
    two = False
    for e, px in grp:
        sts = []
        for p in e["pitches"]:
            L, o, _a = spell(p, sig_n)
            sts.append(step_of(L, o))
        up = (sum(sts) / len(sts)) < 4.0
        top_st, bot_st = min(sts), max(sts)
        y_top = staff_top + 4 * LG - top_st * (LG / 2)
        y_bot = staff_top + 4 * LG - bot_st * (LG / 2)
        stem = 30.0
        if up:
            pts.append((px + 5.0, y_top - stem, up))
        else:
            pts.append((px - 5.0, y_bot + stem, up))
        if e["parts"][0]["dur"] == 1:
            two = True
    ys = [p[1] for p in pts]
    by = min(ys) if pts[0][2] else max(ys)
    thick = 3.4
    out.append(f'<rect class="bm" x="{pts[0][0]:.1f}" y="{by - (thick if pts[0][2] else 0):.1f}" '
               f'width="{pts[-1][0] - pts[0][0]:.1f}" height="{thick}" rx="1"/>')
    if two:
        off = 7.0 if pts[0][2] else -7.0
        out.append(f'<rect class="bm" x="{pts[0][0]:.1f}" y="{by - (thick if pts[0][2] else 0) + off:.1f}" '
                   f'width="{pts[-1][0] - pts[0][0]:.1f}" height="{thick}" rx="1"/>')


# ---------------------------------------------------------------- MusicXML
def musicxml(track: dict, notes: list, an: dict, *, grid: int = 16) -> str:
    an = an or {}
    bar_sec = float(an.get("barSeconds") or 2.0)
    key = str(an.get("key") or "C")
    scale = str(an.get("scale") or "major")
    sig_n = _sig_of(key, scale)
    div = 4  # 每四分音符 4 段 → 一小节 16
    events, _, _, _ = _quantize(notes, an, grid)
    if not events:
        raise ValueError("这条轨没有可排谱的音符")
    nb = max(events[-1]["bar"] + 1, int(an.get("bars") or 0) or 0)
    by_bar = {}
    for e in events:
        by_bar.setdefault(e["bar"], []).append(e)
    fifths = sig_n
    title = track.get("name") or "StemLab"
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 4.0 Partwise//EN" '
           '"http://www.musicxml.org/dtds/partwise.dtd">',
           '<score-partwise version="4.0">',
           f'  <work><work-title>{_esc(title)}</work-title></work>',
           '  <part-list><score-part id="P1"><part-name>Melody</part-name></score-part></part-list>',
           '  <part id="P1">']
    for b in range(nb):
        out.append(f'    <measure number="{b + 1}">')
        if b == 0:
            ps = sorted(p for e in events for p in e["pitches"])
            bass = ps[len(ps) // 2] < 55
            out.append(f'      <attributes><divisions>{div}</divisions>'
                       f'<key><fifths>{fifths}</fifths></key>'
                       f'<time><beats>4</beats><beat-type>4</beat-type></time>'
                       f'<clef><sign>{"F" if bass else "G"}</sign><line>'
                       f'{4 if bass else 2}</line></clef></attributes>')
        evs = sorted(by_bar.get(b, []), key=lambda z: z["pos"])
        cur = 0
        for e in evs:
            if e["pos"] > cur:
                out.append(f'      <forward><duration>{e["pos"] - cur}</duration></forward>')
            segs = []
            p = e["pos"]
            for d in _decompose(e["dur"]):
                segs.append((p, d))
                p += d
            for idx, (sp, d) in enumerate(segs):
                kind, dot, _h = DUR_SYM.get(d, ("quarter", 0, False))
                tie_s = idx < len(segs) - 1
                tie_e = idx > 0
                for k, pit in enumerate(e["pitches"]):
                    L, o, accn = spell(pit, sig_n)
                    body = f'<pitch><step>{L}</step>'
                    if accn:
                        body += f'<alter>{accn}</alter>'
                    body += f'<octave>{o}</octave></pitch>'
                    notch = ""
                    if tie_s or tie_e:
                        notch = "<notations>" + ("<tied type=\"start\"/>" if tie_s else "") \
                            + ("<tied type=\"stop\"/>" if tie_e else "") + "</notations>"
                    out.append(f'      <note>{"<chord/>" if k else ""}' + body
                               + f'<duration>{d}</duration><voice>1</voice><type>{kind}</type>'
                               + ("<dot/>" if dot else "") + notch + "</note>")
            cur = e["pos"] + e["dur"]
        if cur < TPB:
            out.append(f'      <forward><duration>{TPB - cur}</duration></forward>')
        out.append('    </measure>')
    out += ['  </part>', '</score-partwise>', '']
    return "\n".join(out)


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
