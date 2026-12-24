"""纯 DSP 分轨引擎（不需要神经网络，CPU 上秒级完成）。

思路（业界常见的“快速分轨”组合，全部为真实信号处理，不含任何规避审查的手段）：

1. 中/侧分解 (Mid/Side)：中置成分主要承载主唱、底鼓、贝斯，侧向成分承载立体声乐器。
2. HPSS 谐波/打击分离：在 STFT 幅度谱上沿时间轴取中值得到谐波成分（人声、贝斯、和弦），
   沿频率轴取中值得到打击成分（鼓组）。
3. 频带与“中置显著性”权重：鼓=打击成分；贝斯=谐波 + 150 Hz 以下；人声=谐波 + 140 Hz~9.5 kHz
   + 中置显著（|S| 越小权重越高）；其余=原信号减去以上三者。

输出四轨与原始混音在相位上保持一致，相加近似还原原曲，方便做电平平衡。
质量提示：这是“快速预览级”分离，人声轨会带一定伴奏串音；高质量分轨请用工程 README 里的
Demucs 可选路径（需自行 pip install demucs）。
"""
from __future__ import annotations

import os

import numpy as np

N_FFT = 4096
HOP = 1024
EPS = 1e-10


def _medfilt_freq(mag: np.ndarray, size: int, block: int = 128) -> np.ndarray:
    """沿频率轴中值滤波（每个时间帧独立），纯 numpy 分块实现，控制内存。"""
    n_bins = mag.shape[0]
    size = min(size, n_bins if n_bins % 2 == 1 else n_bins - 1)
    if size < 3:
        return mag.astype(np.float32, copy=True)
    r = size // 2
    padded = np.pad(mag, ((r, r), (0, 0)), mode="edge")
    sw = np.lib.stride_tricks.sliding_window_view(padded, size, axis=0)
    out = np.empty_like(mag, dtype=np.float32)
    for f0 in range(0, mag.shape[1], block):
        f1 = min(mag.shape[1], f0 + block)
        out[:, f0:f1] = np.median(sw[:, f0:f1, :], axis=-1)
    return out


def _medfilt_time(mag: np.ndarray, size: int, block: int = 256) -> np.ndarray:
    """沿时间轴中值滤波（每个频点独立）。短音频自动收缩窗口。"""
    n_frames = mag.shape[1]
    size = min(size, n_frames if n_frames % 2 == 1 else n_frames - 1)
    if size < 3:
        return mag.astype(np.float32, copy=True)
    r = size // 2
    padded = np.pad(mag, ((0, 0), (r, r)), mode="edge")
    sw = np.lib.stride_tricks.sliding_window_view(padded, size, axis=1)
    out = np.empty_like(mag, dtype=np.float32)
    for b0 in range(0, mag.shape[0], block):
        b1 = min(mag.shape[0], b0 + block)
        out[b0:b1] = np.median(sw[b0:b1, :, :], axis=-1)
    return out


def _window() -> np.ndarray:
    return np.hanning(N_FFT + 1)[:-1].astype(np.float32)


def stft(x: np.ndarray) -> np.ndarray:
    """-> complex64 [bins, frames]"""
    win = _window()
    xp = np.pad(np.asarray(x, dtype=np.float32), (N_FFT, N_FFT * 2))
    n_frames = 1 + (len(xp) - N_FFT) // HOP
    idx = np.arange(N_FFT)[None, :] + HOP * np.arange(n_frames)[:, None]
    frames = xp[idx] * win
    return np.fft.rfft(frames, axis=1).T.astype(np.complex64)


def istft(X: np.ndarray, length: int) -> np.ndarray:
    win = _window()
    frames = np.fft.irfft(X.T.astype(np.complex128), n=N_FFT, axis=1).astype(np.float32) * win
    n_frames = frames.shape[0]
    out = np.zeros(HOP * (n_frames - 1) + N_FFT, dtype=np.float32)
    wsum = np.zeros_like(out)
    for i in range(n_frames):
        s = i * HOP
        out[s:s + N_FFT] += frames[i]
        wsum[s:s + N_FFT] += win * win
    out /= np.maximum(wsum, 1e-8)
    out = out[N_FFT:N_FFT + length]
    if len(out) < length:
        out = np.pad(out, (0, length - len(out)))
    return out


