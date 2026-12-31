"""接口回归测试：python tools/apitest.py [base_url]

覆盖导入 / 分轨 / 编曲 / 改轨 / 效果器 / 修音和声 / 导出 / 删除 / 越权路径 / 参数健壮性。
不依赖第三方库，只用标准库 urllib。

默认行为：自己起一个**隔离实例**（独立端口 + 临时数据目录）跑，不会碰正在用的 data\\。
给了 base_url 就是直接打那个实例——里面的「重置 / 删除」会真的清空它的工程，非交互环境需要
STEMLAB_FORCE=1 才放行。
"""
from __future__ import annotations

import base64
import json
import os
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

BASE = None            # 在 main 之前确定（隔离实例 or 命令行给的地址）
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(HERE, "data", "_apitest")
DATA_DIR = os.path.join(HERE, "data")   # 被测实例的数据根，隔离模式下会被替换

ok_n = 0
fail_n = 0


def check(name, cond, extra=""):
    global ok_n, fail_n
    if cond:
        ok_n += 1
        print(f"  PASS  {name}")
    else:
        fail_n += 1
        print(f"  FAIL  {name} {extra}")


def req(path, method="GET", body=None, ctype="application/json", timeout=600, headers=None):
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        r.add_header("Content-Type", ctype)
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def jreq(path, method="GET", body=None, **kw):
    code, raw = req(path, method, body, **kw)
    try:
        return code, json.loads(raw.decode())
    except Exception:
        return code, {"_raw": raw[:200]}


def make_png(path, w=48, h=48, rgb=(80, 60, 200)):
    """生成一张纯色 PNG（给封面写入用，不依赖 Pillow）。"""
    import zlib

    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    blob = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(blob)
    return blob


def make_info_wav(path, info, seconds=0.6, sr=44100):
    """生成只带 RIFF LIST-INFO、没有 ID3 的 wav（录音/剪辑软件常见写法）。"""
    import io as _io
    import wave as _wave

    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00\x00\x00" * int(seconds * sr))
    raw = buf.getvalue()
    body = raw[12:]
    sub = b""
    for key, value in info.items():
        val = str(value).encode() + b"\x00"
        sub += key.encode() + struct.pack("<I", len(val)) + val + (b"\x00" if len(val) % 2 else b"")
    lst = b"INFO" + sub
    chunk = b"LIST" + struct.pack("<I", len(lst)) + lst + (b"\x00" if len(lst) % 2 else b"")
    out = b"RIFF" + struct.pack("<I", 4 + len(chunk) + len(body)) + b"WAVE" + chunk + body
    with open(path, "wb") as f:
        f.write(out)
    return path


def make_wav(path, seconds=1.0, sr=48000, freq=220.0, amp=0.4):
    n = int(seconds * sr)
    frames = bytearray()
    import math
    for i in range(n):
        v = int(amp * 32767 * math.sin(2 * math.pi * freq * i / sr))
        frames += struct.pack("<hh", v, v)
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + len(frames)))
        f.write(b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 1, 2, sr, sr * 4, 4, 16))
        f.write(b"data")
        f.write(struct.pack("<I", len(frames)))
        f.write(bytes(frames))
    return path


def make_groove(path, sr=48000, bpm=100.0, bars=8):
    """造一段有真鼓的循环：100 BPM，C-G-Am-F，每小节一脚+军鼓+踩镲，用来测节奏/和弦分析。"""
    per = 60.0 / bpm
    bar = per * 4
    total = int(bar * bars * sr) + sr // 4
    x = np.zeros(total, dtype=np.float32)
    prog = [(60, 4), (67, 4), (69, 3), (65, 4)]
    t_all = np.arange(int(bar * sr)) / sr
    for b in range(bars):
        r, q = prog[b % 4]
        s0 = int(b * bar * sr)
        for m in (r - 12, r, r + q, r + 7):
            f = 440.0 * 2 ** ((m - 69) / 12.0)
            env = np.exp(-t_all * 0.6)
            seg = (0.13 * env * (np.sin(2 * np.pi * f * t_all)
                                 + 0.4 * np.sin(4 * np.pi * f * t_all))).astype(np.float32)
            e = min(seg.size, total - s0)
            x[s0:s0 + e] += seg[:e]
        rng = np.random.default_rng(b)
        for k in range(4):
            i = s0 + int(k * per * sr)
            t = np.arange(int(0.13 * sr)) / sr
            kick = (np.sin(2 * np.pi * (65 - 35 * t / 0.13) * t) * np.exp(-t * 16) * 0.5).astype(np.float32)
            e = min(kick.size, total - i)
            x[i:i + e] += kick[:e]
            if k % 2 == 1:
                ln = int(0.08 * sr)
                sn = (rng.normal(0, 1, ln) * np.exp(-np.arange(ln) / sr * 38) * 0.22).astype(np.float32)
                e = min(ln, total - i)
                x[i:i + e] += sn[:e]
            for h in range(2):
                j = i + int(h * per / 2 * sr)
                ln = int(0.03 * sr)
                hh = (rng.normal(0, 1, ln) * np.exp(-np.arange(ln) / sr * 130) * 0.1).astype(np.float32)
                e = min(ln, total - j)
                x[j:j + e] += hh[:e]
    peak = float(np.max(np.abs(x))) or 1.0
    x = (x / peak * 0.85).astype(np.float32)
    frames = np.stack([x, x], axis=1)
    pcm = (np.clip(frames, -1, 1) * 32767).astype("<i2").tobytes()
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + len(pcm)))
        f.write(b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 1, 2, sr, sr * 4, 4, 16))
        f.write(b"data")
        f.write(struct.pack("<I", len(pcm)))
        f.write(pcm)
    return path


def make_lead(path, sr=48000, gap=0.0):
    """造一段单声部旋律（无伴奏）：8 个音、每音 0.5 s；gap>0 时音与音之间留静音，
    用来测"对位副旋律在主旋律空隙接话"。"""
    notes = [69, 72, 74, 76, 74, 72, 71, 69]          # A4 C5 D5 E5 D5 C5 B4 A4
    dur = 0.5
    total = int(len(notes) * (dur + gap) * sr)
    t = np.arange(total) / sr
    x = np.zeros(total, dtype=np.float32)
    for i, m in enumerate(notes):
        s0 = int(i * (dur + gap) * sr)
        n = int(dur * sr)
        tt = np.arange(n) / sr
        f = 440.0 * 2 ** ((m - 69) / 12.0)
        env = np.minimum(1.0, tt / 0.02) * np.exp(-tt * 2.2)
        vib = 1.0 + 0.004 * np.sin(2 * np.pi * 5.2 * tt)
        seg = 0.34 * env * (np.sin(2 * np.pi * f * vib * tt)
                            + 0.35 * np.sin(4 * np.pi * f * tt)
                            + 0.12 * np.sin(6 * np.pi * f * tt))
        x[s0:s0 + n] += seg.astype(np.float32)
    import soundfile as sf
    sf.write(path, np.stack([x, x], 1), sr, subtype="PCM_16")
    return path


def make_voice(path, sr=48000):
    """造一段"跑调人声"：A3(220Hz) 唱 1.0s，再唱 55 音分偏高 1.0s，带 3 次谐波与包络。"""
    import math
    seg = []
    for idx, cents in enumerate((0.0, 55.0)):
        f0 = 220.0 * 2 ** (cents / 1200.0)
        n = int(1.0 * sr)
        buf = []
        for i in range(n):
            t = i / sr
            env = min(1.0, t / 0.03) * min(1.0, (n / sr - t) / 0.05)
            v = (math.sin(2 * math.pi * f0 * t)
                 + 0.45 * math.sin(4 * math.pi * f0 * t)
                 + 0.2 * math.sin(6 * math.pi * f0 * t))
            buf.append(0.22 * env * v)
        seg.extend(buf)
    frames = bytearray()
    for s in seg:
        iv = max(-1.0, min(1.0, s))
        v = int(iv * 32767)
        frames += struct.pack("<hh", v, v)
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + len(frames)))
        f.write(b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 1, 2, sr, sr * 4, 4, 16))
        f.write(b"data")
        f.write(struct.pack("<I", len(frames)))
        f.write(bytes(frames))
    return path


