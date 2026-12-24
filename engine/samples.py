"""采样库：把真实录音的 one-shot 当音源，替换掉纯合成音色。

目录约定（每层可多套，先扫到谁用谁；按字母序）::

    samples/<kit>/<kind>/<任意文件名>.wav

`kind` 取值：kick / snare / hat / ohat / clap / perc / bass / pad / pluck / keys
同名目录也可写成 drums 风格别名（见 ALIAS）。

设计取舍：
  * 打击乐（kick/snare/hat/ohat/clap/perc）直接用原始波形，做微小的增益与音高扰动增加真实感；
  * 有音高的（bass/pluck/keys）用自相关估基频得到"根音"，播放时按目标 MIDI 变速重采样；
  * pad 当成无音高的氛围层，叠在合成和弦下方加"空气感"。
"""
from __future__ import annotations

import os

import numpy as np

from . import audio_io

SR = audio_io.PROJECT_SR
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB_ROOT = os.path.join(ROOT, "samples")

PERC_KINDS = ("kick", "snare", "hat", "ohat", "clap", "perc")
TONAL_KINDS = ("bass", "pluck", "keys")
TEXTURE_KINDS = ("pad",)

ALIAS = {
    "bd": "kick", "kick": "kick", "bassdrum": "kick",
    "sd": "snare", "sn": "snare", "snare": "snare",
    "hh": "hat", "hc": "hat", "hat": "hat", "closedhat": "hat",
    "ho": "ohat", "ohat": "ohat", "openhat": "ohat",
    "cp": "clap", "clap": "clap", "claps": "clap",
    "perc": "perc", "percussion": "perc",
    "bass": "bass", "sub": "bass",
    "pad": "pad", "texture": "pad", "atmos": "pad",
    "pluck": "pluck", "arp": "pluck", "arpy": "pluck",
    "keys": "keys", "piano": "keys", "ep": "keys",
}

# 每类默认响度（原始采样峰值归一到 1.0 后再乘这个系数）
KIND_GAIN = {"kick": 0.95, "snare": 0.7, "hat": 0.42, "ohat": 0.4,
             "clap": 0.62, "perc": 0.5, "bass": 0.8, "pluck": 0.55,
             "keys": 0.6, "pad": 0.3}

_CACHE: dict[str, tuple[float, np.ndarray]] = {}
_INDEX: dict[str, list[tuple[float, str]]] | None = None
_PITCH: dict[str, int | None] = {}
_STAMP = 0.0


# ---------------------------------------------------------------- 扫描

def _norm_kind(name: str) -> str:
    return ALIAS.get(name.strip().lower(), "")


def _scan(force: bool = False) -> dict[str, list[tuple[float, str]]]:
    """返回 {kind: [(mtime, path), ...]}；目录有变化时自动重建索引。"""
    global _INDEX, _STAMP
    stamp = 0.0
    if os.path.isdir(LIB_ROOT):
        for kit in os.listdir(LIB_ROOT):
            p = os.path.join(LIB_ROOT, kit)
            if os.path.isdir(p):
                for kind in os.listdir(p):
                    kp = os.path.join(p, kind)
                    if os.path.isdir(kp):
                        try:
                            stamp = max(stamp, os.path.getmtime(kp))
                        except OSError:
                            pass
    if _INDEX is not None and not force and stamp == _STAMP:
        return _INDEX

    idx: dict[str, list[tuple[float, str]]] = {}
    if os.path.isdir(LIB_ROOT):
        for kit in sorted(os.listdir(LIB_ROOT)):
            kp = os.path.join(LIB_ROOT, kit)
            if not os.path.isdir(kp):
                continue
            for folder in sorted(os.listdir(kp)):
                kind = _norm_kind(folder)
                if not kind:
                    continue
                d = os.path.join(kp, folder)
                for f in sorted(os.listdir(d)):
                    if f.lower().endswith((".wav", ".flac")):
                        path = os.path.join(d, f)
                        try:
                            idx.setdefault(kind, []).append((os.path.getmtime(path), path))
                        except OSError:
                            pass
    for kind in idx:
        idx[kind].sort(key=lambda t: t[0], reverse=True)  # 后加的排前面，方便用户覆盖
    _INDEX, _STAMP = idx, stamp
    return idx


def has(kind: str) -> bool:
    return bool(_scan().get(kind))


def counts() -> dict[str, int]:
    return {k: len(v) for k, v in _scan().items()}


