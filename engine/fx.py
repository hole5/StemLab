"""效果器：每轨插入链（EQ / 压缩 / 饱和 / 延迟 / 混响发送）+ 混响总线 + 母带限幅。

纯 numpy 实现，不依赖 scipy；参数与前端 Web Audio 的节点一一对应，
所以"边听边调"和"导出成品"是同一套数值。
"""
from __future__ import annotations

import math

import numpy as np

# 与前端约定死的固定分频点（Hz）：低架 / 高架
LOW_SHELF_HZ = 180.0
HIGH_SHELF_HZ = 6000.0

DEFAULT_TRACK_FX = {
    "eq": {"on": False, "hp": 30.0, "low": 0.0, "mid": 0.0, "midF": 1200.0, "midQ": 1.0, "high": 0.0},
    "comp": {"on": False, "thr": -18.0, "ratio": 3.0, "att": 8.0, "rel": 120.0, "makeup": 0.0},
    "sat": {"on": False, "drive": 0.3, "mix": 0.3},
    "dly": {"on": False, "time": 250.0, "fb": 0.25, "mix": 0.15},
    "rev": {"on": False, "send": 0.25},
}

DEFAULT_MASTER_FX = {
    "limiter": {"on": True, "ceiling": -1.0, "release": 120.0},
    "rev": {"size": 2.2, "damp": 0.45, "return": 0.9},
    # 人味链默认关：新建工程先给你"文件原声"，要染色自己开。
    # 以前默认开，导致刚导入的歌听起来就和播放器不一样（磁带饱和 + 底噪 + 抖晃）。
    "tape": {"on": False, "drive": 0.25, "wow": 0.15, "flutter": 0.12, "hiss": -66.0, "mix": 1.0},
    "noise": {"on": False, "level": -60.0},
    "drift": {"on": False, "amount": 0.25},
}


def _num(v, default, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, f))


def _flag(v):
    return bool(v) if isinstance(v, (bool, int, float)) else False


def default_track_fx() -> dict:
    return {k: dict(v) for k, v in DEFAULT_TRACK_FX.items()}


def default_master_fx() -> dict:
    return {k: dict(v) for k, v in DEFAULT_MASTER_FX.items()}


def sanitize_track_fx(raw) -> dict:
    """把前端传来的任意字典收敛成合法结构（缺字段补默认、超界夹住）。"""
    fx = default_track_fx()
    if not isinstance(raw, dict):
        return fx
    eq = raw.get("eq")
    if isinstance(eq, dict):
        fx["eq"].update({
            "on": _flag(eq.get("on")),
            "hp": _num(eq.get("hp"), 30.0, 10.0, 400.0),
            "low": _num(eq.get("low"), 0.0, -18.0, 18.0),
            "mid": _num(eq.get("mid"), 0.0, -18.0, 18.0),
            "midF": _num(eq.get("midF"), 1200.0, 200.0, 8000.0),
            "midQ": _num(eq.get("midQ"), 1.0, 0.3, 6.0),
            "high": _num(eq.get("high"), 0.0, -18.0, 18.0),
        })
    comp = raw.get("comp")
    if isinstance(comp, dict):
        fx["comp"].update({
            "on": _flag(comp.get("on")),
            "thr": _num(comp.get("thr"), -18.0, -48.0, 0.0),
            "ratio": _num(comp.get("ratio"), 3.0, 1.0, 20.0),
            "att": _num(comp.get("att"), 8.0, 0.5, 200.0),
            "rel": _num(comp.get("rel"), 120.0, 20.0, 1000.0),
            "makeup": _num(comp.get("makeup"), 0.0, 0.0, 18.0),
        })
    sat = raw.get("sat")
    if isinstance(sat, dict):
        fx["sat"].update({
            "on": _flag(sat.get("on")),
            "drive": _num(sat.get("drive"), 0.3, 0.0, 1.0),
            "mix": _num(sat.get("mix"), 0.3, 0.0, 1.0),
        })
    dly = raw.get("dly")
    if isinstance(dly, dict):
        fx["dly"].update({
            "on": _flag(dly.get("on")),
            "time": _num(dly.get("time"), 250.0, 20.0, 1200.0),
            "fb": _num(dly.get("fb"), 0.25, 0.0, 0.85),
            "mix": _num(dly.get("mix"), 0.15, 0.0, 1.0),
        })
    rev = raw.get("rev")
    if isinstance(rev, dict):
        fx["rev"].update({
            "on": _flag(rev.get("on")),
            "send": _num(rev.get("send"), 0.25, 0.0, 1.0),
        })
    return fx