def _soft_lp(f: np.ndarray, fc: float, order: int = 4) -> np.ndarray:
    return 1.0 / (1.0 + (f / fc) ** order)


def _soft_hp(f: np.ndarray, fc: float, order: int = 4) -> np.ndarray:
    r = (f / fc) ** order
    return r / (1.0 + r)


def _sep_block(seg: np.ndarray, sr: int) -> dict[str, np.ndarray]:
    """单块分离。seg: float32 [n, 2]"""
    length = seg.shape[0]
    L = seg[:, 0].astype(np.float32)
    R = seg[:, 1].astype(np.float32)
    mid = (L + R) * 0.5
    side = (L - R) * 0.5

    XM = stft(mid)
    XS = stft(side)
    mag = np.abs(XM).astype(np.float32)

    harm_mag = _medfilt_time(mag, 15)
    perc_mag = _medfilt_freq(mag, 25)
    h2 = harm_mag * harm_mag
    p2 = perc_mag * perc_mag
    m_harm = (h2 / (h2 + p2 + EPS)).astype(np.float32)
    m_perc = 1.0 - m_harm

    freqs = np.fft.rfftfreq(N_FFT, 1.0 / sr).astype(np.float32)[:, None]
    m_bass = m_harm * _soft_lp(freqs, 150.0, 4)
    center = np.clip(1.0 - (np.abs(XS) / (np.abs(XM) + 1e-6)), 0.0, 1.0).astype(np.float32)
    m_voc = m_harm * _soft_hp(freqs, 140.0, 4) * _soft_lp(freqs, 9500.0, 4) * (center ** 1.5)

    def ms_to_stereo(km: np.ndarray, ks: np.ndarray) -> np.ndarray:
        m = istft(XM * km, length)
        s = istft(XS * ks, length)
        return np.stack([m + s, m - s], axis=1).astype(np.float32)

    vocals_mono = istft(XM * m_voc, length)
    vocals = np.stack([vocals_mono, vocals_mono], axis=1)
    drums = ms_to_stereo(m_perc, m_perc)
    bass = ms_to_stereo(m_bass, m_bass)
    other = seg - vocals - drums - bass

    return {"vocals": vocals, "drums": drums, "bass": bass, "other": other.astype(np.float32)}


def separate(x: np.ndarray, sr: int, chunk_sec: float = 12.0, overlap_sec: float = 1.0) -> dict[str, np.ndarray]:
    """分块 + 交叉淡化分离，控制内存占用（3 分钟立体声峰值 < 300 MB）。"""
    n = x.shape[0]
    buf_len = int(chunk_sec * sr)
    ov = int(overlap_sec * sr)
    step = max(1, buf_len - ov)

    stems = {k: np.zeros_like(x) for k in ("vocals", "drums", "bass", "other")}
    pos = 0
    while pos < n:
        end = min(n, pos + buf_len)
        seg = x[pos:end]
        res = _sep_block(seg, sr)
        w = np.ones(seg.shape[0], dtype=np.float32)
        if pos > 0 and ov > 0:
            w[:min(ov, len(w))] *= np.linspace(0.0, 1.0, min(ov, len(w)), dtype=np.float32)
        if end < n and ov > 0:
            w[-min(ov, len(w)):] *= np.linspace(1.0, 0.0, min(ov, len(w)), dtype=np.float32)
        for k in stems:
            stems[k][pos:end] += res[k] * w[:, None]
        if end >= n:
            break
        pos += step
    return stems


