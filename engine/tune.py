"""智能修音 / 和声引擎（纯 numpy，无额外依赖）。

处理链（与商业修音插件同一思路，只是全部离线、可复算）：

  1. YIN（累积均值归一化差分）逐帧估基频，给出 f0 与"非周期度"
  2. 转半音刻度 → 中值平滑 → 切成"音符"（同音高连续段）
  3. 每个音符取中位音高，吸附到调式内最近音级（可调强度 / 最大修正量）
  4. 修正量按"修正速度"做一阶平滑，得到连续的移调比例曲线
  5. TD-PSOLA：以源音高标记为颗粒中心，按目标周期重排颗粒并 overlap-add，
     只改基频、不改谱包络 → 共振峰保留，不会变花栗鼠

和声 = 同一套 PSOLA，把每个音符按调式移若干音级（三度 / 五度 / 八度），
再叠微失谐与延迟错位，写成独立音轨（可单独调音量 / 声像 / 效果器）。
"""
from __future__ import annotations

import numpy as np

HOP = 240          # 5 ms @48k
WIN = 1536         # 32 ms 分析窗（够容纳 70 Hz 的两个周期）
FMIN = 70.0
FMAX = 1100.0

KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

SCALES = {
    "major": ("大调 Major", [0, 2, 4, 5, 7, 9, 11]),
    "minor": ("小调 Minor", [0, 2, 3, 5, 7, 8, 10]),
    "harmonic_minor": ("和声小调 Harmonic Minor", [0, 2, 3, 5, 7, 8, 11]),
    "dorian": ("多利亚 Dorian", [0, 2, 3, 5, 7, 9, 10]),
    "mixolydian": ("混合利底亚 Mixolydian", [0, 2, 4, 5, 7, 9, 10]),
    "pentatonic": ("大调五声 Pentatonic", [0, 2, 4, 7, 9]),
    "minor_pentatonic": ("小调五声 Minor Pentatonic", [0, 3, 5, 7, 10]),
}

# 和声声部预设：degrees = 相对原音的调式音级位移（+2 = 上三度，-3 = 下四度…）
HARMONY_PRESETS = {
    "up3":   {"label": "三度上", "degrees": 2, "pan": -0.45},
    "down3": {"label": "三度下", "degrees": -2, "pan": 0.45},
    "up5":   {"label": "五度上", "degrees": 4, "pan": 0.7},
    "down8": {"label": "八度下", "degrees": -7, "pan": 0.0},
}


# ---------------------------------------------------------------- 基础换算

def key_pc(key: str) -> int:
    k = str(key or "C").strip()
    if k in KEY_NAMES:
        return KEY_NAMES.index(k)
    for i, n in enumerate(KEY_NAMES):
        if k.lower() == n.lower():
            return i
    return 0


def scale_steps(scale: str) -> list[int]:
    s = SCALES.get(str(scale or "major").lower())
    return list(s[1]) if s else list(SCALES["major"][1])


def hz_to_midi(f: np.ndarray) -> np.ndarray:
    f = np.asarray(f, dtype=np.float32)
    out = np.full(f.shape, np.nan, dtype=np.float32)
    ok = f > 0
    out[ok] = 69.0 + 12.0 * np.log2(f[ok] / 440.0)
    return out


def snap_to_scale(midi: float, root: int, steps: list[int]) -> float:
    """把半音值吸附到调式内最近音级（保持八度）。"""
    rel = (midi - root) % 12.0
    best = min(steps, key=lambda s: abs(((rel - s + 6.0) % 12.0) - 6.0))
    delta = ((rel - best + 6.0) % 12.0) - 6.0
    return midi - delta


def diatonic_shift(midi: float, root: int, steps: list[int], degrees: int) -> float:
    """按调式音级位移（不是固定半音），保证和声永远在调内。"""
    rel = midi - root
    oct_i = int(np.floor(rel / 12.0))
    deg = rel - 12.0 * oct_i
    lo = min(range(len(steps)), key=lambda i: abs(steps[i] - deg))
    total = oct_i * len(steps) + lo + int(degrees)
    oct2, idx2 = divmod(total, len(steps))
    return root + 12.0 * oct2 + steps[idx2]


