"""WAV 读写与基础音频工具（仅依赖 numpy + 标准库）。

工程内部统一格式：48 kHz / 立体声 / 32-bit float 内存表示，落盘为 24-bit PCM WAV。
"""
from __future__ import annotations

import io
import os
import struct
import time
import wave

import numpy as np

PROJECT_SR = 48000


# ---------------------------------------------------------------- 读取

class WavFormatError(ValueError):
    """WAV 容器无法解析（非法文件 / 非 PCM 编码 / 非 WAV 容器）。"""


def _parse_riff(data: bytes) -> tuple[int, int, int, int, bytes]:
    """手写 RIFF 解析，兼容 PCM / IEEE float / WAVE_FORMAT_EXTENSIBLE。

    返回 (audio_format, channels, sample_rate, bits, data_chunk)。
    跳过 LIST / bext / fact 等任意未知 chunk，容忍奇数长度填充。
    """
    if len(data) < 12 or data[0:4] not in (b"RIFF", b"RF64") or data[8:12] != b"WAVE":
        raise WavFormatError("不是合法的 WAV 文件（RIFF/WAVE 标识缺失）")

    pos = 12
    fmt = None
    payload = None
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body_start = pos + 8
        if cid == b"fmt ":
            fmt = data[body_start:body_start + max(size, 16)]
        elif cid == b"data":
            end = body_start + size
            if size in (0, 0xFFFFFFFF) or end > len(data):
                end = len(data)
            payload = data[body_start:end]
        pos = body_start + size + (size & 1)

    if fmt is None or len(fmt) < 16:
        raise WavFormatError("WAV 缺少 fmt 段")
    if payload is None:
        raise WavFormatError("WAV 缺少 data 段（无音频数据）")

    afmt, nch, sr = struct.unpack("<HHI", fmt[0:8])
    bits = struct.unpack("<H", fmt[14:16])[0]
    if afmt == 0xFFFE and len(fmt) >= 40:  # EXTENSIBLE：真实格式在 sub-format GUID 首两字节
        afmt = struct.unpack("<H", fmt[24:26])[0]
    return afmt, nch, sr, bits, payload


def read_wav_bytes(data: bytes) -> tuple[np.ndarray, int]:
    """解析 WAV 字节流 -> (float32 [n, 2] in -1..1, sample_rate)。

    支持 PCM 8/16/24/32 bit、IEEE float 32/64 bit、WAVE_FORMAT_EXTENSIBLE。
    """
    afmt, nch, sr, bits, raw = _parse_riff(data)
    if nch <= 0:
        raise WavFormatError("WAV 声道数为 0")

    if afmt == 1:  # 整数 PCM
        if bits == 8:
            x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif bits == 16:
            x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif bits == 24:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            v = np.where(v >= 2**23, v - 2**24, v)
            x = v.astype(np.float32) / 8388608.0
        elif bits == 32:
            x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
        else:
            raise WavFormatError(f"不支持的 PCM 位深: {bits} bit（支持 8/16/24/32）")
    elif afmt == 3:  # IEEE 浮点
        if bits == 32:
            x = np.frombuffer(raw, dtype="<f4").astype(np.float32)
        elif bits == 64:
            x = np.frombuffer(raw, dtype="<f8").astype(np.float32)
        else:
            raise WavFormatError(f"不支持的浮点位深: {bits} bit（支持 32/64）")
        x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
    else:
        raise WavFormatError(
            f"WAV 内部编码为格式 {afmt}，不是未压缩 PCM。"
            "请用 MP3/FLAC 直接导入，或先另存为标准 WAV"
        )

    if x.size % nch:
        x = x[: x.size - x.size % nch]
    x = x.reshape(-1, nch)
    if nch == 1:
        x = np.repeat(x, 2, axis=1)
    elif nch > 2:
        x = x[:, :2]
    return np.ascontiguousarray(x, dtype=np.float32), sr


def read_wav_file(path: str) -> tuple[np.ndarray, int]:
    with open(path, "rb") as f:
        return read_wav_bytes(f.read())


