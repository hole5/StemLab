"""演奏层：把"打谱出来的音符"加工成"有人弹的音符"。

只管音符表（t0/t1/midi/vel/art），不碰采样与渲染。
- accent()      重音层级（1 拍 1.00 / 2 拍 0.94 / 3 拍 0.90 / 4 拍 0.86，小节首拍再抬）
- phrase()      4 小节乐句弧线（0.90 → 1.06 → 0.92），句末延长
- swing()       反拍拖后（八分音符后半拍）
- breath()      句尾留气口（每 4 小节最后一拍后半格起不收新音）
- mark_art()    标注 legato / staccato，供渲染端选奏法
- apply()       上面五件事按顺序走一遍（生成时和界面「演奏化」按钮共用）

所有函数都原地改 notes 里已有的 dict 并返回同一个列表，方便直接接渲染。
"""
from __future__ import annotations

import math


def _grid(an: dict | None) -> tuple[float, float, float]:
    """返回 (每拍秒数, 每小节拍数, 第一拍绝对时间)。没有分析就按 96 BPM / 4 拍兜底。"""
    beat = 60.0 / 96.0
    per_bar = 4.0
    off = 0.0
    if isinstance(an, dict):
        try:
            bs = float(an.get("barSeconds") or 0)
            if bs > 0.2:
                per_bar = 4.0
                beat = bs / 4.0
            elif float(an.get("bpm") or 0) > 30:
                beat = 60.0 / float(an["bpm"])
            bt = an.get("beatTimes") or []
            if bt:
                off = float(bt[0])
            else:
                off = float(an.get("firstBeat") or an.get("beatOffset") or 0.0)
        except (TypeError, ValueError):
            pass
    return beat, per_bar, off


def accent(notes: list[dict], an: dict | None = None, strength: float = 1.0) -> list[dict]:
    """拍位重音：一三拍重、二四拍轻，小节首拍再抬一点。strength=0 时不改。"""
    if not notes or strength <= 0:
        return notes
    beat, _, off = _grid(an)
    w = (1.00, 0.94, 0.90, 0.86)
    for n in notes:
        slot = (float(n["t0"]) - off) / beat
        pos = slot - math.floor(slot / 4.0) * 4.0          # 小节内第几拍
        k = int(round(pos)) % 4
        g = w[k]
        if pos < 0.08:                                     # 小节首拍
            g += 0.06
        g = 1.0 + (g - 1.0) * strength
        n["vel"] = int(max(38, min(124, round(float(n.get("vel") or 92) * g))))
    return notes


def phrase(notes: list[dict], an: dict | None = None, bars: int = 4,
           strength: float = 1.0) -> list[dict]:
    """4 小节一句的力度弧线 + 句末音时值延长（"收句"）。"""
    if not notes or strength <= 0:
        return notes
    beat, _, off = _grid(an)
    bar_sec = beat * 4.0
    out = sorted(notes, key=lambda n: float(n["t0"]))
    for i, n in enumerate(out):
        t = float(n["t0"])
        bi = max(0, int((t - off) // bar_sec))
        p = (bi % bars) / float(bars)                      # 句内位置 0~1
        g = 0.90 + 0.16 * math.sin(math.pi * p)
        g = 1.0 + (g - 1.0) * strength
        n["vel"] = int(max(38, min(124, round(float(n.get("vel") or 92) * g))))
        # 句末那个音延长一点；末尾若是短音就干脆留成气口
        if p > 0.80 and (i + 1 >= len(out) or float(out[i + 1]["t0"]) - float(n["t1"]) > 0.05):
            dur = float(n["t1"]) - t
            n["t1"] = round(t + dur * (1.0 + 0.15 * strength), 3)
    return notes


def swing(notes: list[dict], an: dict | None = None, amount: float = 0.12) -> list[dict]:
    """摇摆：把落在八分音符后半拍的音往后拖 amount×半拍。"""
    if not notes or amount <= 0:
        return notes
    beat, _, off = _grid(an)
    half = beat / 2.0
    for n in notes:
        slot = (float(n["t0"]) - off) / half
        if abs(slot - round(slot)) < 1e-6 and int(round(slot)) % 2 == 1:
            shift = amount * half
            n["t0"] = round(float(n["t0"]) + shift, 3)
            n["t1"] = round(max(float(n["t0"]) + 0.06, float(n["t1"]) + shift), 3)
    return notes


def breath(notes: list[dict], an: dict | None = None, bars: int = 4) -> list[dict]:
    """气口：每 bars 小节最后 1/8 格的起点之后不再起新音（往后挪到下一小节首拍前 20ms）。"""
    if not notes:
        return notes
    beat, _, off = _grid(an)
    bar_sec = beat * 4.0
    for n in notes:
        t = float(n["t0"])
        bi = max(0, int((t - off) // bar_sec))
        if bi % bars != bars - 1:
            continue
        bar_end = off + (bi + 1) * bar_sec
        if bar_end - t < beat * 0.5 and bar_end - t > 0.02:   # 句末半个八分格内
            n["t1"] = round(min(float(n["t1"]), bar_end - 0.03), 3)
    return notes


def mark_art(notes: list[dict]) -> list[dict]:
    """给每个音标奏法：紧接下一个音 = legato；极短 = staccato；其余 normal。"""
    out = sorted(notes, key=lambda n: float(n["t0"]))
    for i, n in enumerate(out):
        dur = float(n["t1"]) - float(n["t0"])
        gap = (float(out[i + 1]["t0"]) - float(n["t1"])) if i + 1 < len(out) else 9.0
        if dur < 0.10 and gap > 0.12:
            n["art"] = "staccato"
        elif gap <= 0.05:
            n["art"] = "legato"
        else:
            n["art"] = "normal"
    return notes


def apply(notes: list[dict], an: dict | None = None, *, kind: str = "lead",
          strength: float = 1.0, swing_amount: float = 0.12) -> list[dict]:
    """生成端与「演奏化」按钮的统一入口。鼓组只做重音，不做弧线/摇摆。"""
    if not notes:
        return notes
    if kind == "drums":
        accent(notes, an, strength * 0.6)
        return notes
    accent(notes, an, strength)
    phrase(notes, an, 4, strength)
    if kind in ("lead", "counter", "bass", "comp"):
        swing(notes, an, swing_amount)
    if kind in ("lead", "counter"):
        breath(notes, an, 4)
    mark_art(notes)
    for n in notes:
        n["t0"] = round(max(0.0, float(n["t0"])), 3)
        n["t1"] = round(max(float(n["t0"]) + 0.05, float(n["t1"])), 3)
    return notes