# ---------------------------------------------------------------- 音高检测

def _to_pitch_rate(x: np.ndarray, sr: int) -> tuple[np.ndarray, float]:
    """降采样到 ~8 kHz 再做基频检测：f0 ≤ 1.1 kHz，8 kHz 足够，速度提升约 8 倍。

    先做 31 抽头低通（避免高频折叠进基频带），再整数抽取。
    帧网格仍是 5 ms，与 48 kHz 下的 hop 一一对应。
    """
    if sr <= 12000:
        return x, float(sr)
    ds = int(round(sr / 8000.0))
    if ds < 2:
        return x, float(sr)
    h = np.hanning(4 * ds + 1).astype(np.float32)
    h /= float(h.sum())
    y = np.convolve(x, h, mode="same")
    return np.ascontiguousarray(y[::ds], dtype=np.float32), sr / float(ds)


def detect_f0(x: np.ndarray, sr: int = 48000, hop: int = HOP, win: int = WIN,
              fmin: float = FMIN, fmax: float = FMAX, thresh: float = 0.15,
              block: int = 512) -> tuple[np.ndarray, np.ndarray]:
    """YIN 基频估计。返回 (f0[Hz] 0 表示清音, 非周期度 0..1)。

    内部自动降采样到 8 kHz 计算，输出仍是 5 ms 一帧。
    """
    x = np.ascontiguousarray(np.asarray(x, dtype=np.float32).ravel())
    x, sr = _to_pitch_rate(x, int(sr))
    hop = max(1, int(round(hop * sr / 48000.0)))
    win = max(2 * hop, int(round(win * sr / 48000.0)))
    n = int(x.size)
    if n < win:
        return np.zeros(0, np.float32), np.ones(0, np.float32)
    nf = 1 + (n - win) // hop
    tau_min = max(2, int(sr / fmax))
    tau_max = min(win - 2, int(sr / fmin))
    if tau_max <= tau_min + 2:
        return np.zeros(nf, np.float32), np.ones(nf, np.float32)

    nfft = 1 << int(np.ceil(np.log2(2 * win)))
    wf = np.hanning(win + 1)[:-1].astype(np.float32)
    f0 = np.zeros(nf, np.float32)
    ap = np.ones(nf, np.float32)
    rms = np.zeros(nf, np.float32)
    base = np.arange(win, dtype=np.int64)

    for b0 in range(0, nf, block):
        b1 = min(nf, b0 + block)
        idx = (b0 * hop) + base[None, :] + hop * np.arange(b1 - b0, dtype=np.int64)[:, None]
        fr = x[idx] * wf

        F = np.fft.rfft(fr, nfft, axis=1)
        ac = np.fft.irfft(F * np.conj(F), nfft, axis=1)[:, : tau_max + 2].astype(np.float32)

        cs = np.concatenate(
            [np.zeros((fr.shape[0], 1), np.float32),
             np.cumsum(fr * fr, axis=1, dtype=np.float32)], axis=1)
        tt = np.arange(tau_max + 2, dtype=np.int64)
        e1 = cs[:, win - tt]
        e2 = cs[:, win][:, None] - cs[:, tt]
        diff = np.maximum(e1 + e2 - 2.0 * ac, 0.0).astype(np.float32)

        csum = np.cumsum(diff[:, 1:], axis=1)
        cmnd = np.ones_like(diff)
        k = np.arange(1, diff.shape[1], dtype=np.float32)
        cmnd[:, 1:] = diff[:, 1:] * k / np.maximum(csum, 1e-9)

        band = cmnd[:, tau_min: tau_max + 1]
        has = (band < thresh).any(axis=1)
        first = np.argmax(band < thresh, axis=1)
        kk = min(80, band.shape[1])
        gi = first[:, None] + np.arange(kk, dtype=np.int64)[None, :]
        np.clip(gi, 0, band.shape[1] - 1, out=gi)
        sel = np.take_along_axis(band, gi, axis=1).argmin(axis=1)
        t_all = np.argmin(band, axis=1)
        t_sel = np.where(has, first + sel, t_all) + tau_min

        rows = np.arange(b1 - b0)
        ap_b = cmnd[rows, t_sel]
        rms_b = np.sqrt(np.maximum(cs[:, win] / win, 1e-12))

        ti = np.clip(t_sel, 2, tau_max - 1)
        a_ = cmnd[rows, ti - 1]
        b_ = cmnd[rows, ti]
        c_ = cmnd[rows, ti + 1]
        den = a_ - 2.0 * b_ + c_
        sh = np.where(np.abs(den) > 1e-9, 0.5 * (a_ - c_) / den, 0.0)
        sh = np.clip(sh, -0.5, 0.5)
        tau = ti.astype(np.float32) + sh
        f0[b0:b1] = (sr / np.maximum(tau, 1e-6)).astype(np.float32)
        ap[b0:b1] = ap_b.astype(np.float32)
        rms[b0:b1] = rms_b.astype(np.float32)

    gate = max(1.5e-3, float(np.percentile(rms, 92)) * 0.06) if nf else 1.5e-3
    voiced = (ap < 0.32) & (rms > gate)
    f0 = np.where(voiced, f0, 0.0).astype(np.float32)
    ap = np.where(voiced, ap, 1.0).astype(np.float32)
    return f0, ap