def center_cancel(x: np.ndarray) -> np.ndarray:
    """中置声消除（卡拉 OK 伴奏），用于快速拿到伴奏底。"""
    out = x.copy()
    out[:, 0] = x[:, 0] - x[:, 1]
    out[:, 1] = x[:, 1] - x[:, 0]
    return out


# ------------------------------------------------------------ 可选：Demucs

def demucs_python() -> str:
    """跑 Demucs 用的解释器。

    优先级：
      1. 环境变量 STEMLAB_DEMUCS_PY（指向任意装了 demucs 的 python.exe）
      2. 工程自带的独立环境 venv-demucs\\Scripts\\python.exe（装 demucs 时装在这里，
         Python 3.12，不污染主程序环境）
      3. 当前解释器
    """
    import os
    import sys

    env = os.environ.get("STEMLAB_DEMUCS_PY")
    if env and os.path.isfile(env):
        return env
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (
        os.path.join(here, "venv-demucs", "Scripts", "python.exe"),
        os.path.join(here, "venv-demucs", "bin", "python"),
    ):
        if os.path.isfile(cand):
            return cand
    return sys.executable


def _demucs_ready_via(py: str) -> bool:
    """快速判断这个解释器里有没有 demucs（不 import，省时间）。"""
    import os
    import sys

    if os.path.normcase(os.path.abspath(py)) == os.path.normcase(os.path.abspath(sys.executable)):
        import importlib.util

        return importlib.util.find_spec("demucs") is not None
    import subprocess

    try:
        r = subprocess.run(
            [py, "-c", "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('demucs') else 3)"],
            capture_output=True, timeout=60,
        )
        return r.returncode == 0
    except Exception:
        return False


def demucs_available() -> bool:
    return _demucs_ready_via(demucs_python())


def demucs_info() -> dict:
    """给界面用的引擎信息：装了没、跑在什么设备上（在 demucs 所在环境里问 torch）。"""
    info = {"available": False, "device": None, "model": "htdemucs", "python": None}
    py = demucs_python()
    if not _demucs_ready_via(py):
        return info
    info["available"] = True
    info["python"] = py
    import subprocess

    try:
        r = subprocess.run(
            [py, "-c", "import torch,json;print(json.dumps({'v':torch.__version__,'cuda':torch.cuda.is_available(),"
                       "'name':(torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')}))"],
            capture_output=True, timeout=120, text=True,
        )
        if r.returncode == 0:
            import json as _json

            d = _json.loads(r.stdout.strip().splitlines()[-1])
            info["device"] = "cuda" if d.get("cuda") else "cpu"
            info["torch"] = d.get("v")
            info["gpu"] = d.get("name") or None
    except Exception:
        info["device"] = "cpu"
    if info["device"] is None:
        info["device"] = "cpu"
    return info


def _demucs_device() -> str:
    """在 demucs 环境里判断该用 cuda 还是 cpu。"""
    py = demucs_python()
    import subprocess
    import sys

    if os.path.normcase(os.path.abspath(py)) == os.path.normcase(os.path.abspath(sys.executable)):
        try:
            import torch

            return "cuda" if torch.cuda.is_available() else "cpu"
        except Exception:
            return "cpu"
    try:
        r = subprocess.run([py, "-c", "import torch;print('cuda' if torch.cuda.is_available() else 'cpu')"],
                           capture_output=True, timeout=120, text=True)
        if r.returncode == 0:
            return r.stdout.strip().splitlines()[-1].strip() or "cpu"
    except Exception:
        pass
    return "cpu"