def kits() -> list[str]:
    if not os.path.isdir(LIB_ROOT):
        return []
    return sorted(d for d in os.listdir(LIB_ROOT) if os.path.isdir(os.path.join(LIB_ROOT, d)))


def info() -> dict:
    c = counts()
    return {"root": LIB_ROOT, "kits": kits(), "counts": c,
            "total": sum(c.values()),
            "percussion": {k: c.get(k, 0) for k in PERC_KINDS},
            "tonal": {k: c.get(k, 0) for k in TONAL_KINDS},
            "texture": {k: c.get(k, 0) for k in TEXTURE_KINDS}}


# ---------------------------------------------------------------- 读取

def _load(path: str) -> np.ndarray:
    """读成 float32 立体声、目标采样率、峰值归一到 1.0。"""
    try:
        st = os.path.getmtime(path)
    except OSError:
        st = 0.0
    hit = _CACHE.get(path)
    if hit and hit[0] == st:
        return hit[1]
    x, sr = audio_io.read_wav_file(path)
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    if sr != SR:
        x = audio_io.resample_linear(x, sr, SR)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak > 0:
        x = x / peak
    x = np.ascontiguousarray(x, dtype=np.float32)
    if len(_CACHE) > 96:  # 简单的容量控制，避免长会话吃内存
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[path] = (st, x)
    return x