def _smooth_midi(midi: np.ndarray, k: int = 5) -> np.ndarray:
    """半音曲线的滑动中值（忽略 NaN），抑制八度抖动。"""
    n = len(midi)
    if n == 0:
        return midi
    if n < k:
        return midi.copy()
    half = k // 2
    pad = np.pad(midi, (half, half), mode="edge")
    sw = np.lib.stride_tricks.sliding_window_view(pad, k)
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        med = np.nanmedian(sw, axis=-1)
    out = np.where(np.isfinite(midi), med, np.nan).astype(np.float32)
    return out


def segment_notes(midi: np.ndarray, hop: int = HOP, sr: int = 48000,
                  min_frames: int = 8) -> list[dict]:
    """把逐帧半音曲线切成音符段；太短的段丢弃（多半是检测毛刺）。"""
    n = len(midi)
    notes: list[dict] = []
    i = 0
    while i < n:
        if not np.isfinite(midi[i]):
            i += 1
            continue
        j = i
        hist: list[float] = [float(midi[i])]
        while j + 1 < n and np.isfinite(midi[j + 1]):
            ref = float(np.median(hist[-7:]))
            if abs(float(midi[j + 1]) - ref) > 0.7:
                break
            j += 1
            hist.append(float(midi[j]))
        if j - i + 1 >= min_frames:
            notes.append({
                "i0": i, "i1": j + 1,
                "t0": round(i * hop / sr, 3),
                "t1": round((j + 1) * hop / sr, 3),
                "midi": float(np.median(hist)),
                "frames": j - i + 1,
            })
        i = j + 1

    # 合并被一格清音打断的同一个音
    merged: list[dict] = []
    for nt in notes:
        if merged:
            p = merged[-1]
            gap = nt["i0"] - p["i1"]
            if gap <= 4 and abs(nt["midi"] - p["midi"]) < 0.25:
                p["i1"] = nt["i1"]
                p["t1"] = nt["t1"]
                p["frames"] += nt["frames"]
                p["midi"] = float(np.median([p["midi"], nt["midi"]]))
                continue
        merged.append(dict(nt))
    return merged


def guess_key(midi: np.ndarray, notes: list[dict]) -> tuple[str, str, float]:
    """按音符时长加权统计，猜最可能的调性与音阶。"""
    if not notes:
        return "C", "major", 0.0
    best = ("C", "major", -1e9)
    for name, (_label, steps) in SCALES.items():
        if len(steps) < 5:
            continue
        for r in range(12):
            score = 0.0
            for nt in notes:
                rel = (nt["midi"] - r) % 12.0
                d = min(abs(((rel - s + 6.0) % 12.0) - 6.0) for s in steps)
                score += nt["frames"] * (1.0 if d < 0.5 else -0.6)
            w = max(nt["frames"] for nt in notes)
            score /= max(w, 1)
            if score > best[2]:
                best = (KEY_NAMES[r], name, score)
    return best