def decode_with_ffmpeg_bytes(data: bytes, sr: int = PROJECT_SR,
                             ext: str = "") -> tuple[np.ndarray, int]:
    """用 ffmpeg 把任意音频字节流解码成 48 kHz 立体声 float32。

    仅作为 WAV 解析失败时的兜底（flac/mp3/m4a/ogg/wma/aiff…）。
    注意：MP4/M4A 这类容器把索引（moov atom）放在文件尾部，从 pipe 喂进去 ffmpeg
    没法回跳，会报 "Invalid data found"。所以先落盘成临时文件再解码——顺带也支持了
    需要 seek 的 aiff/ape/caf。ext 用来给临时文件一个正确后缀，ffmpeg 靠它选 demuxer。
    """
    import subprocess
    import tempfile

    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("未找到 ffmpeg，无法解码该格式（请改用 WAV，或跑 tools\\fetch_ffmpeg.py 装进 bin\\）")
    suffix = (ext or "").lower()
    if not suffix.startswith("."):
        suffix = "." + suffix if suffix else ".bin"
    tmpdir = tempfile.mkdtemp(prefix="stemlab_dec_")
    tmp_in = os.path.join(tmpdir, "in" + suffix)
    try:
        with open(tmp_in, "wb") as f:
            f.write(data)
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-i", tmp_in,
               "-vn", "-ac", "2", "-ar", str(sr), "-f", "f32le", "pipe:1"]
        proc = subprocess.run(cmd, capture_output=True, timeout=900)
        if proc.returncode != 0 or not proc.stdout:
            msg = proc.stderr.decode("utf-8", "ignore").strip().splitlines()
            raise RuntimeError(msg[-1] if msg else f"ffmpeg 返回 {proc.returncode}")
        x = np.frombuffer(proc.stdout, dtype="<f4").astype(np.float32)
    finally:
        try:
            os.remove(tmp_in)
            os.rmdir(tmpdir)
        except OSError:
            pass
    if x.size % 2:
        x = x[:-1]
    x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0).reshape(-1, 2)
    if x.shape[0] == 0:
        raise RuntimeError("解码结果为空")
    return np.ascontiguousarray(x), sr


# ---------------------------------------------------------------- 写出

def write_wav(path: str, x: np.ndarray, sr: int = PROJECT_SR, bits: int = 24) -> None:
    """写立体声 WAV；超幅时整体等比衰减，保持相对电平。"""
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    x = np.nan_to_num(x.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak > 0.999:
        x = x * (0.999 / peak)

    if bits == 16:
        data = np.clip(x, -1, 1)
        payload = (data * 32767.0).astype("<i2").tobytes()
        sample_width = 2
    elif bits == 24:
        v = (np.clip(x, -1, 1) * 8388607.0).astype(np.int32)
        b = v.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3]
        payload = b.tobytes()
        sample_width = 3
    elif bits == 32:
        payload = (np.clip(x, -1, 1) * 2147483647.0).astype("<i4").tobytes()
        sample_width = 4
    else:
        raise ValueError("bits 必须为 16/24/32")

    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(sample_width)
        w.setframerate(int(sr))
        w.writeframes(payload)


# ---------------------------------------------------------------- 工具

def patch_wav_region(path: str, x: np.ndarray, start_sample: int,
                     sr: int = PROJECT_SR, bits: int = 24) -> bool:
    """只改写已有 WAV 的某一段采样（音符级编辑用）。

    整轨 4 分钟 24 bit 重写一次要 1.7 s，改成"只写改动的小节"就是几十毫秒。
    返回 False 表示文件结构不认识/长度对不上，调用方应该退回整轨重写。
    """
    import struct as _struct

    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError:
        return False
    if len(head) < 44 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return False
    pos, doff = 12, None
    while pos + 8 <= len(head):
        cid = head[pos:pos + 4]
        size = _struct.unpack("<I", head[pos + 4:pos + 8])[0]
        if cid == b"data":
            doff = pos + 8
            break
        pos += 8 + size + (size & 1)
    if doff is None:
        return False
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    x = np.nan_to_num(x.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    x = np.clip(x, -1.0, 1.0)
    if bits == 16:
        payload = (x * 32767.0).astype("<i2").tobytes()
        width = 2
    elif bits == 24:
        v = (x * 8388607.0).astype(np.int32)
        payload = v.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
        width = 3
    elif bits == 32:
        payload = (x * 2147483647.0).astype("<i4").tobytes()
        width = 4
    else:
        return False
    frame = 2 * width
    off = doff + int(max(0, start_sample)) * frame
    try:
        with open(path, "r+b") as f:
            f.seek(0, os.SEEK_END)
            if off + len(payload) > f.tell():
                return False
            f.seek(off)
            f.write(payload)
    except OSError:
        return False
    return True

def resample_sinc(x: np.ndarray, sr_in: int, sr_out: int = PROJECT_SR) -> np.ndarray:
    """频域重采样（带限插值），44.1k → 48k 这类转换不会把高频搞糊。

    直接用 FFT 做带限插值：升采样补零、降采样截断（等价砖墙抗混叠）。
    比线性插值干净得多（实测 5 kHz 正弦：线性 32 dB，这里 ~100 dB），
    速度也比逐点 sinc 卷积快一个数量级。名字保留 sinc 是为了兼容调用方。
    """
    if sr_in == sr_out or x.size == 0:
        return x
    x = np.asarray(x)
    squeeze = x.ndim == 1
    if squeeze:
        x = x[:, None]
    x = x.astype(np.float64, copy=False)
    n_in, nch = x.shape
    n_out = int(round(n_in * float(sr_out) / float(sr_in)))
    if n_out <= 0:
        return np.zeros((0,) if squeeze else (0, nch), dtype=np.float32)
    half = n_out // 2 + 1
    gain = float(n_out) / float(n_in)
    out = np.empty((n_out, nch), dtype=np.float32)
    for ch in range(nch):
        spec = np.fft.rfft(x[:, ch])
        if n_out >= n_in:
            dst = np.zeros(half, dtype=np.complex128)
            dst[:spec.size] = spec
        else:
            dst = spec[:half].copy()
        out[:, ch] = (np.fft.irfft(dst, n_out) * gain).astype(np.float32)
    return out[:, 0] if squeeze else out


def resample_linear(x: np.ndarray, sr_in: int, sr_out: int = PROJECT_SR) -> np.ndarray:
    """旧名字，保留兼容；实际已经换成加窗 sinc（线性插值会糊高频）。"""
    return resample_sinc(x, sr_in, sr_out)


def duration_of(x: np.ndarray, sr: int) -> float:
    return float(x.shape[0]) / float(sr)


def peak_of(x: np.ndarray) -> float:
    return float(np.max(np.abs(x))) if x.size else 0.0


def rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return -120.0
    r = float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))
    return 20.0 * np.log10(max(r, 1e-9))