def sanitize_master_fx(raw) -> dict:
    fx = default_master_fx()
    if not isinstance(raw, dict):
        return fx
    lim = raw.get("limiter")
    if isinstance(lim, dict):
        fx["limiter"].update({
            "on": _flag(lim.get("on")),
            "ceiling": _num(lim.get("ceiling"), -1.0, -12.0, 0.0),
            "release": _num(lim.get("release"), 120.0, 20.0, 800.0),
        })
    rev = raw.get("rev")
    if isinstance(rev, dict):
        fx["rev"].update({
            "size": _num(rev.get("size"), 2.2, 0.4, 6.0),
            "damp": _num(rev.get("damp"), 0.45, 0.0, 1.0),
            "return": _num(rev.get("return"), 0.9, 0.0, 1.5),
        })
    tape = raw.get("tape")
    if isinstance(tape, dict):
        fx["tape"].update({
            "on": _flag(tape.get("on")),
            "drive": _num(tape.get("drive"), 0.25, 0.0, 1.0),
            "wow": _num(tape.get("wow"), 0.15, 0.0, 1.0),
            "flutter": _num(tape.get("flutter"), 0.12, 0.0, 1.0),
            "hiss": _num(tape.get("hiss"), -66.0, -90.0, -30.0),
            "mix": _num(tape.get("mix"), 1.0, 0.0, 1.0),
        })
    noise = raw.get("noise")
    if isinstance(noise, dict):
        fx["noise"].update({
            "on": _flag(noise.get("on")),
            "level": _num(noise.get("level"), -60.0, -72.0, -18.0),
        })
    drift = raw.get("drift")
    if isinstance(drift, dict):
        fx["drift"].update({
            "on": _flag(drift.get("on")),
            "amount": _num(drift.get("amount"), 0.25, 0.0, 1.0),
        })
    return fx


# ---------------------------------------------------------------- biquad
def _biquad(kind: str, sr: float, f0: float, q: float = 0.7071, gain_db: float = 0.0):
    """RBJ cookbook 双二阶系数，返回 (b, a)。"""
    f0 = max(10.0, min(sr * 0.45, float(f0)))
    w0 = 2.0 * math.pi * f0 / sr
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2.0 * max(0.05, q))
    a0 = 1.0 + alpha
    if kind == "hp":
        b = ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2)
        a = (a0, -2 * cw, 1 - alpha)
    elif kind == "peak":
        A = 10 ** (gain_db / 40.0)
        b = (1 + alpha * A, -2 * cw, 1 - alpha * A)
        a = (1 + alpha / A, -2 * cw, 1 - alpha / A)
    elif kind == "lowshelf":
        A = 10 ** (gain_db / 40.0)
        sq = 2 * math.sqrt(A) * alpha
        b = (A * ((A + 1) - (A - 1) * cw + sq),
             2 * A * ((A - 1) - (A + 1) * cw),
             A * ((A + 1) - (A - 1) * cw - sq))
        a = ((A + 1) + (A - 1) * cw + sq,
             -2 * ((A - 1) + (A + 1) * cw),
             (A + 1) + (A - 1) * cw - sq)
    elif kind == "highshelf":
        A = 10 ** (gain_db / 40.0)
        sq = 2 * math.sqrt(A) * alpha
        b = (A * ((A + 1) + (A - 1) * cw + sq),
             -2 * A * ((A - 1) + (A + 1) * cw),
             A * ((A + 1) + (A - 1) * cw - sq))
        a = ((A + 1) - (A - 1) * cw + sq,
             2 * ((A - 1) - (A + 1) * cw),
             (A + 1) - (A - 1) * cw - sq)
    else:
        raise ValueError(kind)
    a0 = a[0] if a[0] != 0 else 1.0
    return (np.array(b, dtype=np.float64) / a0, np.array(a, dtype=np.float64) / a0)