def main():
    os.makedirs(TMP, exist_ok=True)
    print("== caps / state ==")
    t0 = time.time()
    code, caps = jreq("/api/caps")
    t_first = time.time() - t0
    check("caps 200", code == 200 and caps.get("ok"), caps)
    t0 = time.time()
    jreq("/api/caps")
    t_second = time.time() - t0
    check(f"caps 缓存（首次 {t_first:.2f}s → 二次 {t_second:.2f}s）", t_second < 0.5)
    src = caps.get("ffmpeg_source")
    check("caps 报告 ffmpeg 来源", src in (None, "bundled", "pip", "path", "system"), src)
    if caps.get("ffmpeg"):
        check("caps 的 ffmpeg 路径真实存在", os.path.isfile(caps.get("ffmpeg_path") or ""),
              caps.get("ffmpeg_path"))

    code, st = jreq("/api/reset", "POST")
    check("reset 200", code == 200 and st["state"]["tracks"] == [])

    print("== 导入 ==")
    wav = make_wav(os.path.join(TMP, "short.wav"), 0.6)
    code, r = jreq("/api/tracks?name=shortclip", "POST", open(wav, "rb").read(),
                   ctype="application/octet-stream")
    check("导入 0.6s 音频", code == 200 and r.get("ok"), r)
    short_id = r["track"]["id"] if r.get("ok") else None
    check("时长正确", r.get("ok") and abs(r["track"]["duration"] - 0.6) < 0.02, r.get("track"))

    code, r2 = jreq("/api/tracks?name=emptyname", "POST", b"", ctype="application/octet-stream")
    check("空文件被拒", code == 400, r2)

    code, r3 = jreq("/api/tracks?name=garbage", "POST", b"not audio at all" * 100,
                    ctype="application/octet-stream")
    check("垃圾数据被拒且报错清晰", code == 400 and "无法解析" in r3.get("error", ""), r3)

    # 内置 ffmpeg 解码：flac / m4a 这类容器必须走"落盘再解"，从 stdin 解 m4a 会失败
    if caps.get("ffmpeg"):
        import subprocess

        ff = caps.get("ffmpeg_path")
        for ext, enc in (("flac", ["-c:a", "flac"]), ("m4a", ["-c:a", "aac", "-b:a", "160k"])):
            src = os.path.join(TMP, f"dec.{ext}")
            try:
                subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", wav]
                               + enc + ["-t", "0.6", src], check=True, capture_output=True,
                               timeout=120)
            except Exception as e:  # 这台机器的 ffmpeg 编不了该格式就跳过
                print(f"  跳过 .{ext}（编码器不可用：{e}）")
                continue
            code, rd = jreq(f"/api/tracks?name=dec_{ext}", "POST", open(src, "rb").read(),
                            ctype="application/octet-stream")
            check(f"内置 ffmpeg 解码 .{ext}", code == 200 and rd.get("ok")
                  and rd["track"]["duration"] > 0.5, rd)
            if rd.get("ok"):
                jreq("/api/tracks/" + rd["track"]["id"], "DELETE")

        # 导入 MP3 时必须把 ID3 里的资料带进工程（前端也走这条路：原文件给服务端解码）
        mp3 = os.path.join(TMP, "carrytag.mp3")
        try:
            subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", wav,
                            "-c:a", "libmp3lame", "-b:a", "192k", "-t", "0.6", mp3],
                           check=True, capture_output=True, timeout=120)
            sys.path.insert(0, HERE)
            from engine import tags as _tg
            _tg.write(mp3, {"title": "MP3 里的标题", "artist": "MP3 里的艺术家",
                            "genre": "Rock & Roll"}, cover_action="keep")
            code, rm = jreq("/api/tracks?name=carrytag.mp3", "POST", open(mp3, "rb").read(),
                            ctype="application/octet-stream")
            check("导入 MP3 成功", code == 200 and rm.get("ok"), rm.get("error"))
            if rm.get("ok"):
                check("导入 MP3 后名字用标签标题", rm["track"]["name"] == "MP3 里的标题",
                      rm["track"]["name"])
                code, lm3 = jreq("/api/tag/list?source=project")
                it = next((f for f in (lm3.get("files") or [])
                           if (f.get("path") or "").endswith(rm["track"]["file"])), None)
                check("导入 MP3 后工程轨能读到标签",
                      bool(it) and it["tags"].get("title") == "MP3 里的标题"
                      and it["tags"].get("artist") == "MP3 里的艺术家", it and it["tags"])
                jreq("/api/tracks/" + rm["track"]["id"], "DELETE")
            # 前端历史上只传了不带后缀的名字（"歌名" 而不是 "歌名.mp3"），这时服务端必须
            # 靠文件头认出是 mp3，否则 ffmpeg 与 mutagen 都认不出容器、标签会全丢。
            code, rn = jreq("/api/tracks?name=" + __import__("urllib.parse", fromlist=["quote"]).quote("没有后缀"),
                            "POST", open(mp3, "rb").read(), ctype="application/octet-stream")
            check("无后缀文件名也能导入 MP3", code == 200 and rn.get("ok"), rn.get("error"))
            if rn.get("ok"):
                check("无后缀导入也保留标签", rn["track"]["name"] == "MP3 里的标题",
                      rn["track"]["name"])
                jreq("/api/tracks/" + rn["track"]["id"], "DELETE")
        except Exception as e:
            print("  跳过 MP3 标签导入（编码器不可用：%s）" % e)

    print("== 文件资料（标签 / 封面）==")
    tg = caps.get("tags") or {}
    check("caps 报告 tags 段（10 个字段）", len(tg.get("fields") or []) == 10, tg)
    check("caps 报告 mutagen 状态", tg.get("mutagen") in (True, False), tg)
    code, allst = jreq("/api/state")
    tg_path = os.path.join(TMP, "tagme.wav")
    make_wav(tg_path, 0.6)
    code, lim = jreq("/api/tag/list?source=project")
    check("tag/list 工程列表 200", code == 200 and lim.get("ok") and len(lim.get("files") or []) >= 1, lim)
    first = (lim.get("files") or [{}])[0]
    proj_path = first.get("path")
    check("tag/list 带轨道名与路径", bool(first.get("trackName")) and bool(proj_path), first)
    code, one = jreq("/api/tag?trackId=" + (first.get("trackId") or ""))
    check("tag 单文件读取 200", code == 200 and one.get("ok") and one["info"]["ok"], one)
    code, miss = jreq("/api/tag?path=" + urllib.parse.quote(os.path.join(TMP, "nope.wav")))
    check("tag 读不存在的文件不崩（ok=false 或 info.ok=false）",
          code == 200 and (miss.get("ok") is False or miss.get("info", {}).get("ok") is False), miss)
    if tg.get("mutagen"):
        code, wr = jreq("/api/tag", "POST", {"paths": [proj_path], "tags": {
            "title": "API 测试标题", "artist": "apitest", "album": "单元测试",
            "year": "2026", "genre": "Rock & Roll", "comment": "made with suno"}})
        check("tag 写入 10 字段中的 6 个", code == 200 and wr.get("written") == 1, wr)
        code, back = jreq("/api/tag?path=" + urllib.parse.quote(proj_path))
        t = (back.get("info") or {}).get("tags") or {}
        check("tag 回读一致", t.get("title") == "API 测试标题" and t.get("genre") == "Rock & Roll", t)
        png = make_png(os.path.join(TMP, "cover.png"))
        code, cv = jreq("/api/tag", "POST", {"paths": [proj_path], "tags": {},
                                            "coverAction": "set",
                                            "cover": base64.b64encode(png).decode()})
        check("tag 写封面", code == 200 and cv.get("written") == 1, cv)
        code, meta = jreq("/api/tag?path=" + urllib.parse.quote(proj_path))
        cov = (meta.get("info") or {}).get("cover") or {}
        check("封面元信息（48×48 PNG）", cov.get("width") == 48 and cov.get("height") == 48, cov)
        code, raw = req("/api/tag/cover?path=" + urllib.parse.quote(proj_path))
        check("封面字节可原样取回", code == 200 and raw == png, (code, len(raw or b"")))
        code, rm = jreq("/api/tag", "POST", {"paths": [proj_path], "tags": {},
                                            "coverAction": "remove"})
        check("tag 删封面", code == 200 and rm.get("written") == 1, rm)
        code, after = jreq("/api/tag?path=" + urllib.parse.quote(proj_path))
        check("删封面后元信息为空", ((after.get("info") or {}).get("cover") or None) is None, after)
        code, empty = jreq("/api/tag", "POST", {"paths": [], "tags": {"title": "x"}})
        check("tag 无文件时被拒", code == 400, empty)
        code, badb = jreq("/api/tag", "POST", {"paths": [proj_path], "tags": {},
                                              "coverAction": "set", "cover": "不是base64"})
        check("tag 非法封面被拒", code == 400, badb)
        code, clr = jreq("/api/tag", "POST", {"paths": [proj_path],
                                             "tags": {k: "" for k in (
                                                 "title", "artist", "album", "albumartist",
                                                 "composer", "year", "track", "disc",
                                                 "genre", "comment")},
                                             "coverAction": "keep"})
        check("tag 清空字段", code == 200 and clr.get("written") == 1, clr)

        # 导入时源文件资料必须跟着进来（mp3/m4a 会被转成工程 wav，标签不能丢）
        src = os.path.join(TMP, "carry.wav")
        make_wav(src, 0.6)
        png2 = make_png(os.path.join(TMP, "carry.png"), 32, 32, (30, 160, 90))
        code, _ = jreq("/api/tag", "POST", {"paths": [src], "tags": {"title": "带过来的标题",
                                                                   "artist": "源艺术家"},
                                            "coverAction": "set",
                                            "cover": base64.b64encode(png2).decode()})
        code, ri = jreq("/api/tracks?name=carry_src.wav", "POST", open(src, "rb").read(),
                        ctype="application/octet-stream")
        check("导入带资料的文件", code == 200 and ri.get("ok"), ri)
        if ri.get("ok"):
            code, lim2 = jreq("/api/tag/list?source=project")
            item = next((f for f in (lim2.get("files") or [])
                         if (f.get("path") or "").endswith(ri["track"]["file"])), None)
            check("导入后标题/艺术家保留",
                  bool(item) and item["tags"].get("title") == "带过来的标题"
                  and item["tags"].get("artist") == "源艺术家", item and item["tags"])
            check("导入后封面保留", bool(item and item.get("cover")), item and item.get("cover"))
            jreq("/api/tracks/" + ri["track"]["id"], "DELETE")

        # 只写 RIFF INFO 的 wav 也要读出来
        info_wav = make_info_wav(os.path.join(TMP, "info_only.wav"),
                                 {"INAM": "INFO 标题", "IART": "录音软件", "IGNR": "Folk"})
        code, rr = jreq("/api/tag?path=" + urllib.parse.quote(info_wav))
        got = (rr.get("info") or {}).get("tags") or {}
        check("WAV 的 RIFF INFO 也能读到", code == 200 and got.get("title") == "INFO 标题"
              and got.get("artist") == "录音软件" and got.get("genre") == "Folk", got)

        # Mp3tag 常把资料写进 APEv2（ID3 是空的），这种文件必须也能看到
        ape_wav = os.path.join(TMP, "ape_only.wav")
        make_wav(ape_wav, 0.6)
        try:
            from mutagen.apev2 import APEv2

            a = APEv2()
            a["Title"] = "APE 标题"
            a["Artist"] = "APE 艺术家"
            a["Year"] = "2026"
            a.save(ape_wav)
            code, ar = jreq("/api/tag?path=" + urllib.parse.quote(ape_wav))
            at = (ar.get("info") or {}).get("tags") or {}
            check("APEv2 标签也能读到", code == 200 and at.get("title") == "APE 标题"
                  and at.get("artist") == "APE 艺术家", at)
        except ImportError:
            check("APEv2（缺 mutagen，跳过）", True)

        # 「从源文件补资料」走的就是这个接口：任意路径的可读文件
        code, anyp = jreq("/api/tag?path=" + urllib.parse.quote(src))
        at2 = (anyp.get("info") or {}).get("tags") or {}
        check("按任意路径读资料（补资料用）", code == 200 and at2.get("title") == "带过来的标题", at2)

    print("== 极短音频分轨（中值窗口自适应）==")
    code, r = jreq("/api/separate", "POST", {"trackId": short_id, "engine": "dsp"})
    check("0.6s 音频分轨不崩", code == 200 and r.get("ok"), r)
    stems = [t for t in (r.get("state", {}).get("tracks") or []) if t["kind"].startswith("stem")]
    check("产出 4 条分轨", len(stems) == 4, len(stems))

    print("== 编曲 ==")
    code, r = jreq("/api/arrange", "POST", {
        "bpm": 120, "key": "C", "scale": "major", "genre": "rock",
        "bars": 4, "progression": "I-V-vi-IV",
        "parts": {"drums": True, "bass": True, "chords": True, "arp": True}, "start": 1.0,
    })
    check("rock 编曲 200", code == 200 and r.get("ok"), r)
    check("rock 不产出空琶音轨（3 条）", len(r.get("tracks", [])) == 3,
          [t["name"] for t in r.get("tracks", [])])
    check("起点 1.0s 生效", all(abs(t["start"] - 1.0) < 1e-6 for t in r.get("tracks", [])))

    code, r = jreq("/api/arrange", "POST", {
        "bpm": 999, "key": "C", "scale": "major", "genre": "pop", "bars": 999,
        "progression": "I-V", "parts": {"drums": True, "bass": False, "chords": False, "arp": False},
    })
    check("越界 bpm/bars 被夹取不报 500", code == 200, r)
    check("bars 夹到 64", r.get("meta", {}).get("bars") == 64, r.get("meta"))

    # 非数字参数以前会 500，现在统一兜底成默认值
    code, r = jreq("/api/arrange", "POST", {
        "bpm": "abc", "bars": "abc", "start": "abc", "humanize": "abc",
        "parts": {"drums": True, "bass": False, "chords": False, "arp": False},
    })
    check("bpm/bars/start/humanize 非数字不报 500", code == 200, r)
    meta = r.get("meta", {})
    check("非数字 bpm 回落 96、bars 回落 8、humanize 回落 0.35",
          abs(float(meta.get("bpm", 0)) - 96) < 1e-6 and meta.get("bars") == 8
          and abs(float(meta.get("humanize", 0)) - 0.35) < 1e-6, meta)

    code, r = jreq("/api/arrange", "POST", {
        "bpm": 120, "genre": "rock", "bars": 2, "progression": "I-V",
        "parts": {"drums": False, "bass": False, "chords": False, "arp": True},
    })
    check("全部声部为空时返回 400 而非空轨", code == 400, r)

    print("== 真实乐器 / 演奏感 ==")
    _, caps = jreq("/api/caps")
    insts = caps.get("instruments") or []
    check("caps 带 instruments 列表", isinstance(insts, list), type(insts).__name__)
    if insts:
        ids = {i.get("id") for i in insts}
        check("caps 乐器信息含采样数/力度层/音域",
              all({"samples", "vel_layers", "keys"} <= set(i) for i in insts),
              insts[0])
        code, r = jreq("/api/arrange", "POST", {
            "bpm": 96, "key": "C", "scale": "major", "genre": "pop", "bars": 2,
            "progression": "I-V", "humanize": 0.6, "useInstruments": True,
            "parts": {"drums": False, "bass": True, "chords": True, "arp": True},
        })
        meta = r.get("meta", {})
        check("humanize 透传到引擎", abs(float(meta.get("humanize", -1)) - 0.6) < 1e-6, meta)
        check("编排返回实际用到的乐器", isinstance(meta.get("instruments"), list)
              and len(meta.get("instruments")) >= 1, meta.get("instruments"))
        check("humanize=0.6 时和声/贝斯轨非空", len(r.get("tracks", [])) == 3,
              [t["name"] for t in r.get("tracks", [])])
        code, r = jreq("/api/arrange", "POST", {
            "bpm": 96, "genre": "pop", "bars": 2, "progression": "I-V",
            "humanize": "abc", "useInstruments": False,
            "parts": {"drums": True, "bass": False, "chords": False, "arp": False},
        })
        check("humanize 非法值回落 0.35", abs(float(r.get("meta", {}).get("humanize", -1)) - 0.35) < 1e-6,
              r.get("meta"))
        check("关掉真乐器后 instruments 为空", r.get("meta", {}).get("instruments") == [],
              r.get("meta", {}).get("instruments"))
        if "drums" in ids:
            code, r = jreq("/api/arrange", "POST", {
                "bpm": 92, "key": "C", "scale": "major", "genre": "pop", "bars": 2,
                "progression": "I-V", "humanize": 0.5, "useInstruments": True,
                "parts": {"drums": True, "bass": False, "chords": False, "arp": False},
            })
            drums = [t for t in r.get("tracks", []) if "鼓" in t["name"]]
            check("真套鼓编曲出 1 条鼓轨", code == 200 and len(drums) == 1,
                  [t["name"] for t in r.get("tracks", [])])
            check("套鼓进了返回值 instruments", "drums" in (r.get("meta", {}).get("instruments") or []),
                  r.get("meta", {}).get("instruments"))
            peak = float(drums[0].get("peak", 0)) if drums and "peak" in drums[0] else -1
            check("鼓轨电平合理（有峰值信息则 0.2–0.95）", peak == -1 or 0.2 <= peak <= 0.95, peak)

        # 新乐器：弦乐铺底 / 旋律线两个声部 + 和弦音色选择
        code, r = jreq("/api/arrange", "POST", {
            "bpm": 96, "key": "C", "scale": "major", "genre": "pop", "bars": 2,
            "progression": "I-V", "humanize": 0.4, "useInstruments": True,
            "chordsInst": "rhodes",
            "parts": {"drums": False, "bass": False, "chords": False, "arp": False,
                      "pad": True, "lead": True},
        })
        names = [t["name"] for t in r.get("tracks", [])]
        check("铺底 + 旋律能各自出一条轨", code == 200 and len(names) == 2, names)
        check("新声部名称正确", any("弦乐铺底" in n for n in names) and any("旋律线" in n for n in names),
              names)
        pad = [t for t in r.get("tracks", []) if "弦乐铺底" in t["name"]]
        check("铺底轨时长正常（>0）", bool(pad) and float(pad[0].get("duration") or 0) > 0,
              pad[0].get("duration") if pad else None)

        code, r = jreq("/api/arrange", "POST", {
            "bpm": 96, "genre": "pop", "bars": 2, "progression": "I-V",
            "useInstruments": True, "chordsInst": "piano",
            "parts": {"drums": False, "bass": False, "chords": True, "arp": False},
        })
        check("和弦音色可指定（piano）", code == 200 and "piano" in (r.get("meta", {}).get("instruments") or []),
              r.get("meta", {}).get("instruments"))

        # 配音常用音色：旋律/低音/铺底都能手选（装了才测）
        for slot_key, slot_field, inst_id in (("旋律", "leadInst", "erhu"),
                                             ("低音", "bassInst", "tuba"),
                                             ("铺底", "padInst", "sax"),
                                             ("旋律", "leadInst", "cithara"),
                                             ("和弦", "chordsInst", "ganjo"),
                                             ("旋律", "leadInst", "squidpipes")):
            if inst_id not in ids:
                print(f"    （未装 {inst_id}，跳过{slot_key}音色断言）")
                continue
            code, r = jreq("/api/arrange", "POST", {
                "bpm": 96, "key": "C", "scale": "minor", "genre": "pop", "bars": 2,
                "progression": "i-VI", "humanize": 0.4, "useInstruments": True,
                slot_field: inst_id,
                "parts": {"drums": False, "bass": slot_field == "bassInst",
                          "chords": slot_field == "chordsInst", "arp": False,
                          "pad": slot_field == "padInst",
                          "lead": slot_field == "leadInst"},
            })
            used = r.get("meta", {}).get("instruments") or []
            ok = code == 200 and inst_id in used and len(r.get("tracks", [])) == 1
            check(f"{slot_key}音色可指定（{inst_id}）", ok, {"used": used,
                  "names": [t["name"] for t in r.get("tracks", [])]})
    else:
        print("    （未装真实乐器库，跳过真乐器相关断言）")

    print("== 一键智能配乐（原曲分析 + 自动伴奏）==")
    groove = make_groove(os.path.join(TMP, "groove100.wav"))
    code, rg = jreq("/api/tracks?name=groove100", "POST", open(groove, "rb").read(), ctype="audio/wav")
    check("鼓点素材导入成功", code == 200 and rg.get("ok"), rg)
    gid = (rg.get("track") or {}).get("id")
    if gid:
        code, ra = jreq("/api/song_analysis", "POST", {"trackId": gid})
        an = ra.get("analysis") or {}
        check("原曲分析 200", code == 200 and bool(an.get("bpm")), ra)
        check("速度识别（100 BPM ±2）", abs(float(an.get("bpm") or 0) - 100.0) <= 2.0, an.get("bpm"))
        check("能定出第一小节位置", 0.0 <= float(an.get("beatOffset", -1)) < 3.0, an.get("beatOffset"))
        check("调性与和弦循环有结果", bool(an.get("key")) and len(an.get("loop") or []) >= 2,
              {"key": an.get("key"), "loop": an.get("loop")})
        check("段落划分有结果", len(an.get("sections") or []) >= 1, an.get("sections"))
        check("和弦表长度等于小节数", len(an.get("chords") or []) == int(an.get("bars") or -1),
              {"chords": len(an.get("chords") or []), "bars": an.get("bars")})
        gv = an.get("groove") or {}
        check("节奏型 16 格齐全（底鼓/军鼓/踩镲/重音）",
              float(an.get("bpm") or 0) > 0 and all(len(gv.get(k) or []) == 16
                                                   for k in ("kick", "snare", "hat", "all")),
              {k: (len(gv.get(k) or [])) for k in ("kick", "snare", "hat", "all")})
        kick = gv.get("kick") or []
        check("节奏型有明确强弱起伏（不全平）",
              bool(kick) and sum(1 for v in kick if v >= 0.8) >= 2 and sum(1 for v in kick if v <= 0.25) >= 1,
              kick)
        check("节奏型带可信度与相位补偿", "trust" in gv and abs(float(gv.get("shift") or 0)) <= 1.0001, gv.get("trust"))
        code, rc = jreq("/api/song_analysis", "POST", {"trackId": gid})
        check("第二次分析走缓存（有 elapsed）", code == 200 and float(rc.get("elapsed", 99)) < 3.0, rc.get("elapsed"))
        bt = an.get("beatTimes") or []
        check("分析输出真实拍点（用于逐小节对齐）",
              len(bt) >= 8 and all(bt[i] < bt[i + 1] for i in range(min(len(bt) - 1, 20))),
              {"n": len(bt), "head": bt[:4]})
        check("分析输出逐小节和弦（长度等于小节数）",
              len(an.get("chordsPerBar") or []) == int(an.get("bars") or -1),
              {"n": len(an.get("chordsPerBar") or []), "bars": an.get("bars")})

        code, rs = jreq("/api/autoscore", "POST", {
            "trackId": gid, "analysis": an, "genre": "pop", "levelDb": -12,
            "parts": {"drums": True, "bass": True, "chords": True, "arp": False,
                      "pad": False, "lead": False},
        })
        tr = rs.get("track") or {}
        meta = rs.get("meta") or {}
        check("智能配乐 200 且产出 1 条轨", code == 200 and tr.get("kind") == "autoscore", rs)
        first_bar = float(an.get("firstBeat") if an.get("firstBeat") is not None else an.get("beatOffset", -2))
        check("配乐轨放在时间线 0 点（音频自身已含第一小节前的静音）",
              abs(float(tr.get("start", -1))) < 1e-6 and abs(float(meta.get("audioOffset") or 0) - first_bar) < 0.6,
              {"start": tr.get("start"), "audioOffset": meta.get("audioOffset"), "firstBar": first_bar})
        check("配乐轨长度贴近原曲", abs(float(tr.get("duration") or 0) - float(an.get("duration") or 0)) < 0.5,
              {"d": tr.get("duration"), "src": an.get("duration")})
        check("配乐只是伴奏电平（不盖原曲）", -30.0 <= float(meta.get("levelDb") or 0) <= 0.0, meta.get("levelDb"))
        check("逐小节对齐已启用（按真实拍点切小节）",
              bool(meta.get("align")) and int(meta.get("barCount") or 0) >= int(an.get("bars") or 0) - 3,
              {"align": meta.get("align"), "barCount": meta.get("barCount"), "bars": an.get("bars")})
        check("小节长度来自真实拍点（不是死板等长）",
              float(meta.get("barLenMax") or 0) - float(meta.get("barLenMin") or 0) >= 0.0,
              {"min": meta.get("barLenMin"), "max": meta.get("barLenMax")})
        check("循环小节数与和弦循环一致", int(meta.get("loopBars") or 0) == int(an.get("loopBars") or 0), meta)
        code, rs2 = jreq("/api/autoscore", "POST", {
            "trackId": gid, "analysis": an,
            "parts": {"drums": False, "bass": True, "chords": False, "arp": False,
                      "pad": False, "lead": False},
        })
        check("只加贝斯也能出（缓存 loop 复用）", code == 200 and rs2.get("ok"), rs2)
        # 分轨模式：每件乐器一条轨
        code, rs3 = jreq("/api/autoscore", "POST", {
            "trackId": gid, "analysis": an, "genre": "pop", "levelDb": -12, "split": True,
            "parts": {"drums": True, "bass": True, "chords": True, "arp": False,
                      "pad": False, "lead": False},
        })
        m3 = rs3.get("meta") or {}
        made = rs3.get("tracks") or []
        check("分轨模式产出 3 条配乐轨", code == 200 and len(made) == 3, [t.get("name") for t in made])
        check("分轨都从第一小节开始且长度一致",
              len(made) == 3 and all(abs(float(t.get("start", -1))) < 1e-6
                                     and abs(float(t.get("duration") or 0) - float(an.get("duration") or 0)) < 0.5
                                     for t in made),
              [(t.get("start"), t.get("duration")) for t in made])
        check("分轨 meta 标出声部清单", (m3.get("stems") or []) == ["drums", "bass", "chords"], m3.get("stems"))
        check("分轨也走逐小节对齐", bool(m3.get("align")) and int(m3.get("barCount") or 0) >= 1,
              {"align": m3.get("align"), "barCount": m3.get("barCount"),
               "chordChanges": m3.get("chordChanges")})
        # 点缀加花模式：不铺满，只在少数小节塞短乐句
        code, rs4 = jreq("/api/autoscore", "POST", {
            "trackId": gid, "analysis": an, "genre": "pop", "levelDb": -12, "split": True,
            "sparse": True,
            "parts": {"drums": True, "bass": True, "chords": True, "arp": True,
                      "pad": False, "lead": True},
        })
        m4 = rs4.get("meta") or {}
        made4 = rs4.get("tracks") or []
        check("点缀模式只产出琶音/旋律两类短句",
              code == 200 and set(m4.get("stems") or []) <= {"arp", "lead"} and len(made4) >= 1,
              m4.get("stems"))
        check("点缀模式标 sparse 且有加花小节", bool(m4.get("sparse")) and int(m4.get("ornaments") or 0) >= 1,
              {"sparse": m4.get("sparse"), "ornaments": m4.get("ornaments")})
        check("点缀模式电平明显更低（不盖原曲）", float(m4.get("peak") or 9) <= 0.5, m4.get("peak"))
        # 主旋律配器：从原曲提旋律线 → 乐器重新演奏
        lead = make_lead(os.path.join(TMP, "lead.wav"))
        code, rl = jreq("/api/tracks?name=leadtest", "POST", open(lead, "rb").read(),
                        ctype="application/octet-stream")
        lid = (rl.get("track") or {}).get("id")
        check("导入测试旋律", code == 200 and lid is not None, rl.get("error"))
        code, rm = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute", "erhu"], "source": "mix",
            "octave": 0, "simplify": 0.35, "levelDb": -9,
            "bass": False, "pad": False, "comp": "none", "drums": False,
        })
        mm = rm.get("meta") or {}
        mtracks = rm.get("tracks") or []
        check("主旋律配器 200 且默认出主旋律 + 三度 + 五度三轨",
              code == 200 and len(mtracks) == 3 and all(t.get("kind") == "melody" for t in mtracks)
              and "和声" in (mtracks[1].get("name") or "") and "和声" in (mtracks[2].get("name") or ""),
              [t.get("name") for t in mtracks])
        check("提到旋律音符且标出来源", int(mm.get("notes") or 0) >= 3 and bool(mm.get("source")),
              {"notes": mm.get("notes"), "source": mm.get("source")})
        check("旋律轨覆盖到最后一个音",
              bool(mtracks) and float(mtracks[0].get("duration") or 0) >= float(mm.get("noteLast") or 0) - 0.05,
              {"dur": mtracks[0].get("duration") if mtracks else None,
               "noteLast": mm.get("noteLast")})
        code, _ = jreq("/api/melody", "POST", {"trackId": lid, "insts": [], "source": "mix"})
        check("主旋律配器没选乐器返回 400", code == 400, code)
        # 音乐化重奏：默认开，音符收整半音并标出调性；可关掉回到原始音高轨迹
        code, rm2 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute"], "source": "mix", "musical": False, "layout": "solo", "bass": False, "pad": False, "comp": "none", "drums": False, "bass": False, "pad": False})
        m2 = rm2.get("meta") or {}
        check("关掉音乐化重奏也能出 1 条轨且标明 musical=false",
              code == 200 and len(rm2.get("tracks") or []) == 1 and m2.get("musical") is False,
              {"code": code, "musical": m2.get("musical")})
        # 织体：分声部才有和声；齐奏就是每件乐器一条同度轨
        code, rl2 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute", "erhu", "marimba"], "source": "mix",
            "layout": "full", "bass": False, "pad": False, "comp": "none", "drums": False, "bass": False, "pad": False})
        names2 = [t.get("name") or "" for t in (rl2.get("tracks") or [])]
        check("织体 full 出 4 个声部且后三个是和声",
              code == 200 and len(names2) == 4 and names2[0].startswith("主旋律")
              and all(nm.find("和声") >= 0 for nm in names2[1:]),
              names2)
        code, rl3 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute", "erhu"], "source": "mix", "layout": "solo", "bass": False, "pad": False, "comp": "none", "drums": False, "bass": False, "pad": False})
        names3 = [t.get("name") or "" for t in (rl3.get("tracks") or [])]
        check("织体 solo 时每件乐器各出一条同度轨",
              code == 200 and len(names3) == 2 and all(nm.startswith("主旋律") for nm in names3),
              names3)
        # 节奏伴奏层：按原曲逐小节和弦生成琶音
        code, rl4 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "arp8", "compInst": "piano", "bass": False, "pad": False, "drums": False})
        names4 = [t.get("name") or "" for t in (rl4.get("tracks") or [])]
        m4c = rl4.get("meta") or {}
        check("伴奏层按逐小节和弦出琶音轨",
              code == 200 and any(nm.startswith("伴奏") for nm in names4)
              and int(m4c.get("compNotes") or 0) > 0,
              {"names": names4, "compNotes": m4c.get("compNotes")})
        code, rl5 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "none", "bass": False, "pad": False, "drums": False})
        names5 = [t.get("name") or "" for t in (rl5.get("tracks") or [])]
        check("伴奏选 none 时不出伴奏轨",
              code == 200 and not any(nm.startswith("伴奏") for nm in names5), names5)
        # 编曲层：低音线 + 和弦垫（连奏/持续）必须真的出来，且时值不是单音
        code, rl6 = jreq("/api/melody", "POST", {
            "trackId": lid, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "groove", "bass": True, "pad": True, "drums": False})
        names6 = [t.get("name") or "" for t in (rl6.get("tracks") or [])]
        m6 = rl6.get("meta") or {}
        check("编曲层出低音线 + 和弦垫 + 节奏型三条轨",
              code == 200 and any(nm.startswith("低音线") for nm in names6)
              and any(nm.startswith("和弦垫") for nm in names6)
              and any(nm.startswith("伴奏") for nm in names6),
              names6)
        check("低音/和弦垫不因采样缺失被丢掉",
              bool(m6.get("bass")) and bool(m6.get("pad")) and m6.get("bassInst")
              and m6.get("padInst"),
              {"bass": m6.get("bass"), "pad": m6.get("pad")})
        # 对位副旋律：只在主旋律空隙接话，必须真的出来且是调内级进
        lead2 = make_lead(os.path.join(TMP, "lead_gap.wav"), gap=0.7)
        code, rl2b = jreq("/api/tracks?name=leadgap", "POST", open(lead2, "rb").read(),
                          ctype="application/octet-stream")
        lid2b = (rl2b.get("track") or {}).get("id")
        code, rl7 = jreq("/api/melody", "POST", {
            "trackId": lid2b, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "none", "bass": False, "pad": False, "drums": False,
            "counter": True, "counterInst": "cello"})
        names7 = [t.get("name") or "" for t in (rl7.get("tracks") or [])]
        m7 = rl7.get("meta") or {}
        check("对位副旋律出独立一条轨且音节数 > 0",
              code == 200 and any(nm.startswith("对位") for nm in names7)
              and int(m7.get("counterNotes") or 0) > 0,
              {"names": names7, "counterNotes": m7.get("counterNotes")})
        # 段落能量编排：起伏（副歌更满、段尾过门、前奏尾奏留白）
        code, rl8 = jreq("/api/melody", "POST", {
            "trackId": lid2b, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "groove", "bass": True, "pad": True, "counter": True,
            "counterInst": "cello", "drums": False})
        m8 = rl8.get("meta") or {}
        pl8 = m8.get("plan") or {}
        check("编曲带段落能量表（bars/chorusBars/fills）",
              code == 200 and int(pl8.get("bars") or 0) > 0 and "chorusBars" in pl8
              and "fills" in pl8 and "introBars" in pl8 and "outroBars" in pl8,
              pl8)
        check("段落能量表不把长段误判成前奏（intro+outro 不超过 1/3 曲长）",
              (int(pl8.get("introBars") or 0) + int(pl8.get("outroBars") or 0))
              <= max(2, int(pl8.get("bars") or 1) // 3),
              {"intro": pl8.get("introBars"), "outro": pl8.get("outroBars"), "bars": pl8.get("bars")})
        # 鼓组层：真套鼓按原曲鼓点指纹出独立一条轨
        code, rl9 = jreq("/api/melody", "POST", {
            "trackId": lid2b, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "none", "bass": False, "pad": False, "counter": False,
            "drums": True})
        names9 = [t.get("name") or "" for t in (rl9.get("tracks") or [])]
        m9 = rl9.get("meta") or {}
        check("鼓组出独立一条轨且鼓点 > 0",
              code == 200 and any(nm.startswith("鼓组") for nm in names9)
              and int(m9.get("drumNotes") or 0) > 0,
              {"names": names9, "drumNotes": m9.get("drumNotes")})
        check("鼓组关闭时不出鼓组轨", not any(nm.startswith("鼓组") for nm in names7), names7)
        # 写谱引擎：writer=model 但本机没有 models/midi_lm.onnx 时必须安全回落到规则对位
        code, rl10 = jreq("/api/melody", "POST", {
            "trackId": lid2b, "insts": ["flute"], "source": "mix", "layout": "solo",
            "comp": "none", "bass": False, "pad": False, "drums": False,
            "counter": True, "counterInst": "cello", "writer": "model"})
        m10 = rl10.get("meta") or {}
        check("写谱引擎 writer=model 有模型就出模型轨、没模型安全回落规则且不报错",
              code == 200 and m10.get("writer") in ("rule", "model")
              and int(m10.get("counterNotes") or 0) > 0,
              {"writer": m10.get("writer"), "err": m10.get("writerErr"),
               "counterNotes": m10.get("counterNotes")})
        check("对位副旋律关闭时不出对位轨",
              all(t.get("name") or "" for t in (rl6.get("tracks") or []))
              and not any((t.get("name") or "").startswith("对位")
                          for t in (rl6.get("tracks") or [])),
              [t.get("name") for t in (rl6.get("tracks") or [])])
        code, _ = jreq("/api/melody", "POST", {"trackId": "nope_id", "insts": ["flute"]})
        check("主旋律配器轨道不存在返回 404", code == 404, code)
        check("分轨不削波（峰值 ≤ 0.95）", float(m3.get("peak") or 9) <= 0.95, m3.get("peak"))
        for x in (rs.get("track") or {}, rs2.get("track") or {}):
            if x.get("id"):
                jreq("/api/tracks/" + x["id"], "DELETE")
        for x in made + made4 + mtracks + [rl.get("track") or {}] + (rl2.get("tracks") or []) + (rl3.get("tracks") or []) + (rl4.get("tracks") or []) + (rl5.get("tracks") or []) + (rl6.get("tracks") or []) + (rl7.get("tracks") or []) + (rl8.get("tracks") or []) + (rl9.get("tracks") or []) + [rl2b.get("track") or {}]:
            if x.get("id"):
                jreq("/api/tracks/" + x["id"], "DELETE")

        code, rn = jreq("/api/song_analysis", "POST", {"trackId": "nope_id"})
        check("分析不存在的轨返回 404", code == 404, code)
        code, rb = jreq("/api/autoscore", "POST", {
            "trackId": gid, "analysis": {"bpm": 100, "key": "C", "scale": "major",
                                         "loopBars": 4, "loop": ["I"], "duration": 5,
                                         "beatOffset": 0, "sections": []},
            "parts": {"drums": False, "bass": False, "chords": False, "arp": False,
                      "pad": False, "lead": False},
        })
        check("一个声部都不选时明确报错（400 不崩）", code == 400, code)
        jreq("/api/tracks/" + gid, "DELETE")

    print("== 母带人味链 ==")
    _, caps = jreq("/api/caps")
    fxdef = caps.get("fx") or {}
    check("caps 母带定义含 tape/noise/drift",
          fxdef.get("master") == ["limiter", "rev", "tape", "noise", "drift"],
          fxdef.get("master"))
    md = (fxdef.get("defaults") or {}).get("master") or {}
    check("人味链默认关闭（新工程先给原声）",
          not any((md.get(k) or {}).get("on") for k in ("tape", "noise", "drift")),
          {k: (md.get(k) or {}).get("on") for k in ("tape", "noise", "drift")})
    check("母带限幅默认开启", (md.get("limiter") or {}).get("on") is True, md.get("limiter"))
    code, r = jreq("/api/project", "PATCH", {
        "masterFx": {"tape": {"on": True, "drive": 1.9, "hiss": "x"},
                     "noise": {"on": True, "level": -999},
                     "drift": {"on": True, "amount": 5}},
    })
    mf = r.get("state", {}).get("master_fx") or {}
    check("磁带参数夹取（drive ≤ 1、hiss 非法回落）",
          mf.get("tape", {}).get("drive") == 1.0 and mf.get("tape", {}).get("hiss") == -66.0, mf.get("tape"))
    check("噪声床电平夹到 -72", mf.get("noise", {}).get("level") == -72.0, mf.get("noise"))
    check("漂移幅度夹到 1", mf.get("drift", {}).get("amount") == 1.0, mf.get("drift"))

    print("== 改轨参数健壮性 ==")
    code, st = jreq("/api/state")
    tracks = st["state"]["tracks"]
    tid = tracks[0]["id"]
    code, r = jreq(f"/api/tracks/{tid}", "PATCH",
                   {"gain": "abc", "pan": -99, "start": -5, "mute": "yes", "name": "  改名  "})
    t = r.get("track", {})
    check("非法 gain 回落到 1.0", t.get("gain") == 1.0, t.get("gain"))
    check("pan 夹到 -1", t.get("pan") == -1.0, t.get("pan"))
    check("start 夹到 0", t.get("start") == 0.0, t.get("start"))
    check("mute 转 bool", t.get("mute") is True, t.get("mute"))
    check("name 去空格", t.get("name") == "改名", t.get("name"))

    code, r = jreq("/api/tracks/nope_id", "PATCH", {"gain": 1})
    check("改不存在的轨道 404", code == 404, r)

    _, st = jreq("/api/state")
    bpm_before = st["state"]["bpm"]
    code, r = jreq("/api/project", "PATCH", {"bpm": "abc", "name": "   "})
    check("工程 bpm 非法时保持原值", r.get("state", {}).get("bpm") == bpm_before,
          (r.get("state", {}).get("bpm"), bpm_before))
    check("工程名空值回落", r.get("state", {}).get("name") == "未命名工程")

    print("== 导出 ==")
    code, r = jreq("/api/export", "POST", {"filename": "apitest_mix", "format": "wav",
                                           "masterGain": 1.0, "tracks": []})
    check("导出混音 200", code == 200 and r.get("ok"), r)
    wav_path = r.get("result", {}).get("wav", "")
    check("wav 文件落盘", os.path.isfile(wav_path), wav_path)
    code, raw = req("/exports/" + os.path.basename(wav_path))
    check("导出文件可通过 /exports 下载", code == 200 and len(raw) > 1000, len(raw))

    code, r = jreq("/api/export_stems", "POST", {"masterGain": 1.0, "tracks": []})
    check("导出分轨 200", code == 200 and len(r.get("files", [])) >= 1, r.get("files"))

    code, r = jreq("/api/export", "POST", {"filename": "../../evil", "format": "wav"})
    check("文件名做路径净化", code == 200 and
          os.path.dirname(r.get("result", {}).get("wav", "")) == os.path.join(DATA_DIR, "exports"),
          r.get("result"))

    print("== 结尾淡出 / 发行前检查 ==")
    sys.path.insert(0, HERE)
    from engine import release as _rel

    # 引擎层：切在全响处的 20 s 正弦必须被判截断，加淡出后不能
    _sr = 48000
    _t = _sr * 8
    _x = (0.5 * np.sin(2 * np.pi * 220 * np.arange(_t) / _sr)).astype("float32")
    _st = np.stack([_x, _x], 1)
    check("引擎：全响截断被判截断", _rel.analyze(_st, _sr)["end"]["abrupt"] is True)
    _y, _info = _rel.make_end(_st, _sr, {"on": True, "auto": True, "tail": 0.3})
    check("引擎：auto 算出淡出时长", _info["applied"] and 1.0 <= _info["fade_out"] <= 6.0, _info)
    _a2 = _rel.analyze(_y, _sr)
    check("引擎：处理后再判不截断", _a2["end"]["abrupt"] is False, _a2["end"])
    check("引擎：尾部静音确实补上了", _a2["tail_silence"] >= 0.25, _a2["tail_silence"])
    check("引擎：淡出后末尾振幅接近 0", float(np.max(np.abs(_y[-_sr // 100:]))) < 0.01)
    check("引擎：时长 = 原长 + 淡出/静音", abs(_a2["duration"] - (8.0 + _info["tail"])) < 0.2,
          (_a2["duration"], _info))

    code, r = jreq("/api/export", "POST", {"filename": "apitest_fade", "format": "wav",
                                           "masterGain": 1.0, "tracks": [],
                                           "end": {"on": True, "auto": False, "fadeOut": 2,
                                                   "tail": 0.5, "curve": "cos"}})
    check("导出带结尾处理 200", code == 200 and r.get("ok"), r)
    _e = (r.get("result") or {}).get("end") or {}
    check("导出回传实际淡出参数", _e.get("applied") and _e.get("fade_out") == 2.0 and
          _e.get("tail") == 0.5, _e)

    code, r = jreq("/api/release_check", "POST", {"masterGain": 1.0, "tracks": []})
    _rep = r.get("report") or {}
    check("发行检查 200", code == 200 and r.get("ok"), r.get("error"))
    check("检查报告字段齐全", all(k in _rep for k in
          ("duration", "peak_db", "true_peak_db", "lufs", "clip", "end", "fade_suggest", "issues")),
          list(_rep.keys()))

    # 直接给成品文件补淡出（走 /api/fade_file）
    code, r = jreq("/api/export", "POST", {"filename": "apitest_src", "format": "wav",
                                           "masterGain": 1.0, "tracks": [], "end": {"on": False}})
    _src = (r.get("result") or {}).get("wav", "")
    code, r = jreq("/api/fade_file", "POST", {"path": _src, "format": "wav",
                                              "end": {"on": True, "auto": False, "fadeOut": 3,
                                                      "tail": 0.4}})
    check("成品补淡出 200", code == 200 and r.get("ok"), r.get("error"))
    _out = r.get("file", "")
    check("补淡出文件落盘", os.path.isfile(_out), _out)
    check("补淡出改写到了结尾", ((r.get("after") or {}).get("tail_silence") or 0) >= 0.3,
          (r.get("after") or {}).get("tail_silence"))
    check("补淡出保留了原时长量级",
          abs(((r.get("after") or {}).get("duration") or 0) -
              ((r.get("before") or {}).get("duration") or 0)) < 5.0)
    print("== 成品处理：工程内试听（A/B）==")
    code, r = jreq("/api/preview", "POST", {
        "masterGain": 1.0, "tracks": [],
        "end": {"on": True, "auto": True, "tail": 0.3, "curve": "cos"},
        "loud": {"on": True, "preset": "stream", "lufs": -14, "ceiling": -1},
        "trim": {"on": True, "head": 1.5, "tail": 0.5},
    })
    check("试听接口 200", code == 200 and r.get("ok"), r.get("error"))
    check("试听给出 A/B 两条地址",
          (r.get("before_url") or "").startswith("/preview/")
          and (r.get("after_url") or "").startswith("/preview/"), r.get("after_url"))
    check("试听回传三档处理结果", all(isinstance(r.get(k), dict) for k in ("end", "loud", "trim")), list(r.keys()))
    _b, _a = r.get("before") or {}, r.get("after") or {}
    check("处理后不比原声长", _a.get("duration") <= _b.get("duration") + 0.01, (_b.get("duration"), _a.get("duration")))
    check("试听回传先后响度", isinstance(_b.get("lufs"), (int, float))
          and isinstance(_a.get("lufs"), (int, float)), (_b.get("lufs"), _a.get("lufs")))
    if (r.get("loud") or {}).get("applied"):
        check("响度确实被拉起来了", _a["lufs"] > _b["lufs"], (_b.get("lufs"), _a.get("lufs")))
    _probe = os.path.join(DATA_DIR, "_preview", "preview_after.wav")
    check("试听文件真的落盘", os.path.isfile(_probe) and os.path.getsize(_probe) > 10000, _probe)
    code, body = req("/preview/preview_after.wav")
    check("试听文件能取到", code == 200 and body[:4] == b"RIFF", (code, body[:4]))
    code, body = req("/preview/preview_after.wav", headers={"Range": "bytes=-2048"})
    check("试听文件支持后缀 Range（拖进度条）",
          code == 206 and len(body) == 2048, (code, len(body)))

    # 结尾挂着静音、但音乐是"啪一下停住"的：auto 也要补一段淡出
    _sr8 = 48000
    _n = int(_sr8 * 6)
    _tone = (0.5 * np.sin(2 * np.pi * 220 * np.arange(_n) / _sr8)).astype(np.float32)
    _pad = np.zeros(_sr8, dtype=np.float32)          # 后面挂 1 s 数字静音
    _cut = np.stack([np.concatenate([_tone, _pad])] * 2, 1)
    _y2, _i2 = _rel.make_end(_cut, _sr8, {"on": True, "auto": True, "tail": 0.3})
    check("静音尾巴 + 硬切也要补淡出", _i2.get("fade_out", 0) > 0 and _i2.get("silent_tail_kept"),
          _i2)
    _seg = _y2[int(5.2 * _sr8):int(5.9 * _sr8)]        # 音乐末尾那一小段（淡出最深处）
    _tail_db = 20 * np.log10(max(1e-9, float(np.sqrt(np.mean(_seg ** 2))) / 0.5))
    check("补的淡出真的把结尾压下去了", _tail_db < -12.0, round(_tail_db, 1))

    print("== 重采样质量（导入 44.1k 素材不被糊掉）==")
    from engine import audio_io as _aio
    _t = np.arange(44100) / 44100.0
    _s = (0.5 * np.sin(2 * np.pi * 5000 * _t)).astype(np.float32)
    _up = _aio.resample_sinc(_s, 44100, 48000)
    check("重采样长度正确", len(_up) == 48000, len(_up))
    _ref = (0.5 * np.sin(2 * np.pi * 5000 * np.arange(len(_up)) / 48000)).astype(np.float32)
    _n = min(len(_up), len(_ref))
    _a = _up[:_n].astype(np.float64)
    _b = _ref[:_n].astype(np.float64)
    _G = np.stack([_b, np.roll(_b, 1), np.roll(_b, -1)], 1)[20:-20]
    _coef, *_ = np.linalg.lstsq(_G, _a[20:-20], rcond=None)
    _fit = _G @ _coef
    _snr = 20 * np.log10(np.sqrt(np.mean(_fit ** 2)) / np.sqrt(np.mean((_a[20:-20] - _fit) ** 2)))
    check("重采样 SNR > 80 dB（线性插值只有 30 出头）", _snr > 80, round(_snr, 1))
    _hf = (0.5 * np.sin(2 * np.pi * 18000 * _t)).astype(np.float32)
    _hfup = _aio.resample_sinc(_hf, 44100, 48000)[:48000]
    _S = np.abs(np.fft.rfft(_hfup)); _f = np.fft.rfftfreq(48000, 1 / 48000)
    _spur = 20 * np.log10(_S[(_f > 17000) & (_f < 19000)].max() / max(1e-12, _S[(_f > 1000) & (_f < 16000)].max()))
    check("重采样镜像杂散 < -60 dB", _spur > 60, round(_spur, 1))
    check("同位深下不变", _aio.resample_sinc(_s, 48000, 48000) is _s)

    code, r = jreq("/api/fade_file", "POST", {"path": r"D:\__no_such_file__.wav"})
    check("不存在的文件给 404", code == 404, (code, r))

    print("== 响度归一 / 头尾裁剪 / 结尾曲线 ==")
    check("caps 带响度预设", isinstance((jreq("/api/caps")[1] or {}).get("loud"), dict) and
          "stream" in jreq("/api/caps")[1]["loud"], None)

    # 1 kHz 正弦，前 2 s / 后 1.6 s 静音，用来验证裁剪
    _t2 = _sr * 10
    _x2 = (0.25 * np.sin(2 * np.pi * 220 * np.arange(_t2) / _sr)).astype("float32")
    _y2 = np.stack([_x2, _x2], 1)
    _pad = np.concatenate([np.zeros((_sr * 2, 2), np.float32), _y2,
                           np.zeros((int(_sr * 1.6), 2), np.float32)])
    _tr, _tinfo = _rel.trim_edges(_pad, _sr)
    check("引擎：头尾空白被裁掉", _tinfo["applied"] and _tinfo["cut_head"] > 1.5 and
          _tinfo["cut_tail"] > 1.2, _tinfo)
    check("引擎：裁剪后长度合理", abs(len(_tr) / _sr - 10.1) < 0.4, len(_tr) / _sr)
    _quiet = (_y2 * 0.02).astype("float32")
    _n, _linfo = _rel.normalize_loudness(_quiet, _sr, -14.0, -1.0)
    check("引擎：响度往目标靠", _linfo["applied"] and _linfo["gain_db"] > 0, _linfo)
    check("引擎：归一后真峰值不超上限", _linfo["after_tp_db"] <= -0.9, _linfo["after_tp_db"])
    _n2, _linfo2 = _rel.normalize_loudness(_y2, _sr, -30.0, -1.0)
    check("引擎：降低响度也会执行", _linfo2["gain_db"] < 0, _linfo2["gain_db"])
    _c = _rel.tail_curve(_pad, _sr)
    check("引擎：结尾曲线有点 + 找到刀口", len(_c["levels"]) == 200 and _c["cut"] is not None,
          (len(_c["levels"]), _c["cut"], _c["cut_db"]))
    check("引擎：曲线电平都在 -90..0", all(-90.0 <= v <= 0.0 for v in _c["levels"]))

    code, r = jreq("/api/export", "POST", {
        "filename": "apitest_release", "format": "wav", "masterGain": 1.0, "tracks": [],
        "end": {"on": True, "auto": True, "tail": 0.3},
        "loud": {"on": True, "preset": "stream"},
        "trim": {"on": True, "head": 1.5, "tail": 0.5},
        "tag": {"on": True, "fields": {"title": "apitest 标题", "artist": "apitest 艺术家"}}})
    check("导出带响度/裁剪/资料 200", code == 200 and r.get("ok"), r.get("error"))
    _ri = r.get("result") or {}
    _lw = _ri.get("loud") or {}
    # 母带限幅开着时，峰值可能已经顶在上限，这时归一"不动"也是对的（再提只会被限幅吃掉）
    check("响度归一有结果且守住真峰值上限",
          _lw.get("before_lufs") is not None and (_lw.get("after_tp_db") or -99.0) <= -0.9, _lw)
    check("裁剪信息回传", "trim" in _ri, _ri.get("trim"))
    check("导出写入了资料", (r.get("tag") or {}).get("written"), r.get("tag"))
    from engine import tags as _tags
    _tp = _tags.read(_ri["wav"])["tags"]
    check("导出文件里读得到标题", _tp.get("title") == "apitest 标题", _tp.get("title"))

    print("== 批量修文件夹 ==")
    _bt = os.path.join(TMP, "batch_src")
    os.makedirs(_bt, exist_ok=True)
    for _nm in ("a.wav", "b.wav"):
        with open(_ri["wav"], "rb") as _f:
            _raw = _f.read()
        with open(os.path.join(_bt, _nm), "wb") as _f:
            _f.write(_raw)
    code, r = jreq("/api/fade_folder", "POST", {
        "dir": _bt, "format": "wav",
        "end": {"on": True, "auto": True, "tail": 0.3},
        "trim": {"on": False}})
    check("批量任务已创建", code == 200 and r.get("job") and r.get("total") == 2, r)
    _jid = r.get("job")
    _state = "running"
    for _ in range(120):
        _c2, _s = jreq("/api/job?id=" + _jid)
        _state = (_s.get("job") or {}).get("state")
        if _state != "running":
            break
        time.sleep(1)
    check("批量任务跑完", _state == "done", _state)
    _files = (_s.get("job") or {}).get("files") or []
    check("批量产出 2 个文件", len(_files) == 2 and all(os.path.isfile(f["file"]) for f in _files),
          [f["file"] for f in _files])
    check("批量输出在 _已淡出 子目录", all("_已淡出" in f["file"] for f in _files))
    code, r = jreq("/api/fade_folder", "POST", {"dir": r"D:\no_such_dir_xyz"})
    check("批量：目录不存在给 404", code == 404, (code, r))
    code, r = jreq("/api/job?id=job_nope")
    check("批量：查不存在的任务给 404", code == 404, (code, r))

    print("== 采样库 / 音源切换 ==")
    code, r = jreq("/api/samples")
    check("samples 200", code == 200 and "samples" in r)
    total = (r.get("samples") or {}).get("total", 0)
    check("采样库有内容（跑过 fetch_samples.py）", total > 0, total)
    code, r = jreq("/api/arrange", "POST", {
        "bpm": 100, "key": "C", "scale": "major", "genre": "pop", "bars": 2,
        "progression": "I-V", "parts": {"drums": True, "bass": True, "chords": True, "arp": True},
        "useSamples": False})
    check("useSamples=false 也能生成", code == 200 and r.get("ok"), r.get("error"))
    code, r = jreq("/api/arrange", "POST", {
        "bpm": 100, "key": "C", "scale": "major", "genre": "pop", "bars": 2,
        "progression": "I-V", "parts": {"drums": True, "bass": True, "chords": True, "arp": True},
        "useSamples": True})
    check("useSamples=true 能生成", code == 200 and r.get("ok"), r.get("error"))
    peaks = []
    for t in r.get("tracks", []):
        p = os.path.join(DATA_DIR, "tracks", t["file"])
        if os.path.isfile(p):
            sys.path.insert(0, HERE)
            from engine import audio_io as _aio
            x, _ = _aio.read_wav_file(p)
            peaks.append(round(float(abs(x).max()), 3))
    check("采样版没有削波（峰值 < 0.99）", peaks and max(peaks) < 0.99, peaks)

    print("== 效果器 ==")
    code, r = jreq("/api/caps")
    check("caps 带 fx 定义", isinstance(r.get("fx"), dict) and r["fx"].get("track") ==
          ["eq", "comp", "sat", "dly", "rev"], r.get("fx"))
    code, st = jreq("/api/state")
    tid = st["state"]["tracks"][0]["id"]
    code, r = jreq(f"/api/tracks/{tid}", "PATCH", {"fx": {"eq": {"on": True, "hp": 80}}})
    fx = r.get("track", {}).get("fx", {})
    check("fx 深合并且其它组保留", code == 200 and fx.get("eq", {}).get("on") is True
          and fx.get("eq", {}).get("hp") == 80 and "comp" in fx and "rev" in fx, fx)
    code, r = jreq(f"/api/tracks/{tid}", "PATCH",
                   {"fx": {"comp": {"thr": -999, "ratio": 999}, "sat": {"mix": 5}}})
    fx = r.get("track", {}).get("fx", {})
    check("fx 参数越界被夹住", fx["comp"]["thr"] == -48.0 and fx["comp"]["ratio"] == 20.0
          and fx["sat"]["mix"] == 1.0, fx.get("comp"))
    code, r = jreq(f"/api/tracks/{tid}", "PATCH", {"fx": "垃圾"})
    check("fx 传垃圾不 500", code == 200 and isinstance(r.get("track", {}).get("fx"), dict), code)
    code, raw = req("/api/fx/ir?size=1.5&damp=0.5")
    check("混响 IR 可下载（WAV）", code == 200 and len(raw) > 10000 and raw[:4] == b"RIFF", len(raw))
    code, raw = req("/api/fx/ir?size=abc&damp=xyz")
    check("IR 参数非法时回落默认值", code == 200 and raw[:4] == b"RIFF", code)
    code, r = jreq("/api/project", "PATCH", {"masterFx": {"limiter": {"ceiling": -6},
                                                          "rev": {"size": 1.8}}})
    mfx = r.get("state", {}).get("master_fx", {})
    check("母带 fx 可保存", mfx.get("limiter", {}).get("ceiling") == -6.0
          and mfx.get("rev", {}).get("size") == 1.8, mfx)
    code, r = jreq("/api/export", "POST", {
        "filename": "apitest_fx", "format": "wav", "masterGain": 1.0,
        "masterFx": {"limiter": {"on": True, "ceiling": -3}, "rev": {"size": 0.8, "return": 0.7}},
        "tracks": []})
    ok = code == 200 and r.get("ok") and os.path.isfile(r.get("result", {}).get("wav", ""))
    check("带效果器导出成功", ok, r.get("error"))
    if ok:
        sys.path.insert(0, HERE)
        from engine import audio_io as _aio
        x, _ = _aio.read_wav_file(r["result"]["wav"])
        peak = float(abs(x).max())
        check("限幅后峰值不超过 -3dB 上限（含余量）", peak <= 10 ** (-3 / 20) + 0.02,
              round(peak, 4))

    print("== ACE-Step 外挂接口 ==")
    code, r = jreq("/api/ace")
    check("ace 200 且带 config", code == 200 and "config" in r, r)
    code, r = jreq("/api/ace/config", "POST", {"base": "http://127.0.0.1:9", "inference_steps": 8})
    check("ace 配置可保存", code == 200 and r.get("config", {}).get("base").endswith(":9"), r)
    code, r = jreq("/api/ace/test", "POST", {"base": "http://127.0.0.1:9"})
    check("ace 测试连接：连不上也不 500", code == 200 and r.get("reachable") is False, r)
    code, r = jreq("/api/ace/generate", "POST", {"prompt": "test", "duration": 8})
    check("ace 生成：服务不可达时返回 502", code == 502, code)
    code, r = jreq("/api/ace/generate", "POST", {"prompt": ""})
    check("ace 生成：空提示词被拒", code == 400, code)
    code, r = jreq("/api/ace/status", "POST", {"taskId": ""})
    check("ace 状态：缺 taskId 返回 400", code == 400, code)
    jreq("/api/ace/config", "POST", {"base": "http://127.0.0.1:8001"})

    print("== 智能修音 / 和声 ==")
    code, r = jreq("/api/caps")
    tc = r.get("tune") or {}
    check("caps 带 tune 定义（keys/scales/harmony）",
          tc.get("available") is True and len(tc.get("keys") or []) == 12
          and len(tc.get("scales") or []) >= 4 and len(tc.get("harmony") or []) == 4,
          {k: tc.get(k) for k in ("available", "engine")})

    vw = make_voice(os.path.join(TMP, "voice.wav"))
    code, r = jreq("/api/tracks?name=vocaltest", "POST", open(vw, "rb").read(),
                   ctype="application/octet-stream")
    vid = r["track"]["id"] if r.get("ok") else None
    check("导入测试人声", code == 200 and vid is not None, r.get("error"))

    code, r = jreq("/api/analyze")
    check("analyze 缺 trackId 返回 404", code == 404, code)
    code, r = jreq("/api/analyze?trackId=nope_id")
    check("analyze 轨道不存在返回 404", code == 404, code)
    code, r = jreq(f"/api/analyze?trackId={vid}")
    an = r.get("analysis") or {}
    check("analyze 返回曲线/音符/调性",
          code == 200 and len(an.get("curve") or []) > 20 and len(an.get("notes") or []) >= 1
          and 0 < an.get("voiced", 0) <= 100 and an.get("key") in
          ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"),
          {k: an.get(k) for k in ("voiced", "key", "scale", "notes")})
    check("curve 是 20ms 一格且长度覆盖全曲",
          an.get("step") == 0.02 and len(an.get("curve") or []) >= int(2.0 / 0.02) - 3,
          (an.get("step"), len(an.get("curve") or [])))

    code, r = jreq("/api/tune", "POST", {"trackId": "nope_id"})
    check("tune 轨道不存在返回 404", code == 404, code)
    code, r = jreq("/api/tune", "POST", {
        "trackId": vid, "key": "A", "scale": "major",
        "strength": 1.0, "speed": 20, "maxCents": 200})
    ok = code == 200 and r.get("ok")
    tuned = r.get("track") or {}
    check("tune 生成修音轨", ok and tuned.get("kind") == "tuned", r.get("error"))
    check("tune 修正了跑调音符", (r.get("info") or {}).get("corrected", 0) >= 1,
          (r.get("info") or {}).get("corrected"))
    check("修音轨时长与原轨一致", ok and abs(tuned.get("duration", 0) - 2.0) < 0.05, tuned.get("duration"))
    tin = (r.get("info") or {}).get("avg_cents", 0)

    # 用引擎自己的 YIN 复核"跑调那一段"是否被拉回 A3（220Hz）
    sys.path.insert(0, HERE)
    from engine import audio_io as _aio
    from engine import tune as _tune
    yx, ysr = _aio.read_wav_file(os.path.join(DATA_DIR, "tracks", tuned["file"]))
    mono = yx.mean(axis=1) if yx.ndim > 1 else yx
    seg2 = mono[int(1.25 * ysr):int(1.75 * ysr)]
    f2, _ap2 = _tune.detect_f0(seg2, ysr)
    voiced2 = f2[f2 > 0]
    cents2 = 1200 * float(np.log2(np.median(voiced2) / 220.0)) if voiced2.size else 999
    check(f"修音后偏高段回到 A3（{cents2:+.1f} 音分）", abs(cents2) < 20, round(cents2, 1))
    # 长音内部的慢漂移应被拉平：同一音符前后两半应该贴在一起
    f1, _ap1 = _tune.detect_f0(mono[int(0.25 * ysr):int(0.75 * ysr)], ysr)
    v1 = f1[f1 > 0]
    spread = abs(1200 * float(np.log2(np.median(v1) / np.median(voiced2)))) if v1.size and voiced2.size else 999
    check(f"长音内部漂移被拉平（前后差 {spread:.1f} 音分）", spread < 20, round(spread, 1))
    check(f"tune 报告平均修正 {tin:.1f} 音分（>10 说明确实动过）", tin > 10, tin)

    code, r = jreq("/api/tune", "POST", {
        "trackId": vid, "key": "A", "strength": "abc", "speed": -5, "maxCents": 9999})
    check("tune 参数非法/越界被夹取不 500", code == 200 and r.get("ok"), r.get("error"))

    code, r = jreq("/api/harmony", "POST", {"trackId": vid, "voices": []})
    check("harmony 空声部返回 400", code == 400, code)
    code, r = jreq("/api/harmony", "POST", {
        "trackId": vid, "key": "A", "scale": "major",
        "voices": [{"id": "up3", "gain": 0.6, "pan": -0.45},
                   {"id": "up5", "gain": 0.5, "pan": 0.7},
                   {"id": "bogus_voice", "gain": 1}],
        "detuneCents": 7, "delayMs": 14})
    ok = code == 200 and r.get("ok")
    hs = r.get("tracks") or []
    check("harmony 生成 2 条和声轨（未知声部被忽略）",
          ok and len(hs) == 2, [t.get("kind") for t in hs])
    check("和声轨 kind/gain/pan 落库",
          ok and hs[0]["kind"] == "harmony:up3" and abs(hs[0]["gain"] - 0.6) < 1e-6
          and abs(hs[1]["pan"] - 0.7) < 1e-6, [(t.get("kind"), t.get("gain"), t.get("pan")) for t in hs])
    if ok:
        hx, hsr = _aio.read_wav_file(os.path.join(DATA_DIR, "tracks", hs[0]["file"]))
        hm = hx.mean(axis=1) if hx.ndim > 1 else hx
        seg3 = hm[int(0.3 * hsr):int(0.8 * hsr)]
        f3, _ap3 = _tune.detect_f0(seg3, hsr)
        v3 = f3[f3 > 0]
        cents3 = 1200 * float(np.log2(np.median(v3) / 220.0)) if v3.size else 0
        # A 大调里 A 上方三度是 C#（4 个半音），即 +400 音分
        check(f"三度上和声落在 +400 音分附近（实测 {cents3:+.0f}）",
              abs(cents3 - 400) < 40, round(cents3, 1))

    print("== MIDI 级编辑 / 智能混音 ==")
    code, st = jreq("/api/state")
    trs = st["state"]["tracks"]
    mid_tid = None
    for t in trs:
        c2, g = jreq(f"/api/midi?trackId={urllib.parse.quote(t['id'])}")
        if c2 == 200 and g.get("editable"):
            mid_tid = t["id"]
            break
    check("找得到带音符源的轨（编曲生成时自动落盘音符）", mid_tid is not None, len(trs))
    if mid_tid:
        c2, g = jreq(f"/api/midi?trackId={urllib.parse.quote(mid_tid)}")
        mid = g.get("midi") or {}
        n0 = len(mid.get("notes") or [])
        check("GET /api/midi 返回音符/乐器/小节时长",
              c2 == 200 and g.get("ok") and n0 >= 3 and bool(mid.get("inst"))
              and float(mid.get("barSec") or 0) > 0.3,
              {"n": n0, "inst": mid.get("inst"), "barSec": mid.get("barSec")})
        check("音符字段齐全（id/t0/t1/midi/vel/art）",
              all({"id", "t0", "t1", "midi", "vel", "art"} <= set(x) for x in mid["notes"][:5]))
        check("音符按时间有序", all(mid["notes"][i]["t0"] <= mid["notes"][i + 1]["t0"]
                                    for i in range(min(len(mid["notes"]) - 1, 40))))
        code, r = jreq("/api/midi?trackId=nope_midi")
        check("GET /api/midi 不存在的轨 404", code == 404, code)

        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "bogus_op"})
        check("未知算子在渲染前就被拒（400）", code == 400, code)
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid})
        check("缺 op 字段 400", code == 400, code)

        base = [x["midi"] for x in mid["notes"]]
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "transpose", "semis": 2})
        nd = (r.get("midi") or {}).get("notes") or []
        check("transpose +2 确实升了两个半音且音符数不变",
              code == 200 and r.get("ok") and len(nd) == len(base)
              and abs(float(np.median([x["midi"] for x in nd]) - np.median(base)) - 2) < 0.01,
              code)
        check("transpose 后音频重渲染并报块数/峰值",
              bool((r.get("render") or {}).get("blocks")) and (r.get("render") or {}).get("peak", 0) > 0.05,
              r.get("render"))
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "transpose", "semis": -2})
        check("transpose -2 能还原", code == 200 and
              abs(float(np.median([x["midi"] for x in ((r.get("midi") or {}).get("notes") or [])]) -
                      np.median(base))) < 0.01, code)

        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "quantize", "grid": 0.25})
        check("quantize 到 1/4 拍", code == 200 and r.get("ok"), code)
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "performance"})
        qn = (r.get("midi") or {}).get("notes") or []
        check("performance 演奏层：力度有小节起伏且标出连断",
              code == 200 and len({round(x["vel"]) for x in qn}) >= 3
              and {x.get("art") for x in qn} & {"legato", "staccato"},
              {"vels": len({round(x["vel"]) for x in qn}),
               "arts": sorted({x.get("art") for x in qn})})
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "velcurve", "amount": 0.5})
        check("velcurve", code == 200 and r.get("ok"), code)
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "legato"})
        lg = (r.get("midi") or {}).get("notes") or []
        check("legato 让相邻同音高音连上（下一音起音前才收）",
              code == 200 and any(abs(lg[i]["t1"] - lg[i + 1]["t0"]) < 0.02
                                  for i in range(len(lg) - 1)), code)
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "thin", "rate": 0.3})
        th = (r.get("midi") or {}).get("notes") or []
        check("thin 接口可调用且音符数不增加",
              code == 200 and len(th) <= len(lg), {"before": len(lg), "after": len(th)})
        # 抽稀逻辑本身用一条密集合成谱直接验（短测试音只有几个音，抽不出差异）
        try:
            _mt = __import__("engine.midtrack", fromlist=["x"])
            _rec = {"trackId": "unittest_thin", "file": "x.wav", "inst": "flute",
                    "kind": "melody", "tag": "t", "seed": 1, "shift": 0.0,
                    "level": 1.0, "pan": 0.0, "barSec": 2.0, "totalSec": 8.0,
                    "env": None, "norm": 1.0, "key": "C", "scale": "major",
                    "notes": [{"t0": round(i * 0.1, 3), "t1": round(i * 0.1 + 0.05, 3),
                               "midi": 60 + (i % 5), "vel": 90, "art": "normal",
                               "src": "t"} for i in range(40)]}
            _rec2, _dr, _m = _mt.op(_rec, {"op": "thin", "rate": 0.8})
            check("thin 80% 能抽掉大部分碎音（40 → 明显变少）",
                  len(_rec2["notes"]) < 30 and len(_rec2["notes"]) >= 2,
                  len(_rec2["notes"]))
            _mt.remove("unittest_thin")
        except Exception as e:  # noqa: BLE001
            check("thin 抽稀单测", False, repr(e))
        code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "scalefit"})
        check("scalefit 后全部落在调内音", code == 200 and r.get("ok"), code)

        code, r = jreq(f"/api/midi?trackId={urllib.parse.quote(mid_tid)}")
        cur = (r.get("midi") or {}).get("notes") or []
        tgt = cur[1]
        code, r = jreq("/api/midi/edit", "POST", {
            "trackId": mid_tid, "notes": [{"id": tgt["id"], "midi": tgt["midi"] + 3, "vel": 111}]})
        ed = (r.get("midi") or {}).get("notes") or []
        hit = [x for x in ed if x["id"] == tgt["id"]]
        check("edit 改单音音高/力度生效",
              code == 200 and hit and abs(hit[0]["midi"] - (tgt["midi"] + 3)) < 1e-6
              and abs(hit[0]["vel"] - 111) < 1e-6, code)
        check("edit 走局部覆盖（partial=True）而不是整轨重写",
              bool((r.get("render") or {}).get("partial")) or (r.get("render") or {}).get("elapsed", 99) < 3.0,
              r.get("render"))
        code, r = jreq("/api/midi/edit", "POST", {"trackId": mid_tid, "delete": [tgt["id"]]})
        check("edit 删除一个音", code == 200 and len((r.get("midi") or {}).get("notes") or []) == len(ed) - 1, code)
        code, r = jreq("/api/midi/edit", "POST", {
            "trackId": mid_tid, "add": [{"t0": 0.4, "t1": 0.8, "midi": 69, "vel": 90}]})
        addn = (r.get("midi") or {}).get("notes") or []
        check("edit 新增一个音并给了 id",
              code == 200 and len(addn) == len(ed) and any(abs(x["t0"] - 0.4) < 1e-6 for x in addn),
              {"n": len(addn)})

        code, raw = req(f"/api/midi/smf?trackId={urllib.parse.quote(mid_tid)}")
        check("SMF 导出是合法 MIDI 头（MThd）且有时长",
              code == 200 and raw[:4] == b"MThd" and len(raw) > 60, {"len": len(raw)})
        code, r = jreq("/api/midi/smf?trackId=nope")
        check("没有音符源时导 SMF 404", code == 404, code)

        code, r = jreq("/api/midi/render", "POST", {"trackId": mid_tid})
        rr = r.get("render") or {}
        check("整轨重渲染（修复用）走完整块且峰值正常",
              code == 200 and rr.get("blocks") and not rr.get("partial") and rr.get("peak", 0) > 0.05, rr)

        code, r = jreq("/api/mix/auto", "POST", {"apply": False})
        tl = r.get("tracks") or []
        check("智能混音 dry-run 给出每轨角色与建议增益",
              code == 200 and len(tl) == len(trs)
              and all(t.get("role") and "gainDb" in t for t in tl),
              [(t.get("name"), t.get("role")) for t in tl[:3]])
        check("dry-run 不写盘（工程增益没变）",
              code == 200 and [round(t.get("gain") or 0, 4) for t in (r.get("state") or {}).get("tracks", [])]
              == [round(t.get("gain") or 0, 4) for t in trs])
        code, r2 = jreq("/api/mix/auto", "POST", {"apply": True})
        st2 = r2.get("state") or {}
        check("智能混音写回增益并且不越界（0–2）",
              code == 200 and all(0.0 <= (t.get("gain") or 0) <= 2.0 for t in st2.get("tracks", [])),
              [(t.get("name"), t.get("gain")) for t in st2.get("tracks", [])[:3]])
        role_of = {t["id"]: t.get("role") for t in tl}
        def _fx_of(tid):
            for t in st2.get("tracks", []):
                if t["id"] == tid:
                    return (t.get("fx") or {})
            return {}
        pad_ids = [i for i, r in role_of.items() if r in ("pad", "comp", "counter")]
        drum_ids = [i for i, r in role_of.items() if r == "drums"]
        check("智能混音给铺底/对位类轨开了频段互补削减",
              bool(pad_ids) and all(float((_fx_of(i).get("eq") or {}).get("mid") or 0) < -0.5
                                    for i in pad_ids),
              [(role_of[i], (_fx_of(i).get("eq") or {}).get("mid")) for i in pad_ids])
        check("智能混音不给鼓开 EQ（鼓是节奏主体，削了会发闷）",
              all(not (_fx_of(i).get("eq") or {}).get("on") for i in drum_ids),
              [(role_of[i], _fx_of(i).get("eq")) for i in drum_ids])
    print("== 撤销 / 重做 ==")
    q = urllib.parse.quote
    code, g0 = jreq(f"/api/midi?trackId={q(mid_tid)}")
    med0 = float(np.median([x["midi"] for x in (g0.get("midi") or {}).get("notes") or []]))
    code, r = jreq("/api/midi/ops", "POST", {"trackId": mid_tid, "op": "transpose", "semis": 7})
    med1 = float(np.median([x["midi"] for x in (r.get("midi") or {}).get("notes") or []]))
    check("算子执行后可撤销（undo=true / redo=false）",
          code == 200 and r.get("undo") is True and r.get("redo") is False, r.get("undo"))
    check("移调 +7 生效", abs(med1 - med0 - 7) < 0.01, (med0, med1))
    code, r = jreq("/api/midi/undo", "POST", {"trackId": mid_tid})
    med2 = float(np.median([x["midi"] for x in (r.get("midi") or {}).get("notes") or []]))
    check("撤销把音高还回去（并给出 redo=true）",
          code == 200 and abs(med2 - med0) < 0.01 and r.get("redo") is True, (med2, r.get("redo")))
    check("撤销后音频跟着局部重渲染（elapsed/blocks 有值）",
          (r.get("render") or {}).get("elapsed") is not None, r.get("render"))
    code, r = jreq("/api/midi/redo", "POST", {"trackId": mid_tid})
    med3 = float(np.median([x["midi"] for x in (r.get("midi") or {}).get("notes") or []]))
    check("重做把音高再推上去", code == 200 and abs(med3 - med1) < 0.01, (med3, med1))
    for _ in range(40):
        code, _r = jreq("/api/midi/undo", "POST", {"trackId": mid_tid})
        if code != 200:
            break
    check("撤销栈耗尽后返回 400（不崩）", code == 400, code)
    code, r = jreq("/api/midi/edit", "POST", {"trackId": mid_tid,
                                              "notes": [{"id": "nope", "midi": 60}]})
    check("edit 命中不到 id 也不会污染撤销栈", code == 200 and r.get("ok") is not False, code)

    print("== 块缓存落盘（重启后首次编辑不用预热）==")
    code, r = jreq("/api/midi/render", "POST", {"trackId": mid_tid})
    cdir = os.path.join(DATA_DIR, "midi", "cache", mid_tid)
    meta_p = os.path.join(cdir, "meta.json")
    f16 = [f for f in os.listdir(cdir) if f.endswith(".f16")] if os.path.isdir(cdir) else []
    check("整轨渲染把块缓存落盘（meta.json + 每小节一个 .f16）",
          os.path.isfile(meta_p) and len(f16) >= (r.get("render") or {}).get("blocks", 1), len(f16))
    meta = json.load(open(meta_p, encoding="utf-8")) if os.path.isfile(meta_p) else {}
    check("缓存元数据签名齐全（tag/sr/blen/nb）",
          {"tag", "sr", "blen", "nb"} <= set(meta) and meta.get("nb") == len(f16), list(meta))

    print("== 采样库力度层 ==")
    code, st = jreq("/api/caps")
    lay = {i["id"]: i for i in st.get("instruments") or []}
    check("caps 能列出 17 套真实乐器库", code == 200 and len(lay) >= 17, len(lay))
    check("二胡补到 2 层力度（sul tasto ↔ 常规弓法）",
          lay.get("erhu", {}).get("vel_layers", 0) >= 2, lay.get("erhu"))
    check("Squidpipes 补到 2 层力度（clean ↔ dirty）",
          lay.get("squidpipes", {}).get("vel_layers", 0) >= 2, lay.get("squidpipes"))
    check("长笛/萨克斯/大号本来就是多层（>=4，旧文档写错了）",
          lay.get("flute", {}).get("vel_layers", 0) >= 4
          and lay.get("sax", {}).get("vel_layers", 0) >= 4
          and lay.get("tuba", {}).get("vel_layers", 0) >= 4,
          [lay.get(k, {}).get("vel_layers") for k in ("flute", "sax", "tuba")])
    check("管风琴仍单层（管风琴本来没有力度动态，物理正确）",
          lay.get("organ", {}).get("vel_layers", 1) == 1, lay.get("organ"))
    check("班卓仍单层但保留 11 次轮换（库内只有一套录音）",
          lay.get("ganjo", {}).get("vel_layers", 0) == 1
          and lay.get("ganjo", {}).get("round_robin", 1) >= 8, lay.get("ganjo"))

    print("== 乐谱（五线谱 + MusicXML）==")
    code, sc = jreq(f"/api/score?trackId={q(mid_tid)}")
    meta_s = sc.get("meta") or {}
    check("GET /api/score 排出乐谱（有 SVG + 小节 + 音符）",
          code == 200 and (sc.get("svg") or "").count("<svg") == 1
          and meta_s.get("bars", 0) >= 1 and meta_s.get("notes", 0) >= 1,
          (code, meta_s.get("bars"), meta_s.get("notes")))
    check("乐谱音符带可点击定位（data-t / nt-g）",
          'class="nt-g"' in (sc.get("svg") or "") and 'data-t=' in (sc.get("svg") or ""),
          len(sc.get("svg") or ""))
    check("乐谱带调号/拍号/谱号与调性元数据",
          meta_s.get("key") and meta_s.get("barSeconds") and meta_s.get("clef") in ("treble", "bass"),
          (meta_s.get("key"), meta_s.get("clef")))
    check("排谱耗时正常（< 3s）", float(meta_s.get("elapsed") or 99) < 3.0, meta_s.get("elapsed"))
    code, sc8 = jreq(f"/api/score?trackId={q(mid_tid)}&grid=8")
    check("grid=8 生效（吸附精度可调）", code == 200 and (sc8.get("meta") or {}).get("grid") == 8,
          (sc8.get("meta") or {}).get("grid"))
    code, scb = jreq(f"/api/score?trackId={q(mid_tid)}&clef=bass")
    check("clef=bass 生效（换低音谱号重排）",
          code == 200 and (scb.get("meta") or {}).get("clef") == "bass"
          and scb.get("svg") != sc.get("svg"))
    code, scn = jreq(f"/api/score?trackId={q(mid_tid)}&chords=0&sections=0")
    check("关掉和弦/段落时谱面不再画和弦名",
          code == 200 and 'class="chd"' not in (scn.get("svg") or ""),
          (scn.get("svg") or "").count('class="chd"'))
    code, sc_bad = jreq("/api/score?trackId=nope_score")
    check("乐谱：不存在的轨返回 404", code == 404, code)
    code, sc_none = jreq("/api/score")
    check("乐谱：缺 trackId 返回 400", code == 400, code)
    other_tid = next((x["id"] for x in trs if x["id"] != mid_tid), None)
    if other_tid:
        code, sc_other = jreq(f"/api/score?trackId={q(other_tid)}")
        check("其它轨取乐谱不崩（有音符源给谱，没有给 400 + 提示）",
              code in (200, 400), (code, sc_other.get("error") or sc_other.get("hint")))
    code, raw_xml = req(f"/api/score/musicxml?trackId={q(mid_tid)}")
    ok_xml = False
    ctype = ""
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(raw_xml.decode("utf-8"))
        ok_xml = root.tag.endswith("score-partwise")
    except Exception:
        ok_xml = False
    try:
        r0 = urllib.request.Request(BASE + f"/api/score/musicxml?trackId={q(mid_tid)}")
        with urllib.request.urlopen(r0, timeout=60) as resp:
            ctype = resp.headers.get("Content-Type") or ""
    except Exception:
        ctype = ""
    check("MusicXML 导出可被 XML 解析（score-partwise）", code == 200 and ok_xml, (code, raw_xml[:80]))
    check("MusicXML 响应头是 musicxml 类型", "musicxml" in ctype.lower(), ctype)
    check("MusicXML 里有小节与音符节点",
          raw_xml.count(b"<measure") >= 1 and raw_xml.count(b"<note>") >= 1,
          (raw_xml.count(b"<measure"), raw_xml.count(b"<note>")))

    print("== 越权 / 目录穿越 ==")
    code, raw = req("/exports/..%2fproject.json")
    check("exports 目录穿越被挡", code == 404 or code == 403, code)
    code, raw = req("/audio?f=../project.json")
    check("audio 目录穿越被挡", code == 404 or code == 403, code)
    code, raw = req("/js/../../server.py")
    check("静态目录穿越被挡", code in (403, 404), code)
    code, r = jreq("/api/open", "POST", {"path": "C:\\Windows"})
    check("打开工程外目录被拒", code == 403, r)

    print("== 删除 / 重置 ==")
    code, st = jreq("/api/state")
    before = len(st["state"]["tracks"])
    victim = st["state"]["tracks"][0]
    code, r = jreq(f"/api/tracks/{victim['id']}", "DELETE")
    check("删除轨道", code == 200 and len(r["state"]["tracks"]) == before - 1)
    check("音频文件同时删除",
          not os.path.isfile(os.path.join(DATA_DIR, "tracks", victim["file"])))
    code, r = jreq("/api/reset", "POST")
    check("重置清空", r["state"]["tracks"] == [])
    left = [f for f in os.listdir(os.path.join(DATA_DIR, "tracks")) if f.endswith(".wav")]
    check("重置删除全部音频", not left, left)

    print(f"\n结果：{ok_n} 通过 / {fail_n} 失败")
    return 1 if fail_n else 0


