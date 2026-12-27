# -*- coding: utf-8 -*-
"""把 MIDI 数据集洗成"条件 + 目标音符"的训练窗口（自用，不分发）。

用法（三种输入都支持）：

    # 1) 一个目录里散着 .mid/.midi
    python tools\\build_symbolic_dataset.py --midi D:\\datasets\\pop909 --out data\\datasets\\pop909

    # 2) POP909 原始结构（每首歌一个文件夹，带 chord_midi.txt / beat_midi.txt）
    python tools\\build_symbolic_dataset.py --pop909 D:\\datasets\\POP909 --out data\\datasets\\pop909

    # 3) 只统计已有数据集
    python tools\\build_symbolic_dataset.py --stats data\\datasets\\pop909

输出：
    <out>\\windows.jsonl   每行一个 8 小节窗口
    <out>\\stats.json      统计（条数/音数/和弦覆盖率/节奏指纹可信度等）

窗口格式（一行）：
    {"file","bar0","bars","bpm","key","meter",
     "chords":["F","C/E",...],                 # 逐小节和弦名（没有就是 null）
     "groove":[[16 floats] ...],               # 逐小节 16 格鼓点指纹 0..1
     "energy":[0.0..1.0 ...],                  # 逐小节音符密度
     "notes":[{"slot":0..127,"pitch":..,"dur":..,"vel":..,"group":"bass|chord|lead|drum|other"}]}

只用标准库，不依赖 mido；SMF format 0/1 自己解析。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys

# ------------------------------------------------------------------ SMF 解析

KICK = {35, 36}
SNARE = {37, 38, 39, 40}
HAT = {42, 44, 46}

GROUP_BY_PROGRAM = [
    (0, 7, "piano"), (8, 15, "chromatic"), (16, 23, "organ"), (24, 31, "guitar"),
    (32, 39, "bass"), (40, 47, "strings"), (48, 55, "ensemble"), (56, 63, "brass"),
    (64, 71, "reed"), (72, 79, "pipe"), (80, 87, "synthlead"), (88, 95, "synthpad"),
]


def _read_varlen(buf: bytes, i: int) -> tuple[int, int]:
    val = 0
    while True:
        if i >= len(buf):
            raise ValueError("MIDI 文件截断")
        b = buf[i]
        i += 1
        val = (val << 7) | (b & 0x7F)
        if not b & 0x80:
            return val, i


def parse_smf(path: str) -> dict:
    """解析 SMF，返回 {notes, tempos, meters, programs, name, ppq}。

    notes: [(t_on, t_off, pitch, vel, channel)] 秒
    """
    with open(path, "rb") as f:
        buf = f.read()
    if len(buf) < 14 or buf[:4] != b"MThd":
        raise ValueError("不是标准 MIDI 文件")
    hlen = int.from_bytes(buf[4:8], "big")
    fmt = int.from_bytes(buf[8:10], "big")
    ntrk = int.from_bytes(buf[10:12], "big")
    ppq = int.from_bytes(buf[12:14], "big")
    if ppq == 0 or ppq & 0x8000:
        raise ValueError("不支持 SMPTE 时基")
    i = 8 + hlen

    tempos = [(0, 500000)]            # (tick, us/quarter)
    meters = [(0, 4, 4)]
    programs = {}
    raw_notes = []
    name = ""

    for _ in range(max(1, ntrk)):
        if i + 8 > len(buf):
            break
        if buf[i:i + 4] != b"MTrk":
            i += 1
            continue
        tlen = int.from_bytes(buf[i + 4:i + 8], "big")
        body = buf[i + 8:i + 8 + tlen]
        i += 8 + tlen
        j = 0
        tick = 0
        running = None
        open_notes = {}
        while j < len(body):
            delta, j = _read_varlen(body, j)
            tick += delta
            if j >= len(body):
                break
            status = body[j]
            if status & 0x80:
                j += 1
                if status < 0xF0:
                    running = status
            else:
                status = running
                if status is None:
                    break
            kind = status & 0xF0
            ch = status & 0x0F
            if status == 0xFF:
                meta = body[j]
                j += 1
                ln, j = _read_varlen(body, j)
                data = body[j:j + ln]
                j += ln
                if meta == 0x51 and ln >= 3:
                    tempos.append((tick, (data[0] << 16) | (data[1] << 8) | data[2]))
                elif meta == 0x58 and ln >= 2:
                    meters.append((tick, data[0], 1 << data[1]))
                elif meta == 0x03 and not name:
                    try:
                        name = data.decode("utf-8", "ignore")
                    except Exception:  # noqa: BLE001
                        pass
                elif meta == 0x2F:
                    break
                continue
            if status in (0xF0, 0xF7):
                ln, j = _read_varlen(body, j)
                j += ln
                continue
            if kind in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                a = body[j] if j < len(body) else 0
                b = body[j + 1] if j + 1 < len(body) else 0
                j += 2
                if kind == 0x90 and b > 0:
                    open_notes[(ch, a)] = (tick, b)
                elif kind == 0x80 or (kind == 0x90 and b == 0):
                    got = open_notes.pop((ch, a), None)
                    if got:
                        raw_notes.append((got[0], tick, a, got[1], ch))
                elif kind == 0xC0:
                    programs[ch] = a
            elif kind in (0xC0, 0xD0):
                j += 1
            else:
                j += 1

    tempos.sort()
    meters.sort()

    def tick2sec(tick: int) -> float:
        """按 tempo map 积分。"""
        sec = 0.0
        prev_t = 0
        cur = 500000
        for t, us in tempos:
            if t >= tick:
                break
            if t > prev_t:
                sec += (t - prev_t) / ppq * (cur / 1e6)
                prev_t = t
            cur = us
        sec += (tick - prev_t) / ppq * (cur / 1e6)
        return sec

    notes = [(tick2sec(a), tick2sec(b), p, v, ch) for a, b, p, v, ch in raw_notes if b > a]
    notes.sort(key=lambda n: n[0])
    return {"notes": notes, "tempos": tempos, "meters": meters,
            "programs": programs, "name": name, "ppq": ppq,
            "bpm": 60e6 / (tempos[0][1] if tempos else 500000)}


# ------------------------------------------------------------------ 和弦名 → 音级集合

_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def chord_pcs(label: str | None) -> list[int] | None:
    """把 "F"、"C/E"、"Am7"、"G#m7b5" 这种名字转成 pitch-class 集合。解析不了返回 None。"""
    if not label:
        return None
    s = label.strip().replace("♯", "#").replace("♭", "b")
    if not s or s.upper() in ("N", "NC", "X"):
        return None
    root = s[0].upper()
    if root not in _PC:
        return None
    i = 1
    pc = _PC[root]
    while i < len(s) and s[i] in "#b":
        pc = (pc + (1 if s[i] == "#" else -1)) % 12
        i += 1
    rest = s[i:].split("/")[0]
    quality = rest.lower()
    if not quality or quality.startswith("maj") or quality in ("", "m", "M".lower()):
        third = 4
    else:
        third = 3
    if "5" in quality and third == 4 and quality.startswith("5"):
        third = 7
    if "dim" in quality or "o" == quality:
        third, fifth = 3, 6
    elif "aug" in quality or "+" in quality:
        third, fifth = 4, 8
    elif third == 3:
        fifth = 7
    else:
        fifth = 7
    pcs = {pc, (pc + third) % 12, (pc + fifth) % 12}
    if "7" in quality:
        pcs.add((pc + (10 if third == 3 else 11)) % 12)
    return sorted(pcs)


# ------------------------------------------------------------------ POP909 辅助标注

def read_pop909(folder: str) -> dict | None:
    """POP909 一首歌的文件夹：*.mid + beat_midi.txt + chord_midi.txt + key_audio.txt。"""
    files = os.listdir(folder)
    mid = [f for f in files if f.lower().endswith(".mid") or f.lower().endswith(".midi")]
    if not mid:
        return None
    info = {"mid": os.path.join(folder, mid[0]), "chords": [], "beats": [], "key": None}
    ch = os.path.join(folder, "chord_midi.txt")
    if os.path.isfile(ch):
        rows = []
        for line in open(ch, encoding="utf-8", errors="ignore"):
            parts = line.split()
            if len(parts) >= 3:
                try:
                    rows.append((float(parts[0]), float(parts[1]), parts[2]))
                except ValueError:
                    continue
        info["chords"] = rows
    bt = os.path.join(folder, "beat_midi.txt")
    if os.path.isfile(bt):
        vals = []
        for line in open(bt, encoding="utf-8", errors="ignore"):
            v = line.strip().split()
            if v:
                try:
                    vals.append(float(v[0]))
                except ValueError:
                    continue
        info["beats"] = vals
    key = os.path.join(folder, "key_audio.txt")
    if os.path.isfile(key):
        for line in open(key, encoding="utf-8", errors="ignore"):
            parts = line.split()
            if len(parts) >= 3:
                info["key"] = parts[2]
                break
    return info


# ------------------------------------------------------------------ 窗口化

def group_of(pitch: int, channel: int, programs: dict, is_drum: bool) -> str:
    if is_drum:
        return "drum"
    prog = programs.get(channel, 0)
    for lo, hi, tag in GROUP_BY_PROGRAM:
        if lo <= prog <= hi:
            return "bass" if tag == "bass" else ("lead" if tag in ("pipe", "reed", "synthlead") else tag)
    return "other"


def guess_channel_groups(notes: list) -> dict:
    """没有 program change 的数据集（POP909 等）按音区和织体猜声部角色。"""
    stat = {}
    for a, b, p, v, ch in notes:
        if ch == 9:
            stat.setdefault(9, {"p": [], "poly": set()})
            stat[9]["p"].append(p)
            continue
        d = stat.setdefault(ch, {"p": [], "poly": set()})
        d["p"].append(p)
        d["poly"].add(round(a, 2))
    groups = {}
    melodic = [(ch, d) for ch, d in stat.items() if ch != 9]
    if not melodic:
        return groups
    melodic.sort(key=lambda kv: statistics.median(kv[1]["p"]))
    low = melodic[0][0]
    if statistics.median(stat[low]["p"]) <= 52:
        groups[low] = "bass"
    for ch, d in melodic:
        if ch in groups:
            continue
        poly = len(d["poly"]) and len(d["p"]) / max(1, len(d["poly"]))
        med = statistics.median(d["p"])
        groups[ch] = "chord" if poly >= 2.0 else ("lead" if med >= 55 else "chord")
    return groups


def _triad_score(hist: dict, root: int, minor: bool) -> float:
    third = 3 if minor else 4
    inside = {root, (root + third) % 12, (root + 7) % 12}
    s = 0.0
    for pc, w in hist.items():
        s += w if pc in inside else -0.6 * w
    return s


_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def estimate_chord(notes_in_bar: list) -> str | None:
    """从一小节的音（按时值加权）猜一个三和弦名，猜不出返回 None。"""
    if len(notes_in_bar) < 2:
        return None
    hist = {}
    for a, b, p, v, ch in notes_in_bar:
        hist[p % 12] = hist.get(p % 12, 0.0) + max(0.05, b - a)
    if len(hist) < 3:
        return None
    best = None
    for root in range(12):
        for minor in (False, True):
            sc = _triad_score(hist, root, minor)
            if best is None or sc > best[0]:
                best = (sc, root, minor)
    if best is None or best[0] <= 0:
        return None
    return _NAMES[best[1]] + ("m" if best[2] else "")


def _mono_melody(notes: list) -> list:
    """把多声部缩成一条单声部旋律线（POP909 用）。

    POP909 的 ch0/ch1 是"主旋律 + 副旋律/过门"，ch2 是伴奏（和弦+低音，多声部）。
    单声部模型只能吃一条线，所以：只取 ch0/ch1，且**不允许重叠**——
    按起音时间排序，若与已保留的音重叠就丢掉（同时起音时保留最高的那个）。
    """
    cand = [n for n in notes if n[4] != 2]
    cand.sort(key=lambda n: (n[0], -n[2]))
    out = []
    last_end = -1.0
    for a, b, p, v, ch in cand:
        if a < last_end - 1e-6:
            continue
        out.append((a, b, p, v, ch))
        last_end = max(b, a + 1e-3)
    return out


def build_windows(parsed: dict, path: str, bars: int = 8, hop: int = 4,
                  pop909: dict | None = None, grid: int = 16) -> list[dict]:
    notes_all = parsed["notes"]
    notes = notes_all
    if pop909 is not None:
        notes = _mono_melody(notes_all)
    if len(notes) < 16:
        return []
    bpm = parsed["bpm"]
    meter = parsed["meters"][-1] if parsed["meters"] else (0, 4, 4)
    beats_per_bar = meter[1] if meter[1] in (2, 3, 4, 6) else 4
    bar_sec = beats_per_bar * 60.0 / bpm
    t0 = notes[0][0]
    t_end = max(n[1] for n in notes)
    total_bars = int((t_end - t0) / bar_sec) + 1
    if total_bars < bars:
        return []

    guessed = {} if parsed["programs"] else guess_channel_groups(notes)
    if pop909 is not None:
        # 缩成单声部后所有音都属于"主旋律"这一角色（模型只写单声部线条）
        guessed = {ch: "lead" for ch in {n[4] for n in notes}}
        for k in list(parsed["programs"].keys()):
            guessed[str(k)] = "lead"

    # 逐小节鼓点指纹 + 密度
    groove = [[0.0] * grid for _ in range(total_bars)]
    energy = [0.0] * total_bars
    per_bar = [[] for _ in range(total_bars)]
    for a, b, p, v, ch in notes_all:
        ba = int((a - t0) / bar_sec)
        if not (0 <= ba < total_bars):
            continue
        slot = int(round((((a - t0) - ba * bar_sec) / bar_sec) * grid)) % grid
        energy[ba] += 1
        if ch == 9:
            w = 1.0 if (p in KICK or p in SNARE) else 0.55
            groove[ba][slot] = min(1.0, groove[ba][slot] + w)
        elif guessed.get(ch) != "bass":
            per_bar[ba].append((a, b, p, v, ch))
    mx = max(energy) or 1
    energy = [round(v / mx, 3) for v in energy]
    for g in groove:
        top = max(g) or 1
        for k in range(grid):
            g[k] = round(g[k] / top, 3)

    chords = []
    pop_chords = (pop909 or {}).get("chords") or []
    for i in range(total_bars):
        lab = None
        if pop_chords:
            mid_beat = i * beats_per_bar + beats_per_bar / 2.0
            for s, e, name in pop_chords:
                if s <= mid_beat < e:
                    lab = name
                    break
        if not lab:
            lab = estimate_chord(per_bar[i])
        chords.append(lab)

    wins = []
    for bar0 in range(0, total_bars - bars + 1, hop):
        ta = t0 + bar0 * bar_sec
        tb = ta + bars * bar_sec
        wn = []
        for a, b, p, v, ch in notes:
            if not (ta <= a < tb):
                continue
            rel = a - ta
            slot = int(round(rel / bar_sec * grid)) * 1
            dur = max(1, int(round((min(b, tb) - a) / bar_sec * grid)))
            if slot >= bars * grid:
                continue
            wn.append({"slot": slot, "pitch": int(p),
                       "dur": min(dur, bars * grid - slot),
                       "vel": int(v),
                       "group": (guessed.get(ch) or group_of(p, ch, parsed["programs"], ch == 9))})
        if len(wn) < bars * 2:
            continue
        wins.append({
            "file": os.path.basename(path), "bar0": bar0, "bars": bars,
            "bpm": round(bpm, 2), "key": (pop909 or {}).get("key"),
            "meter": f"{beats_per_bar}/4",
            "chords": chords[bar0:bar0 + bars],
            "groove": [groove[i] for i in range(bar0, bar0 + bars)],
            "energy": energy[bar0:bar0 + bars],
            "notes": wn,
        })
    return wins


# ------------------------------------------------------------------ 入口

def collect_midis(root: str) -> list[str]:
    out = []
    for base, _dirs, files in os.walk(root):
        for f in files:
            if f.lower().endswith((".mid", ".midi")):
                out.append(os.path.join(base, f))
    return sorted(out)


def run(args) -> int:
    src = args.pop909 or args.midi
    if not src or not os.path.isdir(src):
        print("请用 --pop909 或 --midi 指定一个存在的目录")
        return 2
    files = collect_midis(src)
    if not files:
        print("目录里没有 .mid / .midi")
        return 2
    out = args.out or os.path.join("data", "datasets", os.path.basename(os.path.abspath(src)))
    os.makedirs(out, exist_ok=True)
    jl = os.path.join(out, "windows.jsonl")

    total, used, skipped, nnotes = 0, 0, 0, 0
    chord_known = chord_total = 0
    with open(jl, "w", encoding="utf-8") as f:
        for k, path in enumerate(files, 1):
            total += 1
            p9 = read_pop909(os.path.dirname(path)) if args.pop909 else None
            try:
                parsed = parse_smf(path)
            except Exception as e:  # noqa: BLE001
                skipped += 1
                if args.verbose:
                    print(f"  跳过 {os.path.basename(path)}: {e}")
                continue
            wins = build_windows(parsed, path, bars=args.bars, hop=args.hop, pop909=p9)
            if not wins:
                skipped += 1
                continue
            used += 1
            for w in wins:
                nnotes += len(w["notes"])
                for c in w["chords"]:
                    chord_total += 1
                    if chord_pcs(c):
                        chord_known += 1
                f.write(json.dumps(w, ensure_ascii=False) + "\n")
            if k % 100 == 0:
                print(f"  {k}/{len(files)} 首，窗口累计 {nnotes} 音")

    stats = {
        "source": os.path.abspath(src), "files": total, "used": used, "skipped": skipped,
        "windows": nnotes, "chordCoverage": round(chord_known / chord_total, 3) if chord_total else 0.0,
        "out": os.path.abspath(jl),
    }
    with open(os.path.join(out, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if used else 1


def show_stats(path: str) -> int:
    jl = path if path.endswith(".jsonl") else os.path.join(path, "windows.jsonl")
    if not os.path.isfile(jl):
        print("没有 windows.jsonl")
        return 2
    n = notes = 0
    bars = []
    groups = {}
    chord_ok = chord_all = 0
    groove_conf = []
    for line in open(jl, encoding="utf-8"):
        w = json.loads(line)
        n += 1
        notes += len(w["notes"])
        bars.append(w["bars"])
        for c in w.get("chords") or []:
            chord_all += 1
            if chord_pcs(c):
                chord_ok += 1
        for nt in w["notes"]:
            groups[nt["group"]] = groups.get(nt["group"], 0) + 1
        for g in w.get("groove") or []:
            groove_conf.append(max(g) if g else 0.0)
    if not n:
        print("数据集是空的")
        return 1
    print(json.dumps({
        "windows": n, "notes": notes,
        "notesPerWindow": round(notes / n, 1),
        "chordCoverage": round(chord_ok / chord_all, 3) if chord_all else 0.0,
        "groovePeakMedian": round(statistics.median(groove_conf), 3) if groove_conf else 0.0,
        "groups": dict(sorted(groups.items(), key=lambda kv: -kv[1])),
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MIDI → 条件训练窗口（自用）")
    ap.add_argument("--midi", help="散放 .mid 的目录")
    ap.add_argument("--pop909", help="POP909 根目录（每首歌一个文件夹）")
    ap.add_argument("--out", help="输出目录，默认 data/datasets/<输入目录名>")
    ap.add_argument("--bars", type=int, default=8)
    ap.add_argument("--hop", type=int, default=4)
    ap.add_argument("--stats", help="只统计某个已生成的数据集目录")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    if args.stats:
        return show_stats(args.stats)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())