def _detect_midi(x: np.ndarray, lo: int = 24, hi: int = 64) -> int | None:
    """自相关估基频，返回 MIDI 音高；估不准返回 None。"""
    mono = x.mean(axis=1) if x.ndim == 2 else x
    n = mono.shape[0]
    if n < int(0.06 * SR):
        return None
    seg = mono[int(0.01 * SR): min(n, int(0.25 * SR))]
    if seg.size < 2048:
        return None
    # 去掉直流与首尾衰减，取能量最大的一段
    seg = seg - float(seg.mean())
    win = int(min(seg.size, 16384))
    best, best_e = None, 0.0
    for start in range(0, seg.size - win + 1, max(1, win // 2)):
        s = seg[start:start + win]
        e = float(np.sum(s * s))
        if e > best_e:
            best, best_e = s, e
    if best is None or best_e <= 0:
        return None
    s = best * np.hanning(best.size)
    spec = np.fft.rfft(s, n=1 << 16)
    ac = np.fft.irfft(np.abs(spec) ** 2)[: best.size]
    if ac[0] <= 0:
        return None
    ac = ac / ac[0]
    lag_min = int(SR / 1000.0)   # 1000 Hz
    lag_max = int(SR / 30.0)     # 30 Hz
    if lag_max >= ac.size:
        lag_max = ac.size - 1
    if lag_max <= lag_min:
        return None
    window = ac[lag_min:lag_max]
    k = int(np.argmax(window)) + lag_min
    if ac[k] < 0.3:              # 周期性不够强，就当无音高
        return None
    f0 = SR / k
    midi = int(round(69 + 12 * np.log2(f0 / 440.0)))
    while midi < lo:
        midi += 12
    while midi > hi:
        midi -= 12
    if not (lo <= midi <= hi):
        return None
    return midi


def _pitched(kind: str) -> list[tuple[int, str]]:
    """[(midi, path)]，按需估音高并缓存。"""
    out: list[tuple[int, str]] = []
    for _, path in _scan().get(kind, []):
        if path not in _PITCH:
            try:
                _PITCH[path] = _detect_midi(_load(path))
            except Exception:
                _PITCH[path] = None
        m = _PITCH[path]
        if m is not None:
            out.append((m, path))
    return out


# ---------------------------------------------------------------- 取用

def perc(kind: str, rng: np.random.Generator, gain: float = 1.0) -> np.ndarray | None:
    """打击乐：随机挑一个音色，轻微变调 + 音量扰动，返回单声道一维。"""
    files = _scan().get(kind)
    if not files:
        return None
    _, path = files[int(rng.integers(0, len(files)))]
    x = _load(path)
    mono = x.mean(axis=1)
    ratio = 1.0 + float(rng.uniform(-0.012, 0.012))   # ±20 音分，避免机械重复
    if abs(ratio - 1.0) > 1e-4:
        idx = np.arange(0, mono.shape[0], ratio)
        idx = idx[idx < mono.shape[0] - 1]
        mono = np.interp(idx, np.arange(mono.shape[0]), mono).astype(np.float32)
    g = KIND_GAIN.get(kind, 0.6) * gain * float(rng.uniform(0.93, 1.07))
    return (mono * g).astype(np.float32)


def tonal(kind: str, midi: float, rng: np.random.Generator | None = None,
          gain: float = 1.0) -> np.ndarray | None:
    """有音高采样：找最近的根音采样，变速重采样到目标音高，返回立体声。"""
    cand = _pitched(kind)
    if not cand:
        return None
    root, path = min(cand, key=lambda t: abs(t[0] - midi))
    x = _load(path)
    ratio = 2.0 ** ((midi - root) / 12.0)
    if rng is not None:
        ratio *= 2.0 ** (float(rng.uniform(-0.06, 0.06)) / 12.0)
    n_out = max(2, int(x.shape[0] / ratio))
    pos = np.arange(n_out) * ratio
    pos = pos[pos < x.shape[0] - 1]
    left = np.interp(pos, np.arange(x.shape[0]), x[:, 0]).astype(np.float32)
    right = np.interp(pos, np.arange(x.shape[0]), x[:, 1]).astype(np.float32)
    return (np.stack([left, right], axis=1) * KIND_GAIN.get(kind, 0.6) * gain).astype(np.float32)


def texture(kind: str, dur: float, rng: np.random.Generator,
            gain: float = 1.0) -> np.ndarray | None:
    """氛围层：随机取一段，循环拼接 + 淡入淡出，返回立体声。"""
    files = _scan().get(kind)
    if not files:
        return None
    _, path = files[int(rng.integers(0, len(files)))]
    x = _load(path)
    n = max(2, int(dur * SR))
    if x.shape[0] >= n:
        start = int(rng.integers(0, x.shape[0] - n))
        y = x[start:start + n].copy()
    else:
        reps = int(np.ceil(n / x.shape[0]))
        y = np.tile(x, (reps, 1))[:n].copy()
    fade = min(int(0.05 * SR), n // 4)
    if fade > 8:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
        y[:fade] *= ramp
        y[-fade:] *= ramp[::-1]
    return (y * KIND_GAIN.get(kind, 0.3) * gain).astype(np.float32)


def summary_line() -> str:
    c = counts()
    if not c:
        return "采样库为空（放 wav 到 samples/<kit>/<kick|snare|...>/ 即可，或跑 tools\\fetch_samples.py）"
    parts = [f"{k}×{v}" for k, v in c.items() if v]
    return f"采样库 {sum(c.values())} 个（{', '.join(parts)}）"


# ---------------------------------------------------------------- 演奏噪声床
#
# 真实乐器库的 noises/ 里是实录的演奏噪声（手指摩擦、琴凳、踏板、释放音）。
# 把它们压到 -44 dB 上下铺在成品底下，是"这段录音是有人在弹"的最直接证据，
# 也是所有实录唱片里本来就有的东西。

NOISE_DIRS = ("noises", "noise", "room", "roomtone", "foley", "fingering")


def noise_files() -> list[str]:
    """扫 samples/<kit>/<noises|room|...>/ 下的噪声素材。"""
    out: list[str] = []
    if not os.path.isdir(LIB_ROOT):
        return out
    for kit in sorted(os.listdir(LIB_ROOT)):
        kp = os.path.join(LIB_ROOT, kit)
        if not os.path.isdir(kp):
            continue
        for sub in sorted(os.listdir(kp)):
            if sub.strip().lower() not in NOISE_DIRS:
                continue
            d = os.path.join(kp, sub)
            for f in sorted(os.listdir(d)):
                if f.lower().endswith(".wav"):
                    out.append(os.path.join(d, f))
    return out


def noise_bed(dur: float, rng: np.random.Generator, gain: float = 1.0) -> np.ndarray | None:
    """拼一条和时长等长的噪声床（真实素材优先，没有就返回 None 交给调用方退化）。"""
    files = noise_files()
    if not files or dur <= 0:
        return None
    n = max(2, int(dur * SR))
    y = np.zeros((n, 2), dtype=np.float32)
    pos = 0
    while pos < n:
        path = files[int(rng.integers(0, len(files)))]
        try:
            seg = _load(path)
        except Exception:
            break
        if seg.shape[0] < 8:
            break
        m = min(seg.shape[0], n - pos)
        piece = seg[:m].copy()
        fade = min(int(0.06 * SR), m // 3)
        if fade > 8:
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
            piece[:fade] *= ramp
            piece[-fade:] *= ramp[::-1]
        y[pos:pos + m] += piece * float(rng.uniform(0.5, 1.0))
        pos += m
    if not np.any(y):
        return None
    return (y * gain).astype(np.float32)