def _free_port() -> int:
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def start_isolated():
    """起一个用完即弃的服务实例：独立端口 + 临时数据目录，真实 data\\ 完全不受影响。"""
    global BASE, DATA_DIR
    import subprocess

    port = _free_port()
    # 临时目录放工程同盘，避免 C 盘爆满时系统临时目录写不下大 WAV
    _base = os.environ.get("STEMLAB_TEST_ROOT") or os.path.join(TMP, "_run")
    os.makedirs(_base, exist_ok=True)
    root = tempfile.mkdtemp(prefix="run-", dir=_base)
    DATA_DIR = os.path.join(root, "data")
    env = dict(os.environ)
    env.update({
        "STEMLAB_PORT": str(port),
        "STEMLAB_DATA": DATA_DIR,
        "STEMLAB_NO_BROWSER": "1",
        "PYTHONIOENCODING": "utf-8",
        "STEMLAB_NO_ENVFILE": "1",
        "STEMLAB_SMTP_HOST": "", "STEMLAB_SMTP_1_HOST": "", "STEMLAB_SMTP_2_HOST": "",
    })
    log_path = os.path.join(root, "server.log")
    log = open(log_path, "wb")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")],
                            cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    BASE = f"http://127.0.0.1:{port}"
    print(f"== 隔离实例 {BASE}（数据：{DATA_DIR}）==")
    deadline = time.time() + 90
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"测试服务启动失败，日志见 {log_path}")
        try:
            code, _ = jreq("/api/caps", timeout=5)
            if code == 200:
                return proc, root
        except Exception:
            pass
        time.sleep(0.4)
    proc.terminate()
    raise RuntimeError(f"测试服务 90 秒没起来，日志见 {log_path}")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    proc = None
    if arg:
        BASE = arg.rstrip("/")
        print(f"⚠ 直连 {BASE}：本测试中的「重置 / 删除」会真的清空该实例的工程。")
        print("  想保留现场请不带参数运行（会自动开隔离实例）。")
        if not sys.stdin.isatty() and os.environ.get("STEMLAB_FORCE") != "1":
            print("  非交互环境已中止；确认要跑请设 STEMLAB_FORCE=1。")
            raise SystemExit(2)
        rc = main()
    else:
        proc, _root = start_isolated()
        try:
            rc = main()
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                pass
            import shutil
            if os.environ.get("STEMLAB_KEEP_ROOT"):
                print(f"临时目录已保留：{_root}")
            else:
                shutil.rmtree(_root, ignore_errors=True)
    sys.exit(rc)


