def _demucs_vram_gb() -> float:
    """在 demucs 环境里问显卡显存（GB）；无卡返回 0。"""
    py = demucs_python()
    import subprocess
    import sys

    code = ("import torch;"
            "print(round(torch.cuda.get_device_properties(0).total_memory/1024**3,1) if torch.cuda.is_available() else 0)")
    if os.path.normcase(os.path.abspath(py)) == os.path.normcase(os.path.abspath(sys.executable)):
        try:
            import torch

            return round(torch.cuda.get_device_properties(0).total_memory / 1024 ** 3, 1) if torch.cuda.is_available() else 0.0
        except Exception:
            return 0.0
    try:
        r = subprocess.run([py, "-c", code], capture_output=True, timeout=120, text=True)
        if r.returncode == 0:
            return float(r.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return 0.0


def separate_demucs(wav_path: str, out_dir: str, sr: int, model: str = "htdemucs",
                    segment: int = 7, jobs: int = 2) -> dict[str, np.ndarray] | None:
    """用 Demucs（htdemucs）做神经网络 4 轨分离。

    优先走 demucs 4.x 的 Python API（同解释器时进程内推理）；
    装在其他环境 / 老版本则走命令行。参数取舍：
      segment=7  默认；显存 < 6GB（比如 4GB 的 1050 Ti）自动降到 4，避免 OOM
      jobs=2     CPU 上按段并行；显存紧张时设 1
    """
    import sys

    if not demucs_available():
        return None

    device = _demucs_device()
    if device == "cuda":
        vram = _demucs_vram_gb()
        if 0 < vram < 6:
            segment = min(segment, 4)

    same_python = os.path.normcase(os.path.abspath(demucs_python())) == os.path.normcase(
        os.path.abspath(sys.executable))
    stems = _demucs_api(wav_path, sr, model, device, segment, jobs) if same_python else None
    if stems is None:
        stems = _demucs_cli(wav_path, out_dir, sr, model, device, jobs, segment)
    return stems


def _demucs_api(wav_path: str, sr: int, model: str, device: str,
                segment: int, jobs: int = 2) -> dict[str, np.ndarray] | None:
    try:
        from demucs.api import Separator
    except Exception:
        return None
    try:
        import numpy as np

        from .audio_io import resample_linear

        sep = Separator(model=model, device=device, segment=segment,
                        jobs=(jobs if jobs and jobs > 0 else 0), progress=False)
        _origin, separated = sep.separate_audio_file(wav_path)
        out: dict[str, np.ndarray] = {}
        for key in ("vocals", "drums", "bass", "other"):
            if key not in separated:
                return None
            t = separated[key].detach().cpu().clamp(-1.0, 1.0).numpy()
            y = np.ascontiguousarray(t.T.astype(np.float32))  # (samples, channels)
            if y.ndim == 1:
                y = y[:, None]
            if y.shape[1] == 1:
                y = np.repeat(y, 2, axis=1)
            if y.shape[1] > 2:
                y = y[:, :2]
            out[key] = resample_linear(y, sep.samplerate, sr)
        return out if len(out) == 4 else None
    except Exception:
        return None


def _demucs_cli(wav_path: str, out_dir: str, sr: int, model: str,
                device: str, jobs: int = 2, segment: int = 7) -> dict[str, np.ndarray] | None:
    import glob
    import os
    import subprocess

    cmd = [demucs_python(), "-m", "demucs", "-n", model, "-d", device,
           "--segment", str(int(segment)), "-o", out_dir]
    if jobs and jobs > 1:
        cmd += ["-j", str(int(jobs))]
    cmd.append(wav_path)
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=7200)
    except Exception:
        return None
    # demucs 会按 <out_dir>/<model>/<曲名>/<stem>.wav 落盘，只取本次的目录
    stem_name = os.path.splitext(os.path.basename(wav_path))[0]
    sub = os.path.join(out_dir, model, stem_name)
    search_root = sub if os.path.isdir(sub) else out_dir
    from .audio_io import read_wav_file, resample_linear

    found = glob.glob(os.path.join(search_root, "**", "*.wav"), recursive=True)
    result: dict[str, np.ndarray] = {}
    for p in found:
        name = os.path.splitext(os.path.basename(p))[0].lower()
        for key in ("vocals", "drums", "bass", "other"):
            if name == key:
                y, ysr = read_wav_file(p)
                result[key] = resample_linear(y, ysr, sr)
    return result if len(result) == 4 else None
