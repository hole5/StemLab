"""生成一段 30 秒“像歌一样”的测试素材，用来对比 DSP 与 Demucs 的分轨干净度。

结构：底鼓/军鼓/踩镲 + 贝斯（锯齿根音）+ 和弦垫（微失谐锯齿，偏侧）+ 主唱旋律
（带颤音的谐波堆叠，居中）。人声与伴奏在中置、频带上刻意重叠，正好考验分离器。
"""
from __future__ import annotations

import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import audio_io, arranger  # noqa: E402

SR = 48000
BPM = 110
BARS = 8


def _vocal(seconds: float, sr: int) -> np.ndarray:
    """用谐波堆叠模拟主唱，带颤音和换气，居中。"""
    n = int(seconds * sr)
    t = np.arange(n) / sr
    beat = 60.0 / BPM
    notes = [  # (起始拍, 时长拍, 频率 Hz)
        (0, 1.5, 440.0), (1.5, 0.5, 523.25), (2, 1, 587.33), (3, 1, 523.25),
        (4, 1.5, 440.0), (5.5, 0.5, 392.0), (6, 2, 440.0),
        (8, 1.5, 587.33), (9.5, 0.5, 659.25), (10, 1, 698.46), (11, 1, 659.25),
        (12, 1.5, 587.33), (13.5, 0.5, 523.25), (14, 2, 440.0),
    ]
    out = np.zeros(n, dtype=np.float32)
    vib = 1.0 + 0.006 * np.sin(2 * np.pi * 5.2 * t)
    for start_beat, dur_beat, f0 in notes:
        s0 = int(start_beat * beat * sr)
        s1 = min(n, int((start_beat + dur_beat) * beat * sr))
        if s1 <= s0:
            continue
        tt = np.arange(s1 - s0) / sr
        ph = 2 * np.pi * f0 * np.cumsum(vib[s0:s1]) / sr
        sig = (
            1.00 * np.sin(ph)
            + 0.55 * np.sin(2 * ph)
            + 0.34 * np.sin(3 * ph)
            + 0.20 * np.sin(4 * ph)
            + 0.12 * np.sin(5 * ph)
        )
        env = np.minimum(1.0, tt / 0.03) * np.minimum(1.0, (tt[-1] - tt) / 0.06 + 0.2)
        sig = sig * env
        out[s0:s1] += (0.30 * sig / max(1e-6, np.max(np.abs(sig)))).astype(np.float32)
    # 换气噪声
    rng = np.random.default_rng(7)
    for start_beat, dur_beat, _f in notes:
        s0 = int(start_beat * beat * sr)
        ln = int(0.08 * sr)
        if s0 + ln < n:
            br = rng.normal(0, 1, ln).astype(np.float32) * np.linspace(0.02, 0, ln).astype(np.float32)
            out[s0:s0 + ln] += br
    return np.stack([out, out], axis=1)


def main() -> int:
    res = arranger.arrange(BPM, "A", "minor", "pop", BARS, "i-VI-III-VII",
                           {"drums": True, "bass": True, "chords": True, "arp": True})
    tracks = dict(res["tracks"])
    # 以编曲实际长度为准（含尾巴），人声对齐到同样长度
    n = max(y.shape[0] for y in tracks.values())
    vocal = _vocal(n / SR, SR)
    synth = np.zeros((n, 2), dtype=np.float32)
    for y in tracks.values():
        if y.ndim == 1:
            y = np.stack([y, y], axis=1)
        synth[: y.shape[0]] += y
    # 电吉他/键盘稍微偏侧，人声与鼓贝斯居中：制造典型的三维混音
    if vocal.shape[0] < n:
        vocal = np.pad(vocal, ((0, n - vocal.shape[0]), (0, 0)))
    vocal = vocal[:n]
    mix = synth * 0.85 + vocal
    peak = float(np.max(np.abs(mix)))
    if peak > 0:
        mix = mix / peak * 0.89
    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "data", "_demotest")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "songtest.wav")
    audio_io.write_wav(path, mix.astype(np.float32), SR, 24)

    # 同时写“标准答案”（按混音里的实际比例），方便 bench_stems.py 算 SDR
    truth = {
        "vocals": vocal,
        "drums": 0.85 * _fit(tracks.get("drums"), n),
        "bass": 0.85 * _fit(tracks.get("bass"), n),
        "other": 0.85 * _fit(_sum_tracks(tracks.get("chords"), tracks.get("arp")), n),
    }
    for name, y in truth.items():
        audio_io.write_wav(os.path.join(out_dir, f"truth_{name}.wav"), y.astype(np.float32), SR, 24)
    print("wrote", path, "%.1fs" % (mix.shape[0] / SR), "| truth stems in", out_dir)
    return 0


def _fit(y, n: int) -> np.ndarray:
    if y is None:
        return np.zeros((n, 2), dtype=np.float32)
    if y.ndim == 1:
        y = np.stack([y, y], axis=1)
    y = y.astype(np.float32)
    if y.shape[0] < n:
        y = np.pad(y, ((0, n - y.shape[0]), (0, 0)))
    return y[:n]


def _sum_tracks(a, b) -> np.ndarray:
    if a is None:
        return b
    if b is None:
        return a
    ln = max(a.shape[0], b.shape[0])
    out = np.zeros((ln, 2), dtype=np.float32)
    out[: a.shape[0]] += a if a.ndim == 2 else np.stack([a, a], axis=1)
    out[: b.shape[0]] += b if b.ndim == 2 else np.stack([b, b], axis=1)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
