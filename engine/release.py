"""发行前检查 + 结尾淡入淡出。

平台（抖音 / 网易云 / QQ 音乐等）上传时最常见的拒收理由就是「音频结尾有明显截断感」，
所以这里做两件事：

    analyze(y, sr)      -> 一整套客观指标 + 淡出建议秒数 + 问题清单
    apply_end(y, sr, …) -> 按秒数做淡入 / 淡出 / 尾部补静音

只用 numpy，不引第三方 DSP 库。响度用 K-weighting 的近似曲线（FFT 频域加权），
数值和真 LUFS 有零点几到一 dB 的偏差，够用来判断“要不要压一下”。
"""
from __future__ import annotations

import numpy as np

CLIP_LEVEL = 0.999          # 削顶判定阈值（样本绝对值）
SILENCE_DB = -50.0          # 低于这个算静音


def _db(x: float) -> float:
    return 20.0 * np.log10(max(float(x), 1e-9))


def _rms(x: np.ndarray) -> float:
    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def _mono(y: np.ndarray) -> np.ndarray:
    if y.ndim == 2:
        return y.mean(axis=1).astype(np.float32, copy=False)
    return y.astype(np.float32, copy=False)


def true_peak(y: np.ndarray, factor: int = 4) -> float:
    """真峰值近似：只在接近峰值的片段上做 4 倍插值（快，且不会显著低估数字间过载）。"""
    m = _mono(y)
    if m.size < 4:
        return float(np.max(np.abs(m))) if m.size else 0.0
    peak = float(np.max(np.abs(m)))
    if peak <= 0.0:
        return 0.0
    hot = np.flatnonzero(np.abs(m) > peak * 0.7)
    best = peak
    if hot.size == 0 or hot.size > 200_000:          # 全曲都很满 → 退回整段插值
        hot = np.arange(0, m.size, max(1, m.size // 200_000))
    # 峰值附近各取 ±3 个样本，逐个短窗口 4 倍插值
    for c in hot[::max(1, hot.size // 500)]:
        s = max(0, c - 3)
        seg = m[s: min(m.size, c + 4)]
        if seg.size < 2:
            continue
        idx = np.arange(0, seg.size - 1, 1.0 / factor)
        best = max(best, float(np.max(np.abs(np.interp(idx, np.arange(seg.size), seg)))))
    return best


def lufs(y: np.ndarray, sr: int) -> float:
    """积分响度近似（K-weighting + 400ms 分块 + 门限）。返回 -inf 表示全程静音。"""
    m = _mono(y).astype(np.float64)
    if sr > 30000:                          # 降采样到 ~24k 再算，K 加权只到 20 kHz，精度够、速度快一倍
        hi = m[1::2]
        if hi.size < m[0::2].size:          # 奇数长度时补一个，保持长度对齐
            hi = np.append(hi, m[-1])
        m = (m[0::2] + hi) * 0.5
        sr = sr // 2
    n = m.size
    if n < sr // 4:
        return float("-inf")
    spec = np.fft.rfft(m)
    f = np.fft.rfftfreq(n, 1.0 / sr)
    hp = (f ** 2) / (f ** 2 + 38.0 ** 2 + 1e-9)                 # ~38 Hz 高通
    shelf = 1.0 + (10 ** (4.0 / 20) - 1.0) * (f ** 2 / (f ** 2 + 1500.0 ** 2))
    z = np.fft.irfft(spec * hp * shelf, n)
    block = max(1, int(sr * 0.4))
    step = max(1, block // 4)
    ms = []
    for i in range(0, n - block + 1, step):
        ms.append(np.mean(np.square(z[i:i + block])))
    if not ms:
        ms = [np.mean(np.square(z))]
    ms = np.asarray(ms, dtype=np.float64)
    loud = -0.691 + 10.0 * np.log10(np.maximum(ms, 1e-12))
    keep = ms[loud > -70.0]
    if keep.size:
        kl = -0.691 + 10.0 * np.log10(np.maximum(keep, 1e-12))
        keep = keep[kl > (kl.max() - 10.0)]
    if keep.size == 0:
        return float("-inf")
    return float(-0.691 + 10.0 * np.log10(max(float(np.mean(keep)), 1e-12)))


def silence_edges(y: np.ndarray, sr: int) -> tuple[float, float]:
    """返回 (开头静音秒数, 结尾静音秒数)，阈值 -50 dBFS。"""
    m = np.abs(_mono(y))
    thr = 10 ** (SILENCE_DB / 20)
    nz = np.flatnonzero(m > thr)
    if nz.size == 0:
        dur = m.size / float(sr)
        return dur, 0.0
    head = nz[0] / float(sr)
    tail = (m.size - 1 - nz[-1]) / float(sr)
    return float(head), float(tail)


def end_profile(y: np.ndarray, sr: int) -> dict:
    """把结尾最后 0.5 秒按 50ms 分格量一遍电平，找出“哪一刀砍下去”。

    这一步是整个检查的核心：只看最后一个样本会被“末尾补的 0.1 s 静音”骗过去，
    只看整体衰减又会被“前面 5 秒本来就很响”冲淡。分格看最大落差最接近听感。
    """
    m = _mono(y)
    w = max(1, int(sr * 0.05))
    if m.size < w * 2:
        return {"end": m.size, "trailing": 0.0, "levels": [], "max_drop": 0.0,
                "pre_level": -120.0, "rms_db": -120.0}
    thr = 10 ** (SILENCE_DB / 20)
    nz = np.flatnonzero(np.abs(m) > thr)
    if nz.size == 0:
        return {"end": m.size, "trailing": m.size / float(sr), "levels": [],
                "max_drop": 0.0, "pre_level": -120.0, "rms_db": -120.0}
    end = int(nz[-1]) + 1                       # 最后一个有声样本之后
    trailing = (m.size - end) / float(sr)
    levels = []
    for k in range(10):                         # 往回 0.5 s
        hi_i = end - k * w
        lo_i = max(0, hi_i - w)
        if hi_i <= 0:
            break
        levels.append(round(_db(_rms(m[lo_i:hi_i])), 1))
    # levels[0] 是最贴近结尾的一格；落差 = 前一格 - 后一格
    max_drop = 0.0
    pre_level = levels[0] if levels else -120.0
    for k in range(len(levels) - 1):
        d = levels[k + 1] - levels[k]
        if d > max_drop and levels[k + 1] > -45.0:   # 只算“本来听得见”的那一刀
            max_drop = d
            pre_level = levels[k + 1]
    return {"end": end, "trailing": trailing, "levels": levels,
            "max_drop": round(max_drop, 1), "pre_level": pre_level,
            "rms_db": levels[0] if levels else -120.0,
            "last_peak": float(np.max(np.abs(m[max(0, end - int(sr * 0.005)):end])))}


def end_analysis(y: np.ndarray, sr: int) -> dict:
    """结尾是否“听着像被掐断”。"""
    p = end_profile(y, sr)
    m = _mono(y)
    ref = _db(_rms(m[max(0, p["end"] - int(sr * 5.0)):p["end"]])) if p["end"] > 0 else -120.0
    abrupt = p["trailing"] < 0.25 and (p["max_drop"] > 15.0 or p["rms_db"] > -42.0)
    return {
        "rms_db": round(p["rms_db"], 1),
        "ref_db": round(ref, 1),
        "decay_db": round(ref - p["rms_db"], 1),
        "prev_rms_db": round(ref, 1),
        "max_drop": p["max_drop"],
        "pre_level": round(p["pre_level"], 1),
        "last_peak": round(p.get("last_peak", 0.0), 4),
        "abrupt": bool(abrupt),
        "trailing": round(p["trailing"], 2),
    }


def suggest_fade(y: np.ndarray, sr: int, lo: float = 1.0, hi: float = 6.0) -> float:
    """按结尾的实际音量，建议一个淡出秒数（0 表示本来就已静下来）。

    切得越响，需要的淡出越长：结尾停在 -40 dB 只要 1.5 s 就很自然，
    停在 -6 dB（正在唱副歌时被切）就得 5 s 才听不出刀口。
    """
    p = end_profile(y, sr)
    if p["trailing"] >= 0.6:                # 本来就有 0.6 s 以上静音，平台不会挑
        return 0.0
    if not p["levels"]:
        return 0.0
    level = max(p["pre_level"], p["rms_db"])
    if level >= -9.0:
        sec = 5.0
    elif level >= -18.0:
        sec = 4.0
    elif level >= -30.0:
        sec = 3.0
    elif level >= -42.0:
        sec = 2.0
    else:
        sec = 1.5
    return float(round(min(hi, max(lo, sec)) * 2) / 2)


def analyze(y: np.ndarray, sr: int) -> dict:
    """完整检查。y 为 float32/float64 的 (n,) 或 (n,2)。"""
    if y is None or len(y) == 0:
        return {"ok": False, "error": "没有音频"}
    m = _mono(y)
    dur = m.size / float(sr)
    peak = float(np.max(np.abs(m)))
    tp = true_peak(y)
    clip = int(np.count_nonzero(np.abs(m) >= CLIP_LEVEL))
    dc = float(np.mean(m))
    head, tail = silence_edges(y, sr)
    end = end_analysis(y, sr)
    lu = lufs(y, sr)
    fade = suggest_fade(y, sr)
    issues: list[dict] = []
    if end["abrupt"]:
        issues.append({"key": "end_cut", "level": "err",
                       "text": f"结尾有截断感（最后 20ms 还有 {end['rms_db']} dBFS），平台会拒收；"
                               f"建议加 {fade or 3:.1f} s 淡出"})
    if clip > 0:
        issues.append({"key": "clip", "level": "warn",
                       "text": f"{clip} 个样本削顶（≥{CLIP_LEVEL}），建议把母带音量降 1–2 dB 或压限更狠一点"})
    if tp > 1.0:
        issues.append({"key": "tp", "level": "warn",
                       "text": f"真峰值 {_db(tp):.1f} dBTP 超过 0 dBFS，转成 MP3/AAC 后可能爆音"})
    if lu > -8.0:
        issues.append({"key": "loud", "level": "warn",
                       "text": f"响度约 {lu:.1f} LUFS，偏响；平台会压回来，留 1–2 dB 余量更好"})
    if lu < -20.0 and lu != float("-inf"):
        issues.append({"key": "quiet", "level": "info",
                       "text": f"响度约 {lu:.1f} LUFS，偏小；手机外放会显得没劲"})
    if head > 1.5:
        issues.append({"key": "head", "level": "info",
                       "text": f"开头有 {head:.1f} s 静音，上传后听众会以为没开始（可裁掉）"})
    if abs(dc) > 0.004:
        issues.append({"key": "dc", "level": "info",
                       "text": f"有直流偏移 {dc:+.4f}，导出前建议高通 20–30 Hz"})
    return {
        "ok": True,
        "duration": round(dur, 2),
        "peak_db": round(_db(peak), 1),
        "true_peak_db": round(_db(tp), 1),
        "lufs": round(lu, 1) if lu != float("-inf") else None,
        "clip": clip,
        "dc": round(dc, 5),
        "head_silence": round(head, 2),
        "tail_silence": round(tail, 2),
        "end": end,
        "fade_suggest": fade,
        "issues": issues,
    }


def apply_end(y: np.ndarray, sr: int, fade_in: float = 0.0, fade_out: float = 0.0,
              tail: float = 0.0, curve: str = "cos") -> np.ndarray:
    """在混音结尾做淡出（余弦 S 曲线更接近人耳听感），再补一段静音。"""
    out = np.array(y, dtype=np.float32, copy=True)
    n = out.shape[0]
    if n == 0:
        return out
    tail_shape = out.shape[1:]

    def ramp(length: int, rising: bool) -> np.ndarray:
        t = np.linspace(0.0, 1.0, length, dtype=np.float32)
        if curve == "linear":
            g = t if rising else 1.0 - t
        else:                                   # cos：0→1 平滑过渡（S 曲线）
            g = (0.5 - 0.5 * np.cos(np.pi * t)) if rising else (0.5 + 0.5 * np.cos(np.pi * t))
        return g.reshape((length,) + (1,) * len(tail_shape))

    fo = min(int(round(max(0.0, fade_out) * sr)), n)
    if fo > 0:
        out[n - fo:] *= ramp(fo, rising=False)
    fi = min(int(round(max(0.0, fade_in) * sr)), n)
    if fi > 0:
        out[:fi] *= ramp(fi, rising=True)
    t = int(round(max(0.0, tail) * sr))
    if t > 0:
        pad = np.zeros((t,) + out.shape[1:], dtype=np.float32)
        out = np.concatenate([out, pad], axis=0)
    return out


def make_end(y: np.ndarray, sr: int, spec: dict | None) -> tuple[np.ndarray, dict]:
    """按前端/接口传来的 end 配置处理，auto=True 时自动算淡出时长。"""
    spec = spec or {}
    if not spec or spec.get("on") is False:
        return y, {"applied": False}
    auto = bool(spec.get("auto", True))
    try:
        fade_in = float(spec.get("fadeIn", 0.0) or 0.0)
    except (TypeError, ValueError):
        fade_in = 0.0
    try:
        tail = float(spec.get("tail", 0.3) or 0.0)
    except (TypeError, ValueError):
        tail = 0.3
    fade_in = max(0.0, min(10.0, fade_in))
    tail = max(0.0, min(3.0, tail))
    if auto:
        fade_out = suggest_fade(y, sr)
    else:
        try:
            fade_out = float(spec.get("fadeOut", 3.0) or 0.0)
        except (TypeError, ValueError):
            fade_out = 3.0
        fade_out = max(0.0, min(20.0, fade_out))
    curve = "linear" if str(spec.get("curve")) == "linear" else "cos"
    out = apply_end(y, sr, fade_in=fade_in, fade_out=fade_out, tail=tail, curve=curve)
    return out, {"applied": True, "fade_in": round(fade_in, 2), "fade_out": round(fade_out, 2),
                 "tail": round(tail, 2), "curve": curve}