# ---------------------------------------------------------------- PSOLA

def _clip_period(p: float, sr: int) -> float:
    return float(np.clip(p, 0.0012 * sr, 0.02 * sr))


def psola(x: np.ndarray, sr: int, f0: np.ndarray, corr_cents: np.ndarray,
          hop: int = HOP) -> np.ndarray:
    """时不变的 TD-PSOLA 移调。

    x         : [n] 或 [n, ch]
    f0        : 逐帧基频（0 = 清音）
    corr_cents: 逐帧移调量（音分）
    返回同长度音频；共振峰（谱包络）不变。
    """
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        x = x[:, None]
    n, nch = x.shape
    nf = 0 if f0 is None else len(f0)
    if n < 64 or nf == 0:
        return x.copy()

    # 1) 源音高标记
    marks: list[int] = []
    periods: list[float] = []
    t = 0.0
    while t < n:
        i = int(t)
        fi = min(i // hop, nf - 1)
        p = sr / f0[fi] if f0[fi] > 0 else 0.005 * sr
        p = _clip_period(p, sr)
        marks.append(i)
        periods.append(p)
        t += p
    if len(marks) < 4:
        return x.copy()
    marks_a = np.asarray(marks, dtype=np.int64)
    periods_a = np.asarray(periods, dtype=np.float32)

    # 2) 逐输出标记：按目标周期推进，取最近的源标记做颗粒
    grains: list[tuple[int, int, int]] = []
    o = 0.0
    while o < n:
        s = int(o)
        fi = min(s // hop, nf - 1)
        f = float(f0[fi])
        p_src = _clip_period(sr / f if f > 0 else 0.005 * sr, sr)
        ratio = 2.0 ** (float(corr_cents[fi]) / 1200.0) if f > 0 else 1.0
        ratio = float(np.clip(ratio, 0.25, 4.0))
        T = p_src / ratio
        mi = int(np.searchsorted(marks_a, s))
        mi = min(max(mi, 0), len(marks_a) - 1)
        if mi > 0 and abs(int(marks_a[mi - 1]) - s) < abs(int(marks_a[mi]) - s):
            mi -= 1
        half = int(round(float(periods_a[mi])))
        grains.append((int(round(o)), int(marks_a[mi]) - half, 2 * half + 1))
        o += max(T, 0.0012 * sr)

    # 3) overlap-add（窗口按完整的半个周期取，源与目标相位一致）
    m = n + int(0.05 * sr)
    out = np.zeros((m, nch), dtype=np.float32)
    wsum = np.zeros(m, dtype=np.float32)
    cache: dict[int, np.ndarray] = {}
    for op, st, length in grains:
        if length < 8:
            continue
        w = cache.get(length)
        if w is None:
            w = np.hanning(length).astype(np.float32)
            cache[length] = w
            if len(cache) > 64:
                cache.clear()
                cache[length] = w
        s0 = max(0, st)
        s1 = min(n, st + length)
        if s1 <= s0:
            continue
        o0 = op + (s0 - st)
        if o0 >= m:
            continue
        take = min(s1 - s0, m - o0)
        if take < 8:
            continue
        s1 = s0 + take
        w0 = s0 - st
        ww = w[w0:w0 + take]
        out[o0:o0 + take] += x[s0:s1] * ww[:, None]
        wsum[o0:o0 + take] += ww

    out /= np.maximum(wsum, 1e-4)[:, None]
    return out[:n]


def grain_shift(x: np.ndarray, sr: int, f0: np.ndarray, corr_cents: np.ndarray,
                hop: int = HOP) -> np.ndarray:
    """音高同步的颗粒重采样移调（大幅移调用）。

    与 psola 的区别：颗粒按比例重采样后再按"目标周期"重排，因此任意音程都不会
    出现颗粒间隙；代价是共振峰随音高一起移动（降八度会更厚、升八度会更细），
    正好适合"另一个声部"的和声定位。小幅修正请用 psola（保共振峰）。
    """
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        x = x[:, None]
    n, nch = x.shape
    nf = 0 if f0 is None else len(f0)
    if n < 64 or nf == 0:
        return x.copy()

    marks: list[int] = []
    periods: list[float] = []
    t = 0.0
    while t < n:
        i = int(t)
        fi = min(i // hop, nf - 1)
        p = _clip_period(sr / f0[fi] if f0[fi] > 0 else 0.005 * sr, sr)
        marks.append(i)
        periods.append(p)
        t += p
    if len(marks) < 4:
        return x.copy()
    marks_a = np.asarray(marks, dtype=np.int64)
    periods_a = np.asarray(periods, dtype=np.float32)

    m = n + int(0.06 * sr)
    out = np.zeros((m, nch), dtype=np.float32)
    wsum = np.zeros(m, dtype=np.float32)

    # 1) 先规划所有颗粒，保证窗口/重采样索引可以按尺寸缓存
    plan: list[tuple[int, int, int, int]] = []
    o = 0.0
    while o < n:
        s = int(o)
        fi = min(s // hop, nf - 1)
        f = float(f0[fi])
        p_src = _clip_period(sr / f if f > 0 else 0.005 * sr, sr)
        ratio = 2.0 ** (float(corr_cents[fi]) / 1200.0) if f > 0 else 1.0
        ratio = float(np.clip(ratio, 0.2, 5.0))

        mi = int(np.searchsorted(marks_a, s))
        mi = min(max(mi, 0), len(marks_a) - 1)
        if mi > 0 and abs(int(marks_a[mi - 1]) - s) < abs(int(marks_a[mi]) - s):
            mi -= 1
        q = max(16, int(round(float(periods_a[mi]) / 4.0)) * 4)   # 4 采样量化，控制缓存规模
        l_src = 4 * q
        l_out = max(16, int(round(l_src / ratio)))
        plan.append((int(round(o)), int(marks_a[mi]) - l_src // 2, l_src, l_out))
        o += max(q / ratio, 0.0012 * sr)

    # 2) 逐颗粒重采样 + overlap-add
    cache: dict[tuple[int, int], tuple] = {}
    for op, st, l_src, l_out in plan:
        if op >= m:
            break
        key = (l_src, l_out)
        ent = cache.get(key)
        if ent is None:
            pos = np.linspace(0.0, l_src - 1.0, l_out, dtype=np.float32)
            i0 = np.clip(np.floor(pos).astype(np.int64), 0, l_src - 2)
            fr = (pos - i0).astype(np.float32)[:, None]
            w = np.hanning(l_out + 2)[1:-1].astype(np.float32)
            ent = (i0, (1.0 - fr).astype(np.float32), fr, w)
            if len(cache) > 192:
                cache.clear()
            cache[key] = ent
        i0, w0, w1, w = ent

        if st >= 0 and st + l_src <= n:
            seg = x[st:st + l_src]
        else:
            seg = np.zeros((l_src, nch), dtype=np.float32)
            s0, s1 = max(0, st), min(n, st + l_src)
            if s1 > s0:
                seg[s0 - st:s1 - st] = x[s0:s1]

        take = min(l_out, m - op)
        if take < 8:
            break
        grain = seg[i0[:take]] * w0[:take] + seg[i0[:take] + 1] * w1[:take]
        out[op:op + take] += grain * w[:take, None]
        wsum[op:op + take] += w[:take]

    out /= np.maximum(wsum, 1e-4)[:, None]
    return out[:n]


# ---------------------------------------------------------------- 修音

def _onepole(target: np.ndarray, tau_ms: float, hop: int, sr: int) -> np.ndarray:
    """一阶平滑（模拟 Retune Speed 的滑音过渡，不做硬切）。"""
    a = 1.0 - float(np.exp(-hop / max(tau_ms, 1.0) * 1000.0 / sr))
    a = float(np.clip(a, 1e-3, 1.0))
    out = np.empty_like(target)
    v = 0.0
    for i in range(len(target)):
        v += a * (float(target[i]) - v)
        out[i] = v
    return out


def _center_smooth(v: np.ndarray, k: int) -> np.ndarray:
    """零相位移窗平滑（不会像一阶滤波那样滞后，用来抓"慢漂移"）。"""
    v = np.asarray(v, np.float32)
    k = int(k)
    if k <= 1 or v.size == 0:
        return v.copy()
    pad = k // 2
    ext = np.concatenate([np.full(pad, v[0], np.float32), v, np.full(pad, v[-1], np.float32)])
    ker = np.ones(k, np.float64) / k
    return np.convolve(ext, ker, mode="valid")[: v.size].astype(np.float32)


def analyze(x: np.ndarray, sr: int = 48000) -> dict:
    """音高分析（供界面画曲线 / 自动判调）。"""
    mono = np.asarray(x, np.float32).mean(axis=1) if np.asarray(x).ndim > 1 else np.asarray(x, np.float32)
    f0, ap = detect_f0(mono, sr)
    midi = hz_to_midi(f0)
    midi_s = _smooth_midi(midi)
    notes = segment_notes(midi_s, HOP, sr)
    kname, sname, score = guess_key(midi_s, notes)
    return {
        "f0": f0, "ap": ap, "midi": midi_s, "raw_midi": midi,
        "notes": notes, "hop": HOP, "sr": sr,
        "duration": len(mono) / float(sr),
        "key": kname, "scale": sname, "key_score": float(score),
    }


def _shift(x: np.ndarray, sr: int, f0: np.ndarray, corr: np.ndarray) -> np.ndarray:
    """按移调量大小自动选算法：≤450 音分用 PSOLA（保共振峰），更大用颗粒重采样。"""
    if f0.size == 0:
        return psola(x, sr, f0, corr)
    v = f0 > 0
    c = float(np.median(np.abs(corr[v]))) if np.any(v) else 0.0
    return grain_shift(x, sr, f0, corr) if c > 450.0 else psola(x, sr, f0, corr)


def tune(x: np.ndarray, sr: int, key: str = "C", scale: str = "major",
         strength: float = 1.0, speed_ms: float = 25.0,
         max_cents: float = 100.0, key_auto: bool = False) -> tuple[np.ndarray, dict]:
    """音高修正。返回 (修音后音频, 统计信息)。"""
    an = analyze(x, sr)
    f0 = an["f0"]
    notes = an["notes"]
    if key_auto or not key or key == "auto":
        key, scale = an["key"], an["scale"]
    root = key_pc(key)
    steps = scale_steps(scale)

    nf = len(f0)
    corr = np.zeros(nf, np.float32)
    detail = []

    # 长音内部的"慢漂移"：一个音拖 2 秒越唱越高是常见毛病，只按音符中值整体搬一次修正不了。
    # 这里用 250ms 一阶平滑取出音高曲线的慢变化，在音符内部再减掉它（颤音是快变化，不受影响）。
    okm = np.isfinite(an["midi"])
    if np.any(okm):
        idxm = np.arange(nf)
        filled = np.interp(idxm, idxm[okm], np.asarray(an["midi"])[okm]).astype(np.float32)
    else:
        filled = np.zeros(nf, np.float32)
    midi_slow = _center_smooth(filled, 41)  # ≈205 ms 零相位平滑

    for nt in notes:
        tgt = snap_to_scale(nt["midi"], root, steps)
        cents = (tgt - nt["midi"]) * 100.0 * float(strength)
        cents = float(np.clip(cents, -abs(max_cents), abs(max_cents)))
        seg = np.full(nt["i1"] - nt["i0"], cents, np.float32)
        if nt["i1"] - nt["i0"] > 24:  # 短于 120ms 的音不做漂移修正，免得被相邻音带跑
            drift = (midi_slow[nt["i0"]:nt["i1"]] - float(nt["midi"])) * 100.0 * float(strength)
            drift = np.clip(drift, -120.0, 120.0)
            seg = seg - drift
        corr[nt["i0"]:nt["i1"]] = seg
        nt["target"] = tgt
        nt["cents"] = cents
        detail.append({"t0": nt["t0"], "t1": nt["t1"], "from": round(nt["midi"], 2),
                       "to": round(nt["midi"] + cents / 100.0, 2), "cents": round(cents, 1),
                       "drift": round(float(np.max(np.abs(seg - cents))), 1)})

    corr = _onepole(corr, speed_ms, HOP, sr)
    # 清音（气声、齿音、换气）不动，避免把呼吸也拉成音高
    corr = np.where(f0 > 0, corr, 0.0).astype(np.float32)
    y = _shift(x, sr, f0, corr)

    moved = [abs(d["cents"]) for d in detail if abs(d["cents"]) > 1.0]
    info = {
        "key": key, "scale": scale, "notes": len(notes),
        "corrected": len(moved),
        "avg_cents": round(float(np.mean(moved)), 1) if moved else 0.0,
        "max_cents": round(float(np.max(moved)), 1) if moved else 0.0,
        "drift_notes": len([d for d in detail if d.get("drift", 0) > 1.0]),
        "detail": detail[:400],
        "detected_key": an["key"], "detected_scale": an["scale"],
    }
    return y, info


# ---------------------------------------------------------------- 和声

def harmony(x: np.ndarray, sr: int, key: str = "C", scale: str = "major",
            voices: list[dict] | None = None, key_auto: bool = False,
            detune_cents: float = 7.0, delay_ms: float = 14.0) -> tuple[list[dict], dict]:
    """按调式生成和声声部。每条返回独立音频（可单独 pan / gain）。"""
    an = analyze(x, sr)
    f0 = an["f0"]
    notes = an["notes"]
    if key_auto or not key or key == "auto":
        key, scale = an["key"], an["scale"]
    root = key_pc(key)
    steps = scale_steps(scale)
    nf = len(f0)
    if not notes:
        return [], {"key": key, "scale": scale, "voices": 0}

    out: list[dict] = []
    for i, v in enumerate(voices or []):
        preset_key = v.get("id") or "up3"
        preset = HARMONY_PRESETS.get(preset_key, HARMONY_PRESETS["up3"])
        degrees = int(v.get("degrees", preset["degrees"]))
        sign = 1 if i % 2 == 0 else -1
        det_v = v.get("detune")
        detune = (float(det_v) if det_v is not None else detune_cents) * sign
        dly_v = v.get("delay_ms")
        dly = float(dly_v) if dly_v is not None else delay_ms
        corr = np.zeros(nf, np.float32)
        for nt in notes:
            tgt = diatonic_shift(nt["midi"], root, steps, degrees)
            corr[nt["i0"]:nt["i1"]] = (tgt - nt["midi"]) * 100.0 + detune
        corr = _onepole(corr, 15.0, HOP, sr)
        corr = np.where(f0 > 0, corr, 0.0).astype(np.float32)
        y = _shift(x, sr, f0, corr)

        d = int(max(0.0, dly) * sr / 1000.0)
        if d > 0:
            y = np.concatenate([np.zeros((d, y.shape[1]), np.float32), y[: max(0, y.shape[0] - d)]], axis=0)

        out.append({
            "id": preset_key,
            "name": v.get("name") or preset["label"],
            "audio": y,
            "pan": float(v.get("pan", preset["pan"])),
            "gain": float(v.get("gain", 0.6)),
            "degrees": degrees,
            "detune": detune,
        })
    return out, {"key": key, "scale": scale, "voices": len(out), "notes": len(notes)}


# ---------------------------------------------------------------- 界面用信息

def info() -> dict:
    return {
        "available": True,
        "keys": KEY_NAMES,
        "scales": [{"id": k, "label": v[0]} for k, v in SCALES.items()],
        "harmony": [{"id": k, "label": v["label"], "degrees": v["degrees"], "pan": v["pan"]}
                    for k, v in HARMONY_PRESETS.items()],
        "engine": "YIN + 音符吸附 + TD-PSOLA（离线，保共振峰）",
    }
