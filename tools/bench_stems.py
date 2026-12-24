"""对比 DSP 与 Demucs 的分轨质量（在已知标准答案的合成素材上算 SDR）。

用法：
    python tools\\make_demo_song.py          :: 先生成 songtest.wav + 标准答案
    python tools\\bench_stems.py             :: 跑 DSP 与 Demucs，输出每轨 SDR 与耗时

SDR 越高越干净：>10 dB 已经很像，5–10 dB 能用，<3 dB 基本是串音占主导。
"""
from __future__ import annotations

import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from engine import audio_io, dsp  # noqa: E402

SR = 48000
DEMO = os.path.join(ROOT, "data", "_demotest")
STEMS = ("vocals", "drums", "bass", "other")


def sdr(ref: np.ndarray, est: np.ndarray) -> float:
    n = min(ref.shape[0], est.shape[0])
    r = ref[:n].mean(axis=1)
    e = est[:n].mean(axis=1)
    num = float(np.sum(r ** 2))
    den = float(np.sum((r - e) ** 2)) + 1e-12
    if num <= 0:
        return float("nan")
    return 10 * np.log10(max(num / den, 1e-12))


def load_truth() -> dict[str, np.ndarray]:
    out = {}
    for k in STEMS:
        p = os.path.join(DEMO, f"truth_{k}.wav")
        if not os.path.isfile(p):
            raise SystemExit("缺标准答案，先跑 tools\\make_demo_song.py")
        y, _ = audio_io.read_wav_file(p)
        out[k] = y
    return out


def main() -> int:
    wav = os.path.join(DEMO, "songtest.wav")
    if not os.path.isfile(wav):
        raise SystemExit("缺 songtest.wav，先跑 tools\\make_demo_song.py")
    x, sr = audio_io.read_wav_file(wav)
    truth = load_truth()
    dur = x.shape[0] / sr
    print("素材 %.1fs / 48k / 立体声，四轨标准答案已就绪\n" % dur)

    rows = []

    t0 = time.time()
    dsp_stems = dsp.separate(x, sr)
    t_dsp = time.time() - t0
    rows.append(("DSP（中/侧 + HPSS）", dsp_stems, t_dsp))

    if dsp.demucs_available():
        t0 = time.time()
        dm = dsp.separate_demucs(wav, os.path.join(DEMO, "demucs_out"), sr)
        t_dm = time.time() - t0
        if dm:
            rows.append(("Demucs htdemucs", dm, t_dm))
        else:
            print("Demucs 调用失败（看服务端 warning 或手动跑 python -m demucs）")
    else:
        print("未检测到 demucs，只跑 DSP。装：tools\\install-demucs.bat")

    head = "%-20s %7s %8s" % ("引擎", "耗时", "实时倍率")
    for k in STEMS:
        head += "  %8s" % (k + " SDR")
    print(head)
    print("-" * len(head))
    for name, stems, secs in rows:
        line = "%-20s %6.1fs %7.1fx" % (name, secs, dur / max(secs, 1e-6))
        for k in STEMS:
            y = stems.get(k)
            line += "  %7.1fdB" % sdr(truth[k], y) if y is not None else "       -"
        print(line)

    print("\n参考：SDR >10dB 干净可用，5–10dB 有串音，<3dB 基本是串音")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