def _eq_coeffs(eq: dict, sr: float):
    out = []
    if eq["hp"] > 15.0:
        out.append(_biquad("hp", sr, eq["hp"], 0.7071))
    if abs(eq["low"]) > 0.05:
        out.append(_biquad("lowshelf", sr, LOW_SHELF_HZ, 0.7071, eq["low"]))
    if abs(eq["mid"]) > 0.05:
        out.append(_biquad("peak", sr, eq["midF"], eq["midQ"], eq["mid"]))
    if abs(eq["high"]) > 0.05:
        out.append(_biquad("highshelf", sr, HIGH_SHELF_HZ, 0.7071, eq["high"]))
    return out


def _eq_response(eq: dict, sr: float, n: int) -> np.ndarray | None:
    coeffs = _eq_coeffs(eq, sr)
    if not coeffs:
        return None
    w = 2.0 * np.pi * np.fft.rfftfreq(n)  # rad / sample
    z = np.exp(-1j * w)
    z2 = z * z
    h = np.ones(z.shape[0], dtype=np.complex128)
    for b, a in coeffs:
        h *= (b[0] + b[1] * z + b[2] * z2) / (a[0] + a[1] * z + a[2] * z2)
    return h


def _filter_fft(x: np.ndarray, h: np.ndarray, overlap: int = 4096) -> np.ndarray:
    """用频域乘法做静态 EQ：overlap-save，块足够大时与逐样本 IIR 听感一致。"""
    n = x.shape[0]
    if n <= overlap * 2:
        N = int(2 ** math.ceil(math.log2(max(64, n * 2))))
        hh = _resample_response(h, N)
        y = np.empty_like(x)
        for ch in range(x.shape[1]):
            y[:, ch] = np.fft.irfft(np.fft.rfft(x[:, ch], N) * hh, N)[:n]
        return y.astype(np.float32)
    N = 32768
    hop = N - overlap
    hp = _resample_response(h, N)
    pad = np.zeros((overlap, x.shape[1]), dtype=np.float32)
    xp = np.vstack([pad, x])
    total = int(math.ceil(xp.shape[0] / hop))
    out = np.zeros((total * hop, x.shape[1]), dtype=np.float32)
    for i in range(total):
        seg = xp[i * hop: i * hop + N]
        if seg.shape[0] < N:
            seg = np.vstack([seg, np.zeros((N - seg.shape[0], x.shape[1]), dtype=np.float32)])
        for ch in range(x.shape[1]):
            y = np.fft.irfft(np.fft.rfft(seg[:, ch]) * hp, N)
            out[i * hop:(i + 1) * hop, ch] = y[-hop:]
    return out[:n]


def _resample_response(h: np.ndarray, n: int) -> np.ndarray:
    """把按某个 FFT 长度算好的 H 重采样到长度 n/2+1 的频点。"""
    m = h.shape[0]
    target = n // 2 + 1
    if m == target:
        return h
    src_w = np.linspace(0.0, np.pi, m)
    dst_w = np.linspace(0.0, np.pi, target)
    return (np.interp(dst_w, src_w, h.real) + 1j * np.interp(dst_w, src_w, h.imag))


