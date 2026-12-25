"""混音导出：按每轨音量/声像/静音独奏/起始时间 + 每轨效果器合成，输出 WAV（可选 MP3）。"""
from __future__ import annotations

import os
import subprocess

import numpy as np

from . import fx as fxmod
from . import release
from .audio_io import PROJECT_SR, read_wav_file, write_wav


def _pan_gains(pan: float) -> tuple[float, float]:
    """等功率声像。"""
    theta = (float(np.clip(pan, -1.0, 1.0)) + 1.0) * np.pi / 4.0
    return float(np.cos(theta)), float(np.sin(theta))


def _track_signal(t: dict, sr: int) -> tuple[np.ndarray, np.ndarray | None]:
    """读一轨并过它的效果器链，返回 (干声, 混响发送量或 None)。"""
    y, ysr = read_wav_file(t["path"])
    if ysr != sr:
        from .audio_io import resample_linear

        y = resample_linear(y, ysr, sr)
    if y.ndim == 1:
        y = np.stack([y, y], axis=1)
    fx = fxmod.sanitize_track_fx(t.get("fx"))
    return fxmod.apply_track(y, sr, fx)


def tail_seconds(master_fx: dict | None) -> float:
    """混响尾巴，导出时留够长度，别把混响掐断。"""
    mf = fxmod.sanitize_master_fx(master_fx)
    return float(mf["rev"]["size"]) if mf["rev"]["return"] > 0.001 else 0.0


def build_mix(tracks: list[dict], sr: int = PROJECT_SR, master_gain: float = 1.0,
              limit: bool = True, master_fx: dict | None = None) -> np.ndarray:
    any_solo = any(t.get("solo") for t in tracks)
    mf = fxmod.sanitize_master_fx(master_fx)
    tail = tail_seconds(mf)
    total = 0.0
    for t in tracks:
        total = max(total, float(t.get("start", 0.0)) + float(t.get("duration", 0.0)))
    total = max(total, 1.0) + tail
    n = int(round(total * sr)) + sr // 10
    mix = np.zeros((n, 2), dtype=np.float32)
    bus = np.zeros((n, 2), dtype=np.float32)
    any_send = False

    for t in tracks:
        muted = bool(t.get("mute")) or (any_solo and not t.get("solo"))
        if muted:
            continue
        path = t.get("path")
        if not path or not os.path.isfile(path):
            continue
        y, send = _track_signal(t, sr)
        gl, gr = _pan_gains(t.get("pan", 0.0))
        gain = float(t.get("gain", 1.0))
        i = int(round(float(t.get("start", 0.0)) * sr))
        j = min(n, i + y.shape[0])
        if j <= i:
            continue
        seg = y[: j - i]
        mix[i:j, 0] += seg[:, 0] * gain * gl * 1.4142
        mix[i:j, 1] += seg[:, 1] * gain * gr * 1.4142
        if send is not None:
            any_send = True
            s = send[: j - i] * gain
            bus[i:j, 0] += s[:, 0] * gl * 1.4142
            bus[i:j, 1] += s[:, 1] * gr * 1.4142

    if any_send and mf["rev"]["return"] > 0.001:
        ir = fxmod.make_ir(sr, mf["rev"]["size"], mf["rev"]["damp"])
        wet = fxmod.convolve(bus, ir) * float(mf["rev"]["return"])
        m = min(mix.shape[0], wet.shape[0])
        mix[:m] += wet[:m]

    mix *= float(master_gain)

    # 人味处理链（磁带 / 噪声床 / 漂移），放在限幅之前
    mix = fxmod.master_chain(mix, sr, mf)

    if mf["limiter"]["on"] and limit:
        mix = fxmod.limit(mix, sr, mf["limiter"]["ceiling"], mf["limiter"]["release"])
    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0.999:
        mix *= 0.999 / peak
    return mix


def send_channel(send: np.ndarray, t: dict, gain: float, gain_side: float) -> np.ndarray:
    """（保留给外部调用）混响发送量按轨道音量与声像一起算。"""
    return send.astype(np.float32, copy=True) * float(gain) * float(gain_side) * 1.4142