def apply_fade(x: np.ndarray, sr: int, fade_in: float = 0.002, fade_out: float = 0.01) -> np.ndarray:
    """极短交叉淡入淡出，避免拼接处爆音。"""
    n = x.shape[0]
    fi = min(int(fade_in * sr), n // 2)
    fo = min(int(fade_out * sr), n // 2)
    if fi > 0:
        x[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 0:
        x[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
    return x


def mp3_backend() -> str | None:
    """当前可用的 MP3 编码方案：'lameenc'（内置）> 'ffmpeg'（本机外部程序）。"""
    import importlib.util

    if importlib.util.find_spec("lameenc") is not None:
        return "lameenc"
    if find_ffmpeg() and mp3_encoder():
        return "ffmpeg"
    return None


def mp3_encoder(ff: str | None = None) -> str | None:
    """探测可用的 MP3 编码器（libmp3lame 优先，退到 Windows 自带 mp3_mf）。"""
    import re
    import subprocess

    ff = ff or find_ffmpeg()
    if not ff:
        return None
    try:
        out = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True,
                             text=True, timeout=30, errors="ignore").stdout
    except Exception:
        return None
    for name in ("libmp3lame", "libshine", "mp3_mf"):
        if re.search(r"\b" + name + r"\b", out):
            return name
    return None


_FF_CACHE: list = []          # [path, 时间戳] 软缓存 60 秒，装完 ffmpeg 不用重启服务
_FF_SOURCE: list = []         # ['bundled' | 'pip' | 'path' | 'system']


def ffmpeg_source() -> tuple[str | None, str | None]:
    """返回 (ffmpeg 路径, 来源)。来源：bundled=工程自带 bin\\，pip=imageio-ffmpeg 包内，
    path=系统 PATH，system=本机其他软件目录（剪映等），None=没有。"""
    p = find_ffmpeg()
    return p, (_FF_SOURCE[0] if p and _FF_SOURCE else None)


def find_ffmpeg() -> str | None:
    """找 ffmpeg，顺序：环境变量 → 工程 bin\\ → imageio-ffmpeg 自带 → PATH → 常见安装位置。

    前两项都是"装一次就不用管"的自包含方案，不需要用户去别处找：
    - 工程 bin\\ffmpeg.exe：跑 tools\\fetch_ffmpeg.py 自动下进来，整个文件夹拷到别的电脑照样能用；
    - imageio-ffmpeg：`pip install imageio-ffmpeg`，二进制就躺在 site-packages 里。
    """
    if _FF_CACHE and time.time() - _FF_CACHE[1] < 60:
        return _FF_CACHE[0] or None
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"

    def hit(path: str, kind: str) -> str:
        _FF_CACHE[:] = [path, time.time()]
        _FF_SOURCE[:] = [kind]
        return path

    env = (os.environ.get("STEMLAB_FFMPEG") or "").strip()
    if env and os.path.isfile(env):
        return hit(env, "bundled")

    local = os.path.join(here, "bin", exe)
    if os.path.isfile(local):
        return hit(local, "bundled")

    try:  # pip 装的包自带二进制，无需去 PATH 里碰运气
        import imageio_ffmpeg

        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.isfile(p):
            return hit(p, "pip")
    except Exception:
        pass

    from shutil import which

    p = which("ffmpeg")
    if p:
        return hit(p, "path")

    for cand in (
        r"D:\Application\JianyingPro",
        r"C:\Program Files\ffmpeg\bin",
        r"D:\Application\videdown-1.2.9",
    ):
        if not os.path.isdir(cand):
            continue
        for root, _dirs, files in os.walk(cand):
            if exe in files:
                return hit(os.path.join(root, exe), "system")
    _FF_CACHE[:] = ["", time.time()]
    _FF_SOURCE[:] = [None]
    return None