# ---------------------------------------------------------------- 动态
def compress(x: np.ndarray, sr: float, thr_db: float, ratio: float,
             att_ms: float, rel_ms: float, makeup_db: float) -> np.ndarray:
    if ratio <= 1.02:
        return x
    block = 64
    n = x.shape[0]
    frames = max(1, n // block)
    seg = x[: frames * block].reshape(frames, block, x.shape[1])
    peak = np.max(np.abs(seg), axis=(1, 2))
    env_db = 20.0 * np.log10(np.maximum(peak, 1e-6))
    fps = sr / block
    a_att = math.exp(-1.0 / max(1.0, fps * att_ms / 1000.0))
    a_rel = math.exp(-1.0 / max(1.0, fps * rel_ms / 1000.0))
    smooth = np.empty(frames, dtype=np.float64)
    e = env_db[0]
    for i in range(frames):
        v = env_db[i]
        c = a_att if v > e else a_rel
        e = c * e + (1.0 - c) * v
        smooth[i] = e
    over = smooth - thr_db
    knee = 6.0
    slope = 1.0 - 1.0 / max(1.0, ratio)
    red = np.where(over <= -knee / 2.0, 0.0,
                   np.where(over >= knee / 2.0, over * slope,
                            slope * (over + knee / 2.0) ** 2 / (2.0 * knee)))
    gain_db = -red + makeup_db
    gain = (10.0 ** (gain_db / 20.0)).astype(np.float32)
    g = np.repeat(gain, block)
    y = x.copy()
    y[: frames * block] *= g[:, None]
    if n > frames * block:
        y[frames * block:] *= gain[-1]
    return y


def saturate(x: np.ndarray, drive: float, mix: float) -> np.ndarray:
    d = 1.0 + float(drive) * 11.0
    wet = np.tanh(x * d).astype(np.float32) / d
    # 低电平处补回一点，避免听起来变小
    wet *= (1.0 + 0.55 * (d - 1.0) / d)
    m = float(np.clip(mix, 0.0, 1.0))
    return (x * (1.0 - m) + wet * m).astype(np.float32)


def delay_fx(x: np.ndarray, sr: float, time_ms: float, fb: float, mix: float) -> np.ndarray:
    D = max(1, int(round(sr * float(time_ms) / 1000.0)))
    n = x.shape[0]
    wet = np.zeros_like(x)
    for ch in range(x.shape[1]):
        src = x[:, ch]
        line = np.zeros(D, dtype=np.float32)
        pos = 0
        while pos < n:
            m = min(D, n - pos)
            seg = src[pos:pos + m]
            d_out = line[:m].copy()
            wet[pos:pos + m, ch] = d_out
            newline = seg + d_out * float(fb)
            if m == D:
                line = newline.astype(np.float32)
            else:
                tail = np.concatenate([line[m:], newline]).astype(np.float32)
                line = tail[-D:] if tail.shape[0] >= D else np.pad(tail, (D - tail.shape[0], 0))
            pos += m
    m = float(np.clip(mix, 0.0, 1.0))
    return (x * (1.0 - m) + wet * m).astype(np.float32)


# ---------------------------------------------------------------- 混响
_IR_CACHE: dict[tuple, np.ndarray] = {}


def make_ir(sr: float, size: float = 2.2, damp: float = 0.45) -> np.ndarray:
    """合成混响脉冲响应：指数衰减噪声 + 低通阻尼 + 20ms 预延迟，按能量归一。"""
    key = (round(float(sr), 1), round(float(size), 2), round(float(damp), 2))
    hit = _IR_CACHE.get(key)
    if hit is not None:
        return hit
    size = float(np.clip(size, 0.4, 6.0))
    damp = float(np.clip(damp, 0.0, 1.0))
    n = max(64, int(sr * size))
    t = np.arange(n) / sr
    rng = np.random.default_rng(20260101)
    k = max(2, int(sr * (0.002 + 0.02 * damp)))
    ker = np.exp(-np.arange(k) / max(1.0, k / 3.0))
    ker /= ker.sum()
    ir = np.empty((n, 2), dtype=np.float32)
    high = 0.25 + 1.9 * (1.0 - damp)
    for ch in range(2):
        noise = rng.standard_normal(n)
        env = np.exp(-t * high * 3.2 / size) * (1.0 - np.exp(-t * 260.0))
        s = noise * env
        s = np.convolve(s, ker, mode="same")
        pre = int(sr * 0.02)
        s = np.concatenate([np.zeros(pre, dtype=np.float64), s])[:n]
        ir[:, ch] = s.astype(np.float32)
    energy = float(np.sqrt(np.sum(ir.astype(np.float64) ** 2, axis=0).max()))
    if energy > 1e-9:
        ir /= energy
    _IR_CACHE[key] = ir
    if len(_IR_CACHE) > 8:
        _IR_CACHE.pop(next(iter(_IR_CACHE)))
    return ir


def convolve(x: np.ndarray, ir: np.ndarray) -> np.ndarray:
    """overlap-add FFT 卷积（x 与 ir 都是 (n, ch)）。"""
    m = ir.shape[0]
    n = x.shape[0]
    if n == 0 or m == 0:
        return np.zeros_like(x)
    L = 65536
    N = int(2 ** math.ceil(math.log2(m + L)))
    H = np.fft.rfft(ir, N, axis=0)
    out = np.zeros((n + N, x.shape[1]), dtype=np.float32)
    for start in range(0, n, L):
        seg = x[start:start + L]
        if seg.shape[0] < L:
            seg = np.vstack([seg, np.zeros((L - seg.shape[0], x.shape[1]), dtype=np.float32)])
        y = np.fft.irfft(np.fft.rfft(seg, N, axis=0) * H, N, axis=0)
        out[start:start + N] += y.astype(np.float32)
    return out[:n]


# ---------------------------------------------------------------- 母带
def limit(x: np.ndarray, sr: float, ceiling_db: float = -1.0, release_ms: float = 120.0) -> np.ndarray:
    """前瞻 32 样本的峰值限幅：立即下压、按 release 缓慢回升。"""
    ceil = 10.0 ** (float(ceiling_db) / 20.0)
    n = x.shape[0]
    if n == 0:
        return x
    block = 32
    peak = np.max(np.abs(x), axis=1)
    pad = (-n) % block
    pk = np.pad(peak, (0, pad)).reshape(-1, block).max(axis=1)
    need = np.minimum(1.0, ceil / np.maximum(pk, 1e-6))
    fps = sr / block
    a_rel = math.exp(-1.0 / max(1.0, fps * float(release_ms) / 1000.0))
    g = np.empty(need.shape[0], dtype=np.float32)
    prev = 1.0
    for i in range(need.shape[0]):
        v = float(need[i])
        prev = min(v, a_rel * prev + (1.0 - a_rel) * v)
        g[i] = prev
    # 轻微前瞻平滑，避免块边界"泵"
    if g.shape[0] > 2:
        g = np.minimum(g, np.roll(g, -1))
    gg = np.repeat(g, block)[:n].astype(np.float32)
    return x * gg[:, None]


# ---------------------------------------------------------------- 人味处理链（母带）
#
# 这一组不是"把声音做脏"，而是复刻真实录音里本来就有的东西：
#   tape  → 磁带机：饱和 + 抖晃（wow/flutter）+ 底噪 + 高频轻微损失
#   noise → 演奏噪声床：乐手/琴凳/踏板/呼吸的实录噪声，压到极低电平当"房间活着"的证据
#   drift → 电平与声像的慢漂移：真实现场没有两个音是绝对一样的

def _interp_cubic(x: np.ndarray, pos: np.ndarray) -> np.ndarray:
    """Catmull-Rom 三阶插值（线性插值会把 3kHz 以上的音染出宽带噪声）。"""
    n = x.shape[0]
    i0 = np.floor(pos).astype(np.int64)
    t = (pos - i0).astype(np.float32)
    i0 = np.clip(i0, 1, n - 3)
    xm1 = x[i0 - 1]
    x0 = x[i0]
    x1 = x[i0 + 1]
    x2 = x[i0 + 2]
    a = -0.5 * xm1 + 1.5 * x0 - 1.5 * x1 + 0.5 * x2
    b = xm1 - 2.5 * x0 + 2.0 * x1 - 0.5 * x2
    c = -0.5 * xm1 + 0.5 * x1
    return ((a * t + b) * t + c) * t + x0


def wow_flutter(x: np.ndarray, sr: float, wow: float = 0.3, flutter: float = 0.25) -> np.ndarray:
    """磁带抖晃：读指针按 0.7Hz（wow）+ 6.3Hz（flutter）轻微起伏，速度不再恒定。"""
    n = x.shape[0]
    if n < 32 or (wow <= 0 and flutter <= 0):
        return x
    t = np.arange(n, dtype=np.float64) / sr
    a1 = 0.0004 + 0.0026 * float(np.clip(wow, 0, 1))       # 0.04%–0.30% 速度起伏
    a2 = 0.00008 + 0.00060 * float(np.clip(flutter, 0, 1))  # 更高频的细微抖动
    rate = 1.0 + a1 * np.sin(2.0 * np.pi * 0.7 * t + 0.4) + a2 * np.sin(2.0 * np.pi * 6.3 * t)
    pos = np.cumsum(rate) - rate[0]
    pos = np.clip(pos, 0.0, n - 1.0)
    y = np.empty_like(x)
    for ch in range(x.shape[1]):
        y[:, ch] = _interp_cubic(x[:, ch].astype(np.float32), pos)
    return y


def tape_fx(x: np.ndarray, sr: float, drive: float, wow: float, flutter: float,
            hiss_db: float, mix: float = 1.0) -> np.ndarray:
    """磁带：抖晃 → 饱和 → 高频轻微损失 → 混入底噪。"""
    if mix <= 0.001:
        return x
    y = wow_flutter(x, sr, wow, flutter)
    d = 1.0 + float(drive) * 4.0
    y = np.tanh(y * d).astype(np.float32) / d
    # 只补极少量电平：tanh 在小信号区本来就是 y≈x，补太多会整体变响
    y *= (1.0 + 0.18 * (d - 1.0) / d)
    # 磁带有轻微高频损失（一阶平滑，越往高频越衰减）
    y = (0.82 * y + 0.18 * np.vstack([y[:1], y[:-1]])).astype(np.float32)
    if hiss_db > -89.0:
        rng = np.random.default_rng(20261225)
        amp = float(10.0 ** (hiss_db / 20.0))
        noise = rng.standard_normal((x.shape[0], 2)).astype(np.float32) * amp
        noise = 0.7 * noise + 0.3 * np.vstack([noise[:1], noise[:-1]])  # 偏粉一些
        y = y + noise
    m = float(np.clip(mix, 0.0, 1.0))
    return (x * (1.0 - m) + y * m).astype(np.float32)


def noise_bed_apply(x: np.ndarray, sr: float, level_db: float) -> np.ndarray:
    """把真实录制的演奏噪声铺到整段音频下面（极低电平）。"""
    if level_db <= -71.0:
        return x
    try:
        from . import samples as _smp
        bed = _smp.noise_bed(x.shape[0] / sr, np.random.default_rng(20261225))
    except Exception:
        bed = None
    n = x.shape[0]
    if bed is None:                       # 没有噪声素材就退化成极轻的粉噪
        rng = np.random.default_rng(20261225)
        bed = rng.standard_normal((n, 2)).astype(np.float32)
        bed = 0.6 * bed + 0.4 * np.vstack([bed[:1], bed[:-1]])
    if bed.shape[0] < n:
        reps = int(np.ceil(n / max(1, bed.shape[0])))
        bed = np.tile(bed, (reps, 1))
    bed = bed[:n]
    # 按 RMS 标定电平（按峰值标定会让安静段落听到一股"嘶"）
    rms = float(np.sqrt(np.mean(bed.astype(np.float64) ** 2))) or 1.0
    bed = (bed / rms * float(10.0 ** (level_db / 20.0))).astype(np.float32)
    return (x + bed).astype(np.float32)


def drift_fx(x: np.ndarray, sr: float, amount: float) -> np.ndarray:
    """极慢的电平漂移 + 左右声道微错位（真实现场不可能绝对稳定）。"""
    n = x.shape[0]
    if n < 64 or amount <= 0.0:
        return x
    a = float(np.clip(amount, 0.0, 1.0))
    t = np.arange(n, dtype=np.float64) / sr
    g = 1.0 + (0.010 + 0.030 * a) * np.sin(2.0 * np.pi * 0.11 * t + 0.7)
    g *= 1.0 + 0.006 * a * np.sin(2.0 * np.pi * 0.37 * t)
    y = x * g[:, None].astype(np.float32)
    shift = int(round(1.0 + 2.0 * a))      # 1–3 个样本的固定错位，约 0.02–0.06 ms
    if shift > 0:
        y[:, 1] = np.concatenate([np.zeros(shift, np.float32), y[:-shift, 1]])
    lfo = 1.0 + 0.02 * a * np.sin(2.0 * np.pi * 0.19 * t)
    y[:, 0] *= lfo.astype(np.float32)
    y[:, 1] *= (2.0 - lfo).astype(np.float32)
    return y.astype(np.float32)


def master_chain(x: np.ndarray, sr: float, mf: dict) -> np.ndarray:
    """母带人味链：磁带 → 噪声床 → 漂移（在限幅之前跑）。"""
    y = x
    tape = mf.get("tape") or {}
    if tape.get("on") and tape.get("mix", 0.0) > 0.001:
        y = tape_fx(y, sr, tape["drive"], tape["wow"], tape["flutter"], tape["hiss"], tape["mix"])
    noise = mf.get("noise") or {}
    if noise.get("on"):
        y = noise_bed_apply(y, sr, noise["level"])
    drift = mf.get("drift") or {}
    if drift.get("on") and drift["amount"] > 0.0:
        y = drift_fx(y, sr, drift["amount"])
    return y


# ---------------------------------------------------------------- 组合
def apply_track(y: np.ndarray, sr: float, fx: dict) -> tuple[np.ndarray, np.ndarray | None]:
    """按插入顺序处理一轨，返回 (干声, 混响发送量或 None)。"""
    if y.ndim == 1:
        y = np.stack([y, y], axis=1)
    x = y.astype(np.float32)
    eq = fx.get("eq") or {}
    if eq.get("on"):
        h = _eq_response(eq, sr, 32768)
        if h is not None:
            x = _filter_fft(x, h)
    comp = fx.get("comp") or {}
    if comp.get("on"):
        x = compress(x, sr, comp["thr"], comp["ratio"], comp["att"], comp["rel"], comp["makeup"])
    sat = fx.get("sat") or {}
    if sat.get("on") and sat.get("mix", 0.0) > 0.001:
        x = saturate(x, sat["drive"], sat["mix"])
    dly = fx.get("dly") or {}
    if dly.get("on") and dly.get("mix", 0.0) > 0.001:
        x = delay_fx(x, sr, dly["time"], dly["fb"], dly["mix"])
    rev = fx.get("rev") or {}
    send = None
    if rev.get("on") and rev.get("send", 0.0) > 0.001:
        send = x * float(rev["send"])
    return x, send


def info() -> dict:
    return {
        "track": ["eq", "comp", "sat", "dly", "rev"],
        "master": ["limiter", "rev", "tape", "noise", "drift"],
        "defaults": {"track": default_track_fx(), "master": default_master_fx()},
    }