def export_stem(t: dict, sr: int, master_fx: dict | None = None) -> np.ndarray:
    """单轨导出（含它自己的效果器与混响尾巴），可直接当 stem 用。"""
    mf = fxmod.sanitize_master_fx(master_fx)
    y, send = _track_signal(t, sr)
    gl, gr = _pan_gains(t.get("pan", 0.0))
    gain = float(t.get("gain", 1.0))
    tail = tail_seconds(mf)
    n = y.shape[0] + int(sr * tail)
    out = np.zeros((n, 2), dtype=np.float32)
    out[: y.shape[0], 0] += y[:, 0] * gain * gl * 1.4142
    out[: y.shape[0], 1] += y[:, 1] * gain * gr * 1.4142
    if send is not None and mf["rev"]["return"] > 0.001:
        ir = fxmod.make_ir(sr, mf["rev"]["size"], mf["rev"]["damp"])
        wet = fxmod.convolve(send, ir) * float(mf["rev"]["return"])
        wet[:, 0] *= gain * gl * 1.4142
        wet[:, 1] *= gain * gr * 1.4142
        m = min(out.shape[0], wet.shape[0])
        out[:m] += wet[:m]
    return out



def export_mp3(wav_path: str, mp3_path: str, bitrate: str = "320k") -> bool:
    """MP3 导出。

    优先用内置的 lameenc（pip 附带 LAME，不依赖任何外部程序，拷到没装剪映/ffmpeg 的
    电脑上也能用）；lameenc 缺失时才退回本机 ffmpeg。
    """
    if _write_mp3_lameenc(wav_path, mp3_path, bitrate):
        return True

    from .audio_io import find_ffmpeg, mp3_encoder

    ff = find_ffmpeg()
    if not ff:
        return False
    enc = mp3_encoder(ff)
    if not enc:
        return False
    try:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", wav_path,
                        "-c:a", enc, "-b:a", bitrate, mp3_path],
                       check=True, capture_output=True, timeout=600)
        return os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 1024
    except Exception:
        return False


def _write_mp3_lameenc(wav_path: str, mp3_path: str, bitrate: str = "320k") -> bool:
    """纯 Python 打包的 LAME 编码器写入 MP3，失败返回 False。"""
    try:
        import lameenc
    except ImportError:
        return False
    try:
        x, sr = read_wav_file(wav_path)
        if x.ndim == 1:
            x = np.stack([x, x], axis=1)
        kbps = int(str(bitrate).rstrip("kK") or 320)
        enc = lameenc.Encoder()
        enc.set_bit_rate(max(32, min(320, kbps)))
        enc.set_in_sample_rate(int(sr))
        enc.set_channels(2)
        enc.set_quality(2)  # 0 最好最慢，2 约等于 VBR -V2 的起点
        pcm = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2")
        data = enc.encode(np.ascontiguousarray(pcm).tobytes()) + enc.flush()
        tmp = mp3_path + ".part"
        with open(tmp, "wb") as f:
            f.write(bytes(data))
        os.replace(tmp, mp3_path)
        return os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 1024
    except Exception:
        return False


def export_mix(tracks: list[dict], out_dir: str, filename: str, fmt: str = "wav",
               master_gain: float = 1.0, master_fx: dict | None = None,
               end: dict | None = None, loud: dict | None = None,
               trim: dict | None = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    mix = build_mix(tracks, master_gain=master_gain, master_fx=master_fx)
    # 顺序：先裁头尾空白 → 再拉响度 → 最后做淡出与尾部静音（淡出必须压在所有增益之后）
    trim_info = {"applied": False}
    if trim and trim.get("on"):
        mix, trim_info = release.trim_edges(
            mix, PROJECT_SR,
            head=float(trim.get("head", 1.5) or 0.0),
            tail=float(trim.get("tail", 0.5) or 0.0))
    loud_info = {"applied": False}
    if loud and loud.get("on"):
        mix, loud_info = release.make_loud(mix, PROJECT_SR, loud)
    mix, end_info = release.make_end(mix, PROJECT_SR, end)
    safe = "".join(c for c in filename if c not in r'\/:*?"<>|').strip() or "mixdown"
    wav_path = os.path.join(out_dir, f"{safe}.wav")
    write_wav(wav_path, mix, PROJECT_SR, 24)
    result = {"wav": wav_path, "mp3": None, "duration": round(mix.shape[0] / PROJECT_SR, 3),
              "end": end_info, "loud": loud_info, "trim": trim_info}
    if fmt == "mp3":
        mp3_path = os.path.join(out_dir, f"{safe}.mp3")
        if export_mp3(wav_path, mp3_path):
            result["mp3"] = mp3_path
        else:
            # 别让用户点着 MP3 却只拿到 WAV 还不知道为什么
            result["mp3_error"] = "MP3 编码不可用（未装 lameenc，也没找到 ffmpeg），这次只导出了 WAV"
    return result
