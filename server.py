"""StemLab 本地服务：仅监听 127.0.0.1，所有音频处理都在本机完成。

启动：python server.py  （或双击 start.bat）
"""
from __future__ import annotations

import base64
import glob
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine import ace, arranger, audio_io, dsp, fx as fxmod, instruments, mixer, project, samples, tags, tune as tunemod  # noqa: E402
from engine import analysis as an_mod, autoscore as autoscore_mod  # noqa: E402
from engine import melody as melody_mod  # noqa: E402
from engine import midtrack as midtrack_mod  # noqa: E402
from engine import mixauto as mixauto_mod  # noqa: E402
from engine import performance as perf_mod  # noqa: E402
from engine import release as release_mod  # noqa: E402
from engine import score as score_mod  # noqa: E402
from engine import symbolic as symbolic_mod  # noqa: E402
from engine import hooks  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "web")
PORT = int(os.environ.get("STEMLAB_PORT", "8770"))
# 监听地址由 hooks 决定：默认只服务本机，放到反向代理后面时才对外监听
HOST = os.environ.get("STEMLAB_HOST") or hooks.default_host()

JOBS: dict[str, dict] = {}          # 后台任务（批量处理成品）进度
JOBS_LOCK = threading.Lock()


def _json_default(o):
    """numpy 标量 / 路径等转成 JSON 原生类型，别让 np.bool_ 这种把整个响应打 500。"""
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, (set, tuple)):
        return list(o)
    if isinstance(o, os.PathLike):
        return os.fspath(o)
    raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")


def _fnum(v, default: float, lo: float | None = None, hi: float | None = None) -> float:
    """把请求里的任意值转成有限的 float；坏值/NaN 一律回落默认值（别让 500 冒到界面上）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x or x in (float("inf"), float("-inf")):
        return default
    if lo is not None and x < lo:
        x = lo
    if hi is not None and x > hi:
        x = hi
    return x


def _inum(v, default: int, lo: int | None = None, hi: int | None = None) -> int:
    return int(_fnum(v, float(default), None if lo is None else float(lo),
                      None if hi is None else float(hi)))


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}

# 所有会改动工程/磁盘的请求串行执行，避免并发读写 project.json 时互相覆盖
WRITE_LOCK = threading.Lock()
# 试听文件是固定的两个文件名，只保护写盘那一下，别让渲染过程也排队
_PREVIEW_LOCK = threading.Lock()

# caps 里最慢的是探测 ffmpeg / demucs，只缓存这一小块；
# 乐器库、采样库、效果器这些"装了新的就该立刻看见"的部分每次现算（都很快）。
_CAPS_SLOW: dict | None = None
_CAPS_TS: list = [0.0]


def _caps_slow() -> dict:
    global _CAPS_SLOW
    # 缓存 20 秒就够：pip install imageio-ffmpeg 或丢 bin\ffmpeg.exe 之后刷新页面立刻能看到
    if _CAPS_SLOW is None or time.time() - _CAPS_TS[0] > 20:
        ff_path, ff_src = audio_io.ffmpeg_source()
        _CAPS_SLOW = {
            "demucs": dsp.demucs_available(),
            "demucs_info": dsp.demucs_info(),
            "ffmpeg": bool(ff_path),
            "ffmpeg_source": ff_src,
            "ffmpeg_path": ff_path,
            "mp3": audio_io.mp3_backend(),
        }
        _CAPS_TS[0] = time.time()
    return _CAPS_SLOW


def caps() -> dict:
    out = dict(_caps_slow())
    out.update({
        "sample_rate": audio_io.PROJECT_SR,
        "genres": arranger.GENRE_LABEL,
        "parts": arranger.PART_LABEL,
        "samples": samples.info(),
        "samples_line": samples.summary_line(),
        "instruments": instruments.list_all(),
        "instruments_line": instruments.summary_line(),
        "fx": fxmod.info(),
        "tune": tunemod.info(),
        "tags": {"fields": tags.FIELDS, "mutagen": tags.has_mutagen(),
                 "ext": sorted(tags.AUDIO_EXT)},
        "loud": release_mod.LOUD_PRESETS,
        "root": BASE,
    })
    return out


class Api(BaseHTTPRequestHandler):
    server_version = "StemLab/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------ 基础工具
    def log_message(self, fmt, *args):  # 精简日志
        if "/api/" in (self.path or ""):
            sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _origin_ok(self) -> bool:
        """只允许本站页面调用：挡住别的网站对服务的跨站写入与 DNS rebinding。"""
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if not hooks.public_host_ok(host):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True  # 本机 curl / 脚本不带 Origin
        try:
            o = urlparse(origin)
        except Exception:
            return False
        if o.scheme not in ("http", "https"):
            return False
        oh = (o.hostname or "").lower()
        return oh in ("127.0.0.1", "localhost", "::1") or hooks.public_host_ok(oh)

    def _deny_foreign(self) -> bool:
        """写操作前的来源校验；不放行时已写好 403，调用方直接 return。"""
        if self._origin_ok():
            return False
        self._err("拒绝来自其他网站的请求（本服务仅接受本机页面调用）", 403)
        return True

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict | None = None, accept_range: bool = False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if accept_range:
            self.send_header("Accept-Ranges", "bytes")
        origin = (self.headers.get("Origin") or "").strip()
        if origin and self._origin_ok():  # 只为同源页面回 CORS 头，不再通配 *
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=_json_default).encode("utf-8"))

    def _err(self, msg: str, code: int = 400):
        self._json({"ok": False, "error": msg}, code)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _payload(self) -> dict:
        if getattr(self, "_pl_cache", None) is not None:
            return self._pl_cache
        raw = self._body()
        if not raw:
            self._pl_cache = {}
            return {}
        try:
            self._pl_cache = json.loads(raw.decode("utf-8"))
        except Exception:
            self._pl_cache = {}
        if not isinstance(self._pl_cache, dict):
            self._pl_cache = {}
        return self._pl_cache

    def _serve_file(self, path: str):
        if not os.path.isfile(path):
            self._err("文件不存在", 404)
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        is_audio = ext in (".wav", ".mp3", ".m4a", ".flac", ".ogg")
        rng = (self.headers.get("Range") or "").strip()
        if is_audio and rng.startswith("bytes="):
            # 支持 Range，否则 <audio> 拖动进度条会从头开始
            size = os.path.getsize(path)
            spec = rng[len("bytes="):].split(",")[0].strip()
            a, _, b = spec.partition("-")
            try:
                if a:                                   # bytes=100-200 / bytes=100-
                    start = int(a)
                    end = int(b) if b else size - 1
                else:                                   # bytes=-500 = 最后 500 字节
                    if not b:
                        start, end = 0, size - 1
                    else:
                        start = max(0, size - int(b))
                        end = size - 1
            except ValueError:
                start, end = 0, size - 1
            start = max(0, min(start, size - 1))
            end = max(start, min(end, size - 1))
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(end - start + 1)
            self._send(206, chunk, ctype,
                       extra={"Content-Range": "bytes %d-%d/%d" % (start, end, size)},
                       accept_range=True)
            return
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, ctype, accept_range=is_audio)

    # ------------------------------------------------------------ GET
    def do_GET(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if not hooks.public_host_ok(host):
            self._err("这个域名没有绑定到本服务", 403)
            return
        u = urlparse(self.path)
        p = unquote(u.path)
        q = parse_qs(u.query)
        self._pl_cache = None
        if not hooks.enter(self, p, "GET"):
            return
        try:
            if hooks.handle_get(self, p, q):
                return
            if not hooks.guard(self, p, None, q):
                return
            if p in ("/", "/index.html"):
                self._serve_file(os.path.join(WEB, "index.html"))
            elif p.startswith("/css/") or p.startswith("/js/") or p.startswith("/assets/"):
                target = os.path.normpath(os.path.join(WEB, p.lstrip("/")))
                if not target.startswith(WEB):
                    self._err("非法路径", 403)
                    return
                self._serve_file(target)
            elif p == "/audio" and "f" in q:
                name = os.path.basename(q["f"][0])
                self._serve_file(os.path.join(project.tracks_dir(), name))
            elif p.startswith("/preview/"):
                # 成品处理的试听文件，放在 data\_preview，不污染 data\exports
                name = os.path.basename(p)
                self._serve_file(os.path.join(project.previews_dir(), name))
            elif p.startswith("/exports/"):
                # 允许 exports 下一层子目录（分轨目录 / _preview 试听），但不许穿越
                rel = unquote(p[len("/exports/"):]).replace("\\", "/")
                parts = [x for x in rel.split("/") if x not in ("", ".", "..")]
                if not parts:
                    self._err("文件不存在", 404)
                else:
                    self._serve_file(os.path.join(project.exports_dir(), *parts))
            elif p == "/api/state":
                self._json({"ok": True, "state": project.load()})
            elif p == "/api/tag":
                self._tag_read(q)
            elif p == "/api/tag/cover":
                self._tag_cover(q)
            elif p == "/api/tag/list":
                self._tag_list(q)
            elif p == "/api/caps":
                self._json({"ok": True, **caps()})
            elif p == "/api/samples":
                self._json({"ok": True, "samples": samples.info(),
                            "line": samples.summary_line()})
            elif p == "/api/ace":
                self._json({"ok": True, **ace.info()})
            elif p == "/api/fx/ir":
                self._fx_ir(q)
            elif p == "/api/analyze":
                self._analyze(q)
            elif p == "/api/midi":
                self._midi_get(q)
            elif p == "/api/midi/smf":
                self._midi_smf(q)
            elif p == "/api/score":
                self._score(q)
            elif p == "/api/score/musicxml":
                self._score_xml(q)
            elif p == "/api/job":
                self._job_status(q)
            elif p == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._err("未知接口", 404)
        except Exception:
            traceback.print_exc()
            self._err("服务端异常", 500)
        finally:
            hooks.leave()

    # ------------------------------------------------------------ POST
    def do_POST(self):
        if self._deny_foreign():
            return
        u = urlparse(self.path)
        p = unquote(u.path)
        q = parse_qs(u.query)
        self._pl_cache = None
        if not hooks.enter(self, p, "POST"):
            return
        try:
            if p in hooks.GATED_PATHS:
                if not hooks.guard(self, p, self._payload(), q):
                    return
            if hooks.wants_post(p) and hooks.handle_post(self, p, q, self._payload()):
                return
            _block = hooks.open_block_msg(p)
            if _block:
                self._json({"ok": False, "error": _block, "code": "forbidden"}, 403)
                return
            if p == "/api/tracks":
                with WRITE_LOCK:
                    self._import_track(q)
            elif p == "/api/tag":
                with WRITE_LOCK:
                    self._tag_write(self._payload())
            elif p == "/api/separate":
                with WRITE_LOCK:
                    self._separate(self._payload())
            elif p == "/api/arrange":
                with WRITE_LOCK:
                    self._arrange(self._payload())
            elif p == "/api/song_analysis":
                self._song_analysis(self._payload())
            elif p == "/api/autoscore":
                with WRITE_LOCK:
                    self._autoscore(self._payload())
            elif p == "/api/melody":
                with WRITE_LOCK:
                    self._melody(self._payload())
            elif p == "/api/midi/rebuild":
                with WRITE_LOCK:
                    self._midi_rebuild(self._payload())
            elif p == "/api/midi/edit":
                with WRITE_LOCK:
                    self._midi_write(self._payload(), "edit")
            elif p == "/api/midi/ops":
                with WRITE_LOCK:
                    self._midi_write(self._payload(), "ops")
            elif p == "/api/midi/render":
                with WRITE_LOCK:
                    self._midi_write(self._payload(), "render")
            elif p == "/api/midi/undo":
                with WRITE_LOCK:
                    self._midi_write(self._payload(), "undo")
            elif p == "/api/midi/redo":
                with WRITE_LOCK:
                    self._midi_write(self._payload(), "redo")
            elif p == "/api/mix/auto":
                with WRITE_LOCK:
                    self._mix_auto(self._payload())
            elif p == "/api/tune":
                with WRITE_LOCK:
                    self._tune(self._payload())
            elif p == "/api/harmony":
                with WRITE_LOCK:
                    self._harmony(self._payload())
            elif p == "/api/export":
                self._export(self._payload())
            elif p == "/api/export_stems":
                self._export_stems(self._payload())
            elif p == "/api/release_check":
                self._release_check(self._payload())
            elif p == "/api/preview":
                self._preview(self._payload())
            elif p == "/api/fade_file":
                self._fade_file(self._payload())
            elif p == "/api/fade_folder":
                self._fade_folder(self._payload())
            elif p == "/api/open":
                self._open_folder(self._payload())
            elif p == "/api/reset":
                with WRITE_LOCK:
                    self._json({"ok": True, "state": project.reset(project.load())})
            elif p == "/api/ace/config":
                self._ace_config(self._payload())
            elif p == "/api/ace/test":
                self._ace_test(self._payload())
            elif p == "/api/ace/generate":
                self._ace_generate(self._payload())
            elif p == "/api/ace/status":
                with WRITE_LOCK:
                    self._ace_status(self._payload())
            else:
                self._err("未知接口", 404)
        except Exception as e:
            traceback.print_exc()
            self._err(f"处理失败：{e}", 500)
        finally:
            hooks.leave()

    def do_PATCH(self):
        if self._deny_foreign():
            return
        u = urlparse(self.path)
        p = unquote(u.path)
        self._pl_cache = None
        if not hooks.enter(self, p, "PATCH"):
            return
        try:
            if hooks.handle_patch(self, p, self._payload()):
                return
            if p == "/api/project":
                with WRITE_LOCK:
                    self._patch_project(self._payload())
            elif p.startswith("/api/tracks/"):
                with WRITE_LOCK:
                    self._patch_track(p.rsplit("/", 1)[-1], self._payload())
            else:
                self._err("未知接口", 404)
        except Exception as e:
            traceback.print_exc()
            self._err(f"处理失败：{e}", 500)
        finally:
            hooks.leave()

    def do_DELETE(self):
        if self._deny_foreign():
            return
        u = urlparse(self.path)
        p = unquote(u.path)
        self._pl_cache = None
        if not hooks.enter(self, p, "DELETE"):
            return
        try:
            if p.startswith("/api/tracks/"):
                with WRITE_LOCK:
                    state = project.load()
                    tid = p.rsplit("/", 1)[-1]
                    ok = project.delete_track(state, tid)
                    if ok:
                        midtrack_mod.remove(tid)
                    self._json({"ok": ok, "state": state})
            else:
                self._err("未知接口", 404)
        except Exception as e:
            self._err(f"处理失败：{e}", 500)
        finally:
            hooks.leave()

    # ------------------------------------------------------------ 业务
    def _import_track(self, q: dict):
        raw_name = os.path.basename(q.get("name", ["导入音轨"])[0]) or "导入音轨"
        src_ext = os.path.splitext(raw_name)[1].lower()
        name = os.path.splitext(raw_name)[0][:60]
        data = self._body()
        if not data:
            self._err("空文件")
            return
        # 前端万一没带后缀（或名字被改过），按文件头把格式猜回来：
        # 没有正确后缀 ffmpeg 选不到 demuxer、mutagen 也认不出容器，标签就全丢了。
        if src_ext not in (".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".wma", ".ape"):
            head = data[:12]
            if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
                src_ext = ".mp3"
            elif head[:4] == b"fLaC":
                src_ext = ".flac"
            elif head[:4] == b"RIFF":
                src_ext = ".wav"
            elif head[4:8] == b"ftyp":
                src_ext = ".m4a"
            elif head[:4] == b"OggS":
                src_ext = ".ogg"
            elif head[:4] == b"FORM":
                src_ext = ".aiff"
        if src_ext and not os.path.splitext(raw_name)[1]:
            raw_name = name + src_ext
        # 源文件的资料（标题/艺术家/封面…）先读出来，转成工程 wav 后原样带过去
        try:
            meta = tags.read_bytes(data, raw_name)
        except Exception:
            meta = {"tags": {}, "cover": None}
        try:
            x, sr = audio_io.read_wav_bytes(data)
        except Exception as e:
            # 不是可解析的 WAV：退回 ffmpeg 直接解码（mp3/flac/m4a/ogg 等）
            try:
                x, sr = audio_io.decode_with_ffmpeg_bytes(data, ext=src_ext)
            except Exception as e2:
                self._err(f"无法解析该音频：{e}；ffmpeg 解码也失败：{e2}", 400)
                return
        if sr != audio_io.PROJECT_SR:
            x = audio_io.resample_linear(x, sr, audio_io.PROJECT_SR)
        state = project.load()
        fname = f"{project.new_id('tk')}.wav"
        path = os.path.join(project.tracks_dir(), fname)
        audio_io.write_wav(path, x, audio_io.PROJECT_SR, 24)
        if meta["tags"] or meta["cover"]:
            try:
                tags.write(path, meta["tags"], cover=meta["cover"],
                           cover_action="set" if meta["cover"] else "keep")
            except Exception:
                pass
        tr = project.add_track(state, name=((meta["tags"].get("title") or "").strip()[:60] or name),
                               file=fname,
                               duration=audio_io.duration_of(x, audio_io.PROJECT_SR), kind="audio")
        self._json({"ok": True, "track": tr, "state": state})

    def _fx_ir(self, q: dict):
        """给前端 ConvolverNode 用的混响脉冲响应（与导出用的是同一份 IR）。"""
        try:
            size = float((q.get("size") or ["2.2"])[0])
        except (TypeError, ValueError):
            size = 2.2
        try:
            damp = float((q.get("damp") or ["0.45"])[0])
        except (TypeError, ValueError):
            damp = 0.45
        if size != size or damp != damp:
            size, damp = 2.2, 0.45
        sr = audio_io.PROJECT_SR
        ir = fxmod.make_ir(sr, max(0.4, min(6.0, size)), max(0.0, min(1.0, damp)))
        pcm = (np.clip(ir, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm)
        self._send(200, buf.getvalue(), "audio/wav")

    def _patch_track(self, track_id: str, payload: dict):
        state = project.load()
        tr = project.update_track(state, track_id, payload)
        if not tr:
            self._err("轨道不存在", 404)
            return
        self._json({"ok": True, "track": tr, "state": state})

    def _patch_project(self, payload: dict):
        state = project.load()
        if "name" in payload:
            nm = str(payload.get("name") or "").strip()[:60]
            state["name"] = nm or "未命名工程"
        if "bpm" in payload:
            try:
                bpm = float(payload["bpm"])
            except (TypeError, ValueError):
                bpm = float(state.get("bpm") or 96)
            if bpm != bpm:  # NaN
                bpm = 96.0
            state["bpm"] = round(max(40.0, min(220.0, bpm)), 2)
        if isinstance(payload.get("masterFx"), dict):
            project.update_master_fx(state, payload["masterFx"])
        project.save(state)
        self._json({"ok": True, "state": state})

    def _separate(self, payload: dict):
        track_id = payload.get("trackId")
        engine = payload.get("engine", "dsp")
        want = payload.get("stems") or ["vocals", "drums", "bass", "other"]
        state = project.load()
        tr = project.find(state, track_id)
        if not tr:
            self._err("轨道不存在", 404)
            return
        path = os.path.join(project.tracks_dir(), tr["file"])
        x, sr = audio_io.read_wav_file(path)
        t0 = time.time()

        result = None
        used_engine = "dsp"
        warn = None
        if engine == "demucs":
            out_dir = os.path.join(project.data_dir(), "demucs_tmp")
            result = dsp.separate_demucs(path, out_dir, sr)
            if result:
                used_engine = "demucs"
                shutil.rmtree(out_dir, ignore_errors=True)
            else:
                warn = "Demucs 调用失败（可能是显存不足或模型未下载），已自动改用 DSP 分离"
        if result is None:
            result = dsp.separate(x, sr)

        labels = {"vocals": "人声", "drums": "鼓组", "bass": "贝斯", "other": "其他"}
        colors = {"vocals": "#7C5CFF", "drums": "#F472B6", "bass": "#22D3EE", "other": "#34D399"}
        created = []
        for key in ("vocals", "drums", "bass", "other"):
            if key not in want or key not in result:
                continue
            y = result[key]
            fname = f"{project.new_id('sp')}_{key}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), y, sr, 24)
            created.append(project.add_track(
                state, name=f"{tr['name']} · {labels[key]}", file=fname,
                duration=audio_io.duration_of(y, sr), kind=f"stem:{key}",
                color=colors[key], start=tr.get("start", 0.0)))
        # 原曲保留但静音，方便 A/B 对比
        project.update_track(state, tr["id"], {"mute": True})
        self._json({"ok": True, "tracks": created, "state": project.load(),
                    "engine": used_engine, "warning": warn,
                    "elapsed": round(time.time() - t0, 2)})

    def _arrange(self, payload: dict):
        bpm = _fnum(payload.get("bpm"), 96.0, 40.0, 220.0)
        key = str(payload.get("key") or "C")
        scale = str(payload.get("scale") or "major")
        genre = str(payload.get("genre") or "pop")
        bars = _inum(payload.get("bars"), 8, 1, 64)
        progression = str(payload.get("progression") or "I-V-vi-IV")
        parts = payload.get("parts") or {"drums": True, "bass": True, "chords": True, "arp": True}
        if not isinstance(parts, dict):
            parts = {"drums": True, "bass": True, "chords": True, "arp": True}
        parts = {k: bool(v) for k, v in parts.items()}
        start = max(0.0, _fnum(payload.get("start"), 0.0, 0.0, 3600.0))
        humanize = _fnum(payload.get("humanize"), 0.35, 0.0, 1.0)
        use_instruments = bool(payload.get("useInstruments", True))
        chords_inst = str(payload.get("chordsInst") or "auto")
        lead_inst = str(payload.get("leadInst") or "auto")
        pad_inst = str(payload.get("padInst") or "auto")
        bass_inst = str(payload.get("bassInst") or "auto")

        t0 = time.time()
        try:
            res = arranger.arrange(bpm, key, scale, genre, bars, progression, parts,
                                   use_samples=bool(payload.get("useSamples", True)),
                                   humanize=humanize, use_instruments=use_instruments,
                                   chords_inst=chords_inst, lead_inst=lead_inst,
                                   pad_inst=pad_inst, bass_inst=bass_inst)
        except ValueError as e:
            self._err(f"无法生成编曲：{e}", 400)
            return
        state = project.load()
        state["bpm"] = round(bpm, 2)
        names = {"drums": "鼓组", "bass": "贝斯", "chords": "和弦铺底", "arp": "琶音",
                 "pad": "弦乐铺底", "lead": "旋律线"}
        colors = {"drums": "#F472B6", "bass": "#22D3EE", "chords": "#A78BFA",
                  "arp": "#FBBF24", "pad": "#34D399", "lead": "#F87171"}
        created = []
        for name, y in res["tracks"].items():
            fname = f"{project.new_id('ar')}_{name}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), y, audio_io.PROJECT_SR, 24)
            created.append(project.add_track(
                state, name=f"编曲 · {names[name]}", file=fname,
                duration=audio_io.duration_of(y, audio_io.PROJECT_SR),
                kind=f"arrange:{name}", color=colors[name], start=start))
        project.save(state)
        self._json({"ok": True, "tracks": created, "state": project.load(),
                    "meta": {k: res[k] for k in ("bpm", "bars", "genre", "key", "scale",
                                                 "humanize", "instruments")},
                    "elapsed": round(time.time() - t0, 2)})

    # ------------------------------------------------------------ 智能配乐
    def _song_analysis(self, payload: dict):
        """分析一条音轨的 速度/拍位/调性/和弦循环/段落，结果缓存到 data/analysis/。"""
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        t0 = time.time()
        cache_dir = os.path.join(project.data_dir(), "analysis")
        os.makedirs(cache_dir, exist_ok=True)
        cache = os.path.join(cache_dir, f"{tr['id']}.json")
        force = bool(payload.get("force"))
        an = None
        if not force and os.path.isfile(cache):
            try:
                with open(cache, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if abs(float(cached.get("duration", 0)) - audio_io.duration_of(x, sr)) < 0.2 \
                        and cached.get("beatTimes") and cached.get("chordsPerBar"):
                    an = cached
            except Exception:
                an = None
        if an is None:
            try:
                an = an_mod.analyze(x, sr)
            except ValueError as e:
                self._err(f"分析失败：{e}", 400)
                return
            try:
                with open(cache, "w", encoding="utf-8") as f:
                    json.dump(an, f, ensure_ascii=False)
            except Exception:
                pass
        self._json({"ok": True, "trackId": tr["id"], "trackName": tr["name"],
                    "analysis": an, "elapsed": round(time.time() - t0, 2)})

    def _autoscore(self, payload: dict):
        """一键智能配乐：分析原曲 → 生成伴奏轨 → 平铺对齐到整首。"""
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        an = payload.get("analysis")
        if not isinstance(an, dict) or not an.get("bpm"):
            try:
                an = an_mod.analyze(x, sr)
            except ValueError as e:
                self._err(f"分析失败：{e}", 400)
                return
        parts = payload.get("parts")
        if not isinstance(parts, dict):
            parts = {}
        parts = {k: bool(v) for k, v in parts.items() if k in ("drums", "bass", "chords", "arp", "pad", "lead")}
        genre = str(payload.get("genre") or "pop")
        level_db = _fnum(payload.get("levelDb"), -10.0, -30.0, 6.0)
        chorus_db = _fnum(payload.get("chorusDb"), 1.5, -6.0, 6.0)
        fade_out = _fnum(payload.get("fadeOut"), 2.5, 0.2, 10.0)
        humanize = _fnum(payload.get("humanize"), 0.35, 0.0, 1.0)
        timbres = {
            "chords": payload.get("chordsInst") or "auto",
            "lead": payload.get("leadInst") or "auto",
            "pad": payload.get("padInst") or "auto",
            "bass": payload.get("bassInst") or "auto",
        }
        t0 = time.time()
        split = bool(payload.get("split"))
        align = payload.get("align")
        align = True if align is None else bool(align)
        sparse = bool(payload.get("sparse"))
        use_align = bool(align and an.get("beatTimes"))
        colors = {"drums": "#F472B6", "bass": "#60A5FA", "chords": "#C084FC",
                  "arp": "#34D399", "pad": "#FBBF24", "lead": "#F87171"}
        try:
            if use_align:
                # 逐小节对齐版：真实拍点切小节 + 每小节自己的和弦 + 主歌/副歌不同编配
                stems, meta = autoscore_mod.build_stems_aligned(
                    an, genre=genre, parts=parts, level_db=level_db,
                    chorus_db=chorus_db, fade_out=fade_out,
                    humanize=humanize, timbres=timbres, sparse=sparse)
                if not split:
                    mix = np.zeros_like(next(iter(stems.values())))
                    for y in stems.values():
                        mix += y
                    pk = float(np.max(np.abs(mix))) or 1.0
                    if pk > 0.9:
                        mix *= 0.9 / pk
                    stems = {"mix": mix}
            elif split:
                stems, meta = autoscore_mod.build_stems(
                    an, genre=genre, parts=parts, level_db=level_db,
                    chorus_db=chorus_db, fade_out=fade_out,
                    humanize=humanize, timbres=timbres)
            else:
                y, meta = autoscore_mod.build(
                    an, genre=genre, parts=parts, level_db=level_db,
                    chorus_db=chorus_db, fade_out=fade_out,
                    humanize=humanize, timbres=timbres)
                stems = {"mix": y}
        except ValueError as e:
            self._err(f"无法生成配乐：{e}", 400)
            return
        state = project.load()
        state["bpm"] = round(float(meta["bpm"]), 2)
        made = []
        for k, buf in stems.items():
            fname = f"{project.new_id('as')}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), buf, audio_io.PROJECT_SR, 24)
            if k == "mix":
                nm = f"智能配乐 · {tr['name'][:18]}"
                col = "#C084FC"
            else:
                nm = f"配乐·{arranger.PART_LABEL.get(k, k)} · {tr['name'][:10]}"
                col = colors.get(k, "#C084FC")
            made.append(project.add_track(
                state, name=nm, file=fname,
                duration=audio_io.duration_of(buf, audio_io.PROJECT_SR),
                kind="autoscore", color=col, start=float(meta["start"])))
        project.save(state)
        self._json({"ok": True, "track": made[0], "tracks": made,
                    "state": project.load(), "meta": meta,
                    "analysis": an, "elapsed": round(time.time() - t0, 2)})

    # ------------------------------------------------------------ 主旋律配器
    def _vocal_stem(self, tr: dict, x: np.ndarray, sr: int):
        """Demucs 人声轨（按音轨缓存），拿不到就返回 None。旋律从人声里提比从混音里提准得多。"""
        cache = os.path.join(project.data_dir(), "cache", f"voc_{tr['id']}.npy")
        if os.path.isfile(cache):
            try:
                return np.load(cache).astype(np.float32)
            except Exception:
                pass
        out_dir = os.path.join(project.data_dir(), "cache", "demucs")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(project.tracks_dir(), tr["file"])
        try:
            stems = dsp.separate_demucs(path, out_dir, sr)
        except Exception as e:
            print("  Demucs 失败:", e)
            return None
        v = (stems or {}).get("vocals")
        if v is None:
            return None
        v = np.asarray(v, dtype=np.float32)
        if v.ndim > 1:
            v = v.mean(1)
        try:
            np.save(cache, v)
        except Exception:
            pass
        return v

    def _melody(self, payload: dict):
        """主旋律乐器化：把原曲的旋律线提出来，交给指定乐器重新演奏，叠在原曲上。"""
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        t0 = time.time()
        want = payload.get("insts")
        if want is None:
            want = ["flute"]
        if not isinstance(want, list):
            self._err("insts 要是乐器 id 数组", 400)
            return
        if not want:
            self._err("至少选一件乐器", 400)
            return
        insts = []
        for iid in want[:6]:
            iid = str(iid or "").strip()
            if iid and iid not in insts and instruments.get(iid) is not None:
                insts.append(iid)
        if not insts:
            self._err("没有可用的乐器（先装采样库）", 400)
            return
        octave = int(_fnum(payload.get("octave"), 0.0, -2.0, 2.0))
        simplify = _fnum(payload.get("simplify"), 0.35, 0.0, 1.0)
        level_db = _fnum(payload.get("levelDb"), -9.0, -30.0, 6.0)
        source = str(payload.get("source") or "auto")

        # 1) 旋律素材：优先 Demucs 人声轨，其次原混音
        src_label = "原混音"
        mono = None
        if source != "mix" and dsp.demucs_available():
            mono_v = self._vocal_stem(tr, x, sr)
            if mono_v is not None and float(np.max(np.abs(mono_v))) > 1e-4:
                mono = mono_v
                src_label = "Demucs 人声轨"
        if mono is None:
            mono = np.asarray(x, dtype=np.float32)
            mono = mono.mean(1) if mono.ndim > 1 else mono

        # 2) 小节/拍点网格：复用已有分析缓存，避免再跑一次 10 秒
        an = payload.get("analysis") if isinstance(payload.get("analysis"), dict) else None
        if not an or not an.get("beatTimes"):
            an = None
            cache = os.path.join(project.data_dir(), "analysis", f"{tr['id']}.json")
            if os.path.isfile(cache):
                try:
                    with open(cache, encoding="utf-8") as f:
                        an = json.load(f)
                except Exception:
                    an = None
            if not an or not an.get("beatTimes"):
                try:
                    an = an_mod.analyze(x, sr)
                except ValueError as e:
                    self._err(f"分析失败：{e}", 400)
                    return

        # 3) 提旋律（按参数缓存，同一首歌不同 simplify 各一份）
        musical = payload.get("musical")
        musical = True if musical is None else bool(musical)
        sig = (f"{tr['id']}_{'voc' if src_label.startswith('Demucs') else 'mix'}_"
               f"{round(simplify, 2)}_{'mus' if musical else 'raw'}v2")
        note_cache = os.path.join(project.data_dir(), "analysis", f"mel_{sig}.json")
        notes = None
        key_name = scale_name = None
        raw_count = 0
        if os.path.isfile(note_cache):
            try:
                with open(note_cache, encoding="utf-8") as f:
                    blob = json.load(f)
                notes = blob.get("notes")
                key_name, scale_name = blob.get("key"), blob.get("scale")
                raw_count = int(blob.get("rawCount") or 0)
            except Exception:
                notes = None
        t_tune = 0.0
        if not notes:
            ts = time.time()
            tu = tunemod.analyze(mono, sr)
            t_tune = time.time() - ts
            key_name, scale_name = tu.get("key"), tu.get("scale")
            notes = melody_mod.extract(tu, an, simplify=simplify)
            raw_count = len(notes)
            if notes and musical:
                notes = melody_mod.musicalize(notes, an, key=key_name, scale=scale_name)
            try:
                os.makedirs(os.path.dirname(note_cache), exist_ok=True)
                with open(note_cache, "w", encoding="utf-8") as f:
                    json.dump({"notes": notes, "source": src_label, "key": key_name,
                               "scale": scale_name, "rawCount": raw_count}, f, ensure_ascii=False)
            except Exception:
                pass
        if not notes:
            self._err("没提到旋律（这段可能没有稳定音高，试试换人声更清楚的歌）", 400)
            return

        # 4) 多声部渲染：主旋律 + 调内和声声部，各声部用不同乐器（真正的"和声织体"）
        base = 10.0 ** (level_db / 20.0)
        pans = [0.0, -0.30, 0.30, -0.45, 0.45, 0.16]
        layout = str(payload.get("layout") or "third5")
        voices = melody_mod.LAYOUT_VOICES.get(layout) or melody_mod.LAYOUT_VOICES["third5"]
        state = project.load()
        made = []
        cols = ["#F87171", "#FBBF24", "#34D399", "#60A5FA", "#C084FC", "#F472B6"]
        plan = []
        anchor = None
        if layout == "solo":                      # 齐奏：每件乐器演奏同一条旋律
            for iid in insts:
                plan.append((0, "主旋律", 0.0, iid))
        else:
            # 分声部：按"声部目标音高落在哪件乐器音域里"来分配乐器，
            # 二胡最高只到 G4，硬让它拉高音区三度会被推到低一个八度、和声就散了
            m0 = float(np.median([n["midi"] for n in notes]))
            med0 = m0 + float(melody_mod._fit_shift(instruments.get(insts[0]), notes, octave))
            free = list(insts)
            for vi, (steps, vlabel, vdb) in enumerate(voices):
                vv = melody_mod.voice_notes(notes, key_name, scale_name, steps)
                mv = float(np.median([n["midi"] for n in vv])) if vv else m0
                want = med0 + (mv - m0)

                def _cost(iid):
                    inst = instruments.get(iid)
                    lo, hi = (inst.keys if inst else (0, 127))
                    if lo + 2 <= want <= hi - 2:
                        return abs(want - (lo + hi) / 2.0) * 0.01
                    return 100.0 + min(abs(want - lo), abs(want - hi))
                pick = min(free or insts, key=_cost)
                if free:
                    free.remove(pick)
                plan.append((steps, vlabel, vdb, pick))
        # 段落能量包络：主旋律与和声声部也随段落起伏（副歌抬、主歌收），不然只有伴奏在动
        plan_v = melody_mod.energy_plan(an)

        def _env_v(g_lo, g_hi):
            st = plan_v.get("starts") or []
            en = plan_v.get("e") or []
            n = min(len(st), len(en))
            if n < 2:
                return None
            gn = [g_lo + (g_hi - g_lo) * float(en[i]) for i in range(n)]
            return {"starts": st[:n], "gains": gn}

        env_lead = _env_v(0.90, 1.16)
        env_harm = _env_v(0.88, 1.10)

        def _ride(y, pl, lo=0.72, hi=1.30):
            """按小节做力度骑乘：把这条声部的存在感拉回同一水平。
            人编曲时会在副歌把推子推上去，算法这里等价地补偿"音符稀了/音区低了"的段落。"""
            st = pl.get("starts") or []
            if y is None or len(st) < 4:
                return y
            chain = np.asarray(y, dtype=np.float32)
            n = chain.shape[0]
            sr_ = audio_io.PROJECT_SR
            mono = chain.mean(1) if chain.ndim > 1 else chain
            bars = []
            for i in range(len(st)):
                a = max(0, min(int(st[i] * sr_), n))
                b = n if i + 1 >= len(st) else max(0, min(int(st[i + 1] * sr_), n))
                if b - a > 128:
                    bars.append(float(np.sqrt(np.mean(mono[a:b] ** 2)) + 1e-9))
                else:
                    bars.append(0.0)
            good = [v for v in bars if v > 1e-4]
            if len(good) < 3:
                return y
            tgt = float(np.median(good))
            gn = [1.0 if v <= 1e-4 else float(np.clip(tgt / v, lo, hi)) for v in bars]
            for i in range(1, len(gn) - 1):
                gn[i] = (gn[i - 1] + 2.0 * gn[i] + gn[i + 1]) / 4.0
            out = chain.copy()
            for i in range(len(st)):
                a = max(0, min(int(st[i] * sr_), n))
                b = n if i + 1 >= len(st) else max(0, min(int(st[i + 1] * sr_), n))
                if b > a:
                    out[a:b] *= gn[i]
            return out

        for vi, (steps, vlabel, vdb, iid) in enumerate(plan):
            vnotes = melody_mod.voice_notes(notes, key_name, scale_name, steps)
            if not vnotes:
                continue
            # 演奏层：重音层级 / 乐句弧线 / 摇摆 / 句尾气口 / 奏法标注
            perf_mod.apply(vnotes, an, kind="lead" if steps == 0 else "counter")
            g = base * (10.0 ** (vdb / 20.0))
            # 和声声部以主旋律为锚：锚点 = 主旋律绝对音高 + 该声部自身的相对位移，
            # 这样三度下就落在主旋律下方三四度，而不是被乐器音域推到别的八度
            anc = None
            if steps != 0 and anchor is not None:
                m0 = float(np.median([n["midi"] for n in notes]))
                mv = float(np.median([n["midi"] for n in vnotes]))
                anc = anchor + (mv - m0)
            inst_v = instruments.get(iid)
            sh = (float(melody_mod._fit_shift(inst_v, vnotes, octave,
                                              anchor=None if steps == 0 else anc))
                  if inst_v is not None else 0.0)
            y = melody_mod.render(vnotes, iid, octave=octave, level=g,
                                  pan=pans[vi % len(pans)], seed=20261227 + vi,
                                  anchor=None if steps == 0 else anc, shift=sh,
                                  env=env_lead if steps == 0 else env_harm)
            y = _ride(y, plan_v)
            if y is None:
                continue
            if steps == 0 and anchor is None:
                anchor = float(np.median([n["midi"] for n in vnotes])) + sh
            fname = f"{project.new_id('ml')}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), y, audio_io.PROJECT_SR, 24)
            label = arranger.TIMBRE_LABEL.get(iid, iid)
            nm = (f"主旋律·{label}" if steps == 0 else f"和声·{vlabel}·{label}") + f" · {tr['name'][:10]}"
            trn = project.add_track(
                state, name=nm, file=fname,
                duration=audio_io.duration_of(y, audio_io.PROJECT_SR),
                kind="melody", color=cols[vi % len(cols)], start=0.0)
            made.append(trn)
            # 音符当源码存下来：界面上就能逐音改，改完只重渲染受影响的小节
            try:
                midtrack_mod.create(
                    trn, iid, vnotes, kind="melody",
                    tag="主旋律" if steps == 0 else f"和声·{vlabel}",
                    level=g, pan=pans[vi % len(pans)], seed=20261227 + vi, shift=sh,
                    env=env_lead if steps == 0 else env_harm,
                    bar_sec=_fnum(an.get("barSeconds"), 2.0, 0.8, 12.0),
                    total=float(audio_io.duration_of(y, audio_io.PROJECT_SR)),
                    write=False, ref_peak=float(np.max(np.abs(y))),
                    key=key_name, scale=scale_name)
            except Exception:
                traceback.print_exc()
            if len(made) >= 6:
                break
        # 5) 编曲层：低音线 + 和弦垫 + 节奏型（跟原曲鼓点），三层叠起来才是"有人在编曲"
        comp = str(payload.get("comp") or "groove")
        comp_inst = str(payload.get("compInst") or "piano")
        bass_on = payload.get("bass")
        bass_on = True if bass_on is None else bool(bass_on)
        pad_on = payload.get("pad")
        pad_on = True if pad_on is None else bool(pad_on)
        bass_inst = str(payload.get("bassInst") or "bass")
        pad_inst = str(payload.get("padInst") or "organ")
        comp_count = 0
        cnt_count = 0
        plan = melody_mod.energy_plan(an)          # 段落能量表：各层据此进退，才有起伏
        mel_med = int(np.median([n["midi"] for n in notes])) if notes else 60

        def _env(g_lo, g_hi):
            """段落增益曲线：主歌收 (g_lo)、副歌放 (g_hi)，让编曲跟着原曲起伏。"""
            st = plan.get("starts") or []
            en = plan["e"]
            n = min(len(st), len(en))
            if n < 2:
                return None
            gn = [g_lo + (g_hi - g_lo) * float(en[i]) for i in range(n)]
            # 尾奏渐弱：最后 4 小节线性收到 0.35，让编曲自己"收住"，不是突然断
            for k in range(4):
                idx = n - 1 - k
                if idx >= 0:
                    gn[idx] *= (0.35 + 0.15 * k)
            return {"starts": st[:n], "gains": gn}

        def _add_layer(layer_notes, iid, kind, tag, db, color, pan=0.0, seed=90, env=None):
            if not layer_notes or len(made) >= 9:
                return 0
            ci2 = iid if instruments.get(iid) is not None else insts[0]
            perf_mod.apply(layer_notes, an, kind=kind)     # 演奏层（鼓组只做重音）
            inst2 = instruments.get(ci2)
            sh2 = (float(melody_mod._fit_shift(inst2, layer_notes, 0))
                   if inst2 is not None else 0.0)
            lvl = base * (10.0 ** (db / 20.0))
            y2 = melody_mod.render(layer_notes, ci2, octave=0, level=lvl, pan=pan,
                                   seed=20261227 + seed, shift=sh2, env=env)
            if y2 is None:
                return 0
            fname = f"{project.new_id('ml')}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), y2,
                               audio_io.PROJECT_SR, 24)
            lb = arranger.TIMBRE_LABEL.get(ci2, ci2)
            trn = project.add_track(
                state, name=f"{tag}·{lb} · {tr['name'][:10]}", file=fname,
                duration=audio_io.duration_of(y2, audio_io.PROJECT_SR),
                kind=kind, color=color, start=0.0)
            made.append(trn)
            try:
                midtrack_mod.create(
                    trn, ci2, layer_notes, kind=kind, tag=tag, level=lvl, pan=pan,
                    seed=20261227 + seed, shift=sh2, env=env,
                    bar_sec=_fnum(an.get("barSeconds"), 2.0, 0.8, 12.0),
                    total=float(audio_io.duration_of(y2, audio_io.PROJECT_SR)),
                    write=False, ref_peak=float(np.max(np.abs(y2))),
                    key=key_name, scale=scale_name)
            except Exception:
                traceback.print_exc()
            return len(layer_notes)

        if bass_on:
            bnotes = melody_mod.bass_notes(an, key_name, scale_name,
                                           base=max(28, min(43, mel_med - 24)), style="root5",
                                           plan=plan)
            _add_layer(bnotes, bass_inst, "bass", "低音线", -3.5, "#818CF8", 0.0, 91,
                       env=_env(0.72, 1.12))
        if pad_on:
            pnotes = melody_mod.sustain_notes(an, key_name, scale_name,
                                              base=max(48, min(62, mel_med - 12)), plan=plan)
            _add_layer(pnotes, pad_inst, "pad", "和弦垫", -17.0, "#A78BFA", -0.18, 92,
                       env=_env(0.84, 1.06))
        if comp != "none":
            base_pc = max(40, min(64, mel_med - 12))
            cnotes = melody_mod.comp_notes(an, key_name, scale_name, comp, base=base_pc,
                                           plan=plan)
            comp_count = _add_layer(cnotes, comp_inst, "comp",
                                    f"伴奏·{melody_mod.COMP_PATTERNS.get(comp, comp).split('（')[0]}",
                                    -8.0, "#38BDF8", 0.22, 93,
                                    env=_env(0.70, 1.16))
        # 鼓组：编曲的高潮感一大半靠鼓，最后加，最没空余就先让位给旋律层
        dr_on = payload.get("drums")
        dr_on = True if dr_on is None else bool(dr_on)
        dr_count = 0
        if dr_on and instruments.get("drums") is not None and len(made) < 9:
            dnotes = melody_mod.drum_notes(an, plan=plan)
            dr_count = _add_layer(dnotes, "drums", "drums", "鼓组",
                                  -2.0, "#F97316", 0.0, 95, env=_env(0.74, 1.02))
        # 对位副旋律：另一件乐器只在主旋律空隙里接话（人工编曲的"呼应"手法）
        cnt_on = payload.get("counter")
        cnt_on = False if cnt_on is None else bool(cnt_on)
        cnt_inst = str(payload.get("counterInst") or "cello")
        # 写谱引擎：rule = 规则对位（默认）；model = 自训条件 MIDI 生成器写这条线
        writer = str(payload.get("writer") or "rule")
        writer_err = None
        if cnt_on and notes:
            cnotes2 = None
            if writer == "model" and symbolic_mod.available():
                song_dur = float(an.get("duration") or 3600.0)
                try:
                    cnotes2 = symbolic_mod.write_song(
                        an, role="counter", key=key_name, scale=scale_name,
                        base=int(max(50, min(64, mel_med - 7))), span=26,
                        temp=float(payload.get("temp") or 0.92), seed=91)
                    cnotes2 = [n for n in cnotes2 if 0 <= n["t0"] <= song_dur]
                except Exception as exc:  # noqa: BLE001
                    writer_err = f"{type(exc).__name__}: {exc}"
                    cnotes2 = None
            if not cnotes2:
                writer = "rule"
                cnotes2 = melody_mod.counter_notes(notes, an, key_name, scale_name,
                                                   base=int(max(53, min(64, mel_med - 5))), plan=plan)
            cnt_count = _add_layer(cnotes2, cnt_inst, "counter", "对位",
                                   -5.5, "#F472B6", -0.3, 94,
                                   env=_env(0.66, 1.10))
        if not made:
            self._err("渲染失败（乐器采样可能缺失）", 400)
            return        project.save(state)
        self._json({"ok": True, "track": made[0], "tracks": made,
                    "state": project.load(),
                    "meta": {"insts": insts, "notes": len(notes), "source": src_label,
                             "octave": octave, "simplify": simplify, "levelDb": level_db,
                             "musical": musical, "key": key_name, "scale": scale_name,
                             "rawNotes": raw_count, "layout": layout,
                             "voices": [v[1] for v in voices][:len(made)],
                             "comp": comp, "compInst": comp_inst if comp != "none" else None,
                             "compNotes": comp_count,
                             "bass": bool(bass_on), "pad": bool(pad_on),
                             "bassInst": bass_inst if bass_on else None,
                             "padInst": pad_inst if pad_on else None,
                             "counter": bool(cnt_on), "counterInst": cnt_inst if cnt_on else None,
                             "counterNotes": cnt_count, "writer": writer, "writerErr": writer_err,
                             "drums": bool(dr_on) and dr_count > 0, "drumNotes": dr_count,
                             "plan": {"bars": len(plan["e"]),
                                      "chorusBars": sum(1 for x in plan["level"] if x == "B"),
                                      "fills": sum(1 for x in plan["end"] if x) - 1,
                                      "introBars": sum(1 for x in plan["intro"] if x),
                                      "outroBars": sum(1 for x in plan["outro"] if x)},
                             "noteFirst": notes[0]["t0"] if notes else 0,
                             "noteLast": notes[-1]["t1"] if notes else 0},
                    "elapsed": round(time.time() - t0, 2), "tuneSec": round(t_tune, 1)})

    # ------------------------------------------------------------ MIDI 级编辑
    def _midi_get(self, q: dict):
        tid = (q.get("trackId") or [""])[0]
        state = project.load()
        tr = project.find(state, tid or "")
        if not tr:
            self._err("轨道不存在", 404)
            return
        rec = midtrack_mod.load(tr["id"])
        inst_info = None
        if rec:
            inst = instruments.get(rec.get("inst") or "")
            inst_info = inst.info() if inst else None
            # 打开编辑器就在后台把分块渲染补齐：拖动时只改一两块，响应是几十毫秒级
            threading.Thread(target=midtrack_mod.prewarm, args=(rec,), daemon=True).start()
        self._json({"ok": True, "track": tr, "midi": rec, "inst": inst_info,
                    "editable": rec is not None,
                    "undo": midtrack_mod.can_undo(tr["id"]),
                    "redo": midtrack_mod.can_redo(tr["id"])})

    def _midi_rebuild(self, payload: dict):
        """从这条轨自己的音频里解析出音符，当可编辑的"示意谱"。"""
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        t0 = time.time()
        kind = str(tr.get("kind") or "audio")
        if kind == "drums":
            self._err("鼓组轨不解析旋律音符（一件鼓一条，硬解析出来是乱的），"
                      "要改鼓请重新生成鼓组", 400)
            return
        mono = x.mean(1) if x.ndim > 1 else np.asarray(x, dtype=np.float32)
        an = None
        cache = os.path.join(project.data_dir(), "analysis", f"{tr['id']}.json")
        if os.path.isfile(cache):
            try:
                with open(cache, encoding="utf-8") as f:
                    an = json.load(f)
            except Exception:
                an = None
        if not an or not an.get("beatTimes"):
            try:
                an = an_mod.analyze(x, sr)
            except ValueError as e:
                self._err(f"分析失败：{e}", 400)
                return
        simplify = _fnum(payload.get("simplify"), 0.5, 0.0, 1.0)
        tu = tunemod.analyze(mono, sr)
        notes = melody_mod.extract(tu, an, simplify=simplify)
        if not notes:
            self._err("这段音频里没提到稳定音高（纯和弦/噪声轨解析不出来）", 400)
            return
        notes = melody_mod.musicalize(notes, an, key=tu.get("key"), scale=tu.get("scale"))
        role = {"bass": "bass", "pad": "pad", "comp": "comp",
                "counter": "counter"}.get(kind, "lead")
        perf_mod.apply(notes, an, kind=role)
        want = str(payload.get("inst") or "")
        default_inst = {"bass": "bass", "pad": "organ", "comp": "piano"}.get(kind, "flute")
        iid = want if instruments.get(want) is not None else default_inst
        if instruments.get(iid) is None:
            avail = [k for k in instruments.list_all() if k.get("id")]
            iid = avail[0]["id"] if avail else ""
        if not iid:
            self._err("没有可用的乐器采样库", 400)
            return
        rec = midtrack_mod.load(tr["id"]) or {}
        old_inst = rec.get("inst")
        rec = midtrack_mod.create(
            tr, iid, notes, kind=kind, tag="解析谱", level=1.0,
            pan=float(tr.get("pan") or 0.0), seed=77, shift=0.0, env=None,
            bar_sec=_fnum(an.get("barSeconds"), 2.0, 0.8, 12.0),
            total=float(tr.get("duration") or 0.0), write=False,
            key=tu.get("key"), scale=tu.get("scale"))
        self._json({"ok": True, "midi": rec, "track": tr,
                    "meta": {"notes": len(rec["notes"]), "key": tu.get("key"),
                             "scale": tu.get("scale"), "inst": iid,
                             "instBefore": old_inst,
                             "wroteAudio": False},
                    "elapsed": round(time.time() - t0, 2)})

    def _midi_write(self, payload: dict, mode: str):
        state = project.load()
        tr = project.find(state, str(payload.get("trackId") or ""))
        if not tr:
            self._err("轨道不存在", 404)
            return
        rec = midtrack_mod.load(tr["id"])
        if rec is None:
            self._err("这条轨还没有音符源：先点「解析音符」把音频读成音符", 400)
            return
        t0 = time.time()
        try:
            if mode == "render":
                dirty, msg = None, "整轨重渲染"
            elif mode == "undo":
                rec, dirty, msg = midtrack_mod.undo(rec)
            elif mode == "redo":
                rec, dirty, msg = midtrack_mod.redo(rec)
            elif mode == "edit":
                rec, dirty = midtrack_mod.patch_notes(
                    rec, payload.get("notes") or [], payload.get("delete") or [],
                    payload.get("add") or [])
                msg = f"音符 {len(rec['notes'])} 个"
            else:
                if not str(payload.get("op") or "").strip():
                    self._err("缺少算子名 op", 400)
                    return
                rec, dirty, msg = midtrack_mod.op(rec, payload)
            res = midtrack_mod.write_track(rec, dirty=dirty,
                                           force=(mode == "render"))
        except ValueError as e:
            self._err(str(e), 400)
            return
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._err(f"重渲染失败：{e}", 500)
            return
        self._json({"ok": True, "midi": rec, "msg": msg, "state": project.load(),
                    "undo": midtrack_mod.can_undo(tr["id"]),
                    "redo": midtrack_mod.can_redo(tr["id"]),
                    "render": {"blocks": res["blocks"], "peak": round(res["peak"], 3),
                               "partial": bool(res.get("partial")),
                               "duration": round(res["duration"], 3),
                               "elapsed": round(time.time() - t0, 2)}})

    def _midi_smf(self, q: dict):
        tid = (q.get("trackId") or [""])[0]
        rec = midtrack_mod.load(tid)
        if rec is None:
            self._err("这条轨没有音符源", 404)
            return
        data = midtrack_mod.to_smf(rec, rec.get("tag") or "StemLab")
        # 头必须是 latin-1 能编码的 ASCII：中文名放 filename*（RFC 5987），
        # 否则 send_header 会抛 UnicodeEncodeError，客户端收到 500 半截响应
        cn = re.sub(r"[^\w\-]+", "_", str(rec.get("tag") or "")).strip("_") or "stemlab"
        ascii_name = (cn.encode("ascii", "ignore").decode() or "stemlab")[:40] + ".mid"
        disp = (f"attachment; filename=\"{ascii_name}\"; "
                f"filename*=UTF-8''{quote(cn + '.mid')}")
        self._send(200, data, "audio/midi", {"Content-Disposition": disp})

    # ------------------------------------------------------------ 乐谱
    def _score_ctx(self, tid: str):
        """乐谱素材从哪来：优先这条轨自己的音符源，其次它对音频做过的主旋律提取缓存。
        分析缓存用来给小节/和弦/段落与速度，不在这里跑重量级提取。"""
        state = project.load()
        if not (tid or "").strip():
            return None, "缺少 trackId", 400
        tr = project.find(state, tid or "")
        if not tr:
            return None, "轨道不存在", 404
        rec = midtrack_mod.load(tr["id"])
        notes, src = [], ""
        if rec and rec.get("notes"):
            notes, src = rec["notes"], "midi"
        else:
            best = ""
            for p in sorted(glob.glob(os.path.join(project.data_dir(), "analysis", f"mel_{tr['id']}_*.json"))):
                if not best or ("musv2" in p and "musv2" not in best):
                    best = p
            if best:
                try:
                    with open(best, encoding="utf-8") as f:
                        d = json.load(f)
                    notes = [{"id": f"m{i:04d}", **n} for i, n in enumerate(d.get("notes") or [])
                             if isinstance(n, dict)]
                    src = "melody"
                except Exception:
                    notes = []
        if not notes:
            return None, ("这条轨还没有音符源：先点「解析音符」把它的音频读成音符，再来排乐谱"), 400
        an = {}
        cands = [tr["id"]] + [t["id"] for t in state.get("tracks") or []]
        for cid in cands:
            p = os.path.join(project.data_dir(), "analysis", f"{cid}.json")
            if not os.path.isfile(p):
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    got = json.load(f)
            except Exception:
                continue
            if got.get("barSeconds"):
                an = got
                break
        if not an.get("barSeconds"):
            an["barSeconds"] = float((rec or {}).get("barSec") or 2.0)
        if not an.get("key") and rec:
            an["key"] = rec.get("key")
            an["scale"] = rec.get("scale")
        return (tr, notes, an, src, rec), None, 0

    def _score(self, q):
        tid = (q.get("trackId") or [""])[0]
        ctx, err, code = self._score_ctx(tid)
        if ctx is None:
            self._err(err, code)
            return
        tr, notes, an, src, rec = ctx
        grid = int(_fnum((q.get("grid") or ["16"])[0], 16, 4, 64))
        grid = min((4, 8, 16, 32, 64), key=lambda g: abs(g - grid))
        clef = (q.get("clef") or ["auto"])[0]
        clef = clef if clef in ("treble", "bass") else "auto"
        ch = (q.get("chords") or ["1"])[0] not in ("0", "false", "")
        se = (q.get("sections") or ["1"])[0] not in ("0", "false", "")
        theme = (q.get("theme") or ["dark"])[0]
        try:
            t0 = time.time()
            res = score_mod.build(tr, notes, an, grid=grid, clef=clef,
                                  chords=ch, sections=se, theme=theme)
        except ValueError as e:
            self._err(str(e), 400)
            return
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._err(f"排谱失败：{e}", 500)
            return
        meta = res["meta"]
        meta.update({"source": src, "inst": (rec or {}).get("inst"),
                     "editable": bool(rec and rec.get("notes")),
                     "elapsed": round(time.time() - t0, 3)})
        self._json({"ok": True, "track": tr, "meta": meta, "svg": res["svg"],
                    "measures": res["measures"]})

    def _score_xml(self, q):
        tid = (q.get("trackId") or [""])[0]
        ctx, err, code = self._score_ctx(tid)
        if ctx is None:
            self._err(err, code)
            return
        tr, notes, an, src, rec = ctx
        grid = int(_fnum((q.get("grid") or ["16"])[0], 16, 4, 64))
        try:
            data = score_mod.musicxml(tr, notes, an, grid=grid).encode("utf-8")
        except ValueError as e:
            self._err(str(e), 400)
            return
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._err(f"导出 MusicXML 失败：{e}", 500)
            return
        cn = re.sub(r"[^\w\-]+", "_", str(tr.get("name") or "")).strip("_") or "stemlab"
        ascii_name = (cn.encode("ascii", "ignore").decode() or "stemlab")[:40] + ".musicxml"
        disp = (f"attachment; filename=\"{ascii_name}\"; "
                f"filename*=UTF-8''{quote(cn + '.musicxml')}")
        self._send(200, data, "application/vnd.recordare.musicxml+xml", {"Content-Disposition": disp})

    def _mix_auto(self, payload: dict):
        try:
            res = mixauto_mod.auto_mix(payload)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._err(f"智能混音失败：{e}", 500)
            return
        if not res.get("ok"):
            self._err(res.get("error") or "智能混音失败", 400)
            return
        self._json({"ok": True, "tracks": res["tracks"], "applied": res["applied"],
                    "state": res.get("state") or project.load()})

    # ------------------------------------------------------------ 修音 / 和声
    def _track_audio(self, track_id: str):
        state = project.load()
        tr = project.find(state, track_id or "")
        if not tr:
            return None, None, None
        path = os.path.join(project.tracks_dir(), tr["file"])
        if not os.path.isfile(path):
            return None, None, None
        x, sr = audio_io.read_wav_file(path)
        return tr, x, sr

    def _analyze(self, q: dict):
        """音高分析：返回 20 ms 一格的半音曲线 + 音符段，供界面画曲线。"""
        tid = (q.get("trackId") or [""])[0]
        tr, x, sr = self._track_audio(tid)
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        t0 = time.time()
        an = tunemod.analyze(x, sr)
        step = 4  # 12000/4 = 20 ms 一格
        curve = []
        for v in an["midi"][::step]:
            curve.append(None if not np.isfinite(v) else round(float(v), 3))
        notes = [{"t0": n["t0"], "t1": n["t1"], "midi": round(float(n["midi"]), 2)}
                 for n in an["notes"]][:5000]
        self._json({
            "ok": True,
            "analysis": {
                "duration": round(an["duration"], 3),
                "step": round(step * tunemod.HOP / sr, 4),
                "curve": curve,
                "notes": notes,
                "key": an["key"],
                "scale": an["scale"],
                "voiced": round(float(np.mean(an["f0"] > 0)) * 100.0, 1) if an["f0"].size else 0.0,
            },
            "elapsed": round(time.time() - t0, 2),
        })

    def _tune(self, payload: dict):
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        key = str(payload.get("key") or "auto")
        scale = str(payload.get("scale") or "major")
        try:
            strength = float(payload.get("strength", 1.0))
            speed = float(payload.get("speed", 25.0))
            max_cents = float(payload.get("maxCents", 100.0))
        except (TypeError, ValueError):
            strength, speed, max_cents = 1.0, 25.0, 100.0
        strength = max(0.0, min(1.5, strength))
        speed = max(5.0, min(150.0, speed))
        max_cents = max(20.0, min(300.0, max_cents))

        t0 = time.time()
        y, info = tunemod.tune(x, sr, key=key, scale=scale, strength=strength,
                               speed_ms=speed, max_cents=max_cents,
                               key_auto=(key in ("", "auto")))
        if not np.all(np.isfinite(y)):
            self._err("修音结果异常（含 NaN），已放弃写入", 500)
            return
        fname = f"{project.new_id('tn')}.wav"
        audio_io.write_wav(os.path.join(project.tracks_dir(), fname), y, sr, 24)
        state = project.load()
        new = project.add_track(
            state, name=f"{tr['name']} · 修音", file=fname,
            duration=audio_io.duration_of(y, sr), kind="tuned",
            color="#FBBF24", start=float(tr.get("start", 0.0)))
        self._json({"ok": True, "track": new, "state": project.load(),
                    "info": info, "elapsed": round(time.time() - t0, 1)})

    def _harmony(self, payload: dict):
        tr, x, sr = self._track_audio(payload.get("trackId"))
        if tr is None:
            self._err("轨道不存在或文件缺失", 404)
            return
        key = str(payload.get("key") or "auto")
        scale = str(payload.get("scale") or "major")
        detune = _fnum(payload.get("detuneCents"), 7.0, 0.0, 40.0)
        delay = _fnum(payload.get("delayMs"), 14.0, 0.0, 80.0)
        raw = payload.get("voices") or []
        voices = []
        for v in raw:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "")
            if vid not in tunemod.HARMONY_PRESETS:
                continue
            voices.append({
                "id": vid,
                "gain": _fnum(v.get("gain", 0.6), 0.6, 0.0, 1.5),
                "pan": _fnum(v.get("pan", 0.0), 0.0, -1.0, 1.0),
                "detune": _fnum(v.get("detune"), detune, 0.0, 40.0),
                "delay_ms": _fnum(v.get("delay", v.get("delay_ms")), delay, 0.0, 80.0),
            })
        if not voices:
            self._err("至少选一个和声声部", 400)
            return

        t0 = time.time()
        outs, info = tunemod.harmony(x, sr, key=key, scale=scale, voices=voices,
                                     key_auto=(key in ("", "auto")),
                                     detune_cents=detune, delay_ms=delay)
        if not outs:
            self._err("没有检测到可用的音高（这条轨可能不是人声）", 400)
            return
        colors = ["#22D3EE", "#F472B6", "#A78BFA", "#34D399"]
        state = project.load()
        created = []
        for i, h in enumerate(outs):
            fname = f"{project.new_id('hm')}.wav"
            audio_io.write_wav(os.path.join(project.tracks_dir(), fname), h["audio"], sr, 24)
            t = project.add_track(
                state, name=f"{tr['name']} · 和声{h['name']}", file=fname,
                duration=audio_io.duration_of(h["audio"], sr),
                kind=f"harmony:{h['id']}", color=colors[i % len(colors)],
                start=float(tr.get("start", 0.0)), gain=float(h["gain"]))
            project.update_track(state, t["id"], {"pan": float(h["pan"])})
            created.append(t)
        self._json({"ok": True, "tracks": created, "state": project.load(),
                    "info": {**info, "detune": detune, "delay": delay},
                    "elapsed": round(time.time() - t0, 1)})

    def _collect(self, payload: dict) -> list[dict]:
        state = project.load()
        raw_over = payload.get("tracks") or []
        overrides = {o["id"]: o for o in raw_over
                     if isinstance(o, dict) and "id" in o}
        out = []
        for tr in state["tracks"]:
            o = overrides.get(tr["id"], {})
            out.append({
                "path": os.path.join(project.tracks_dir(), tr["file"]),
                "duration": tr.get("duration", 0.0),
                "start": _fnum(o.get("start", tr.get("start", 0.0)), 0.0, 0.0, 3600.0),
                "gain": _fnum(o.get("gain", tr.get("gain", 1.0)), 1.0, 0.0, 4.0),
                "pan": _fnum(o.get("pan", tr.get("pan", 0.0)), 0.0, -1.0, 1.0),
                "mute": bool(o.get("mute", tr.get("mute", False))),
                "solo": bool(o.get("solo", tr.get("solo", False))),
                "name": tr.get("name", "track"),
                "fx": tr.get("fx"),
            })
        return out

    def _export(self, payload: dict):
        tracks = self._collect(payload)
        if not tracks:
            self._err("还没有音轨，无法导出")
            return
        name = payload.get("filename") or f"mixdown_{time.strftime('%m%d_%H%M%S')}"
        fmt = payload.get("format", "wav")
        try:
            master = float(payload.get("masterGain", 1.0))
        except (TypeError, ValueError):
            master = 1.0
        if master != master:
            master = 1.0
        master = max(0.0, min(2.0, master))
        res = mixer.export_mix(tracks, project.exports_dir(), name, fmt, master,
                               payload.get("masterFx"), payload.get("end"),
                               payload.get("loud"), payload.get("trim"))
        # 导出即带资料：把「文件资料」面板里当前填的标题/艺术家/封面写进文件
        tag_info = None
        tag_meta = payload.get("tag")
        if isinstance(tag_meta, dict) and tag_meta.get("on"):
            fields = {k: str(v) for k, v in (tag_meta.get("fields") or {}).items() if v}
            cover = None
            cpath = (tag_meta.get("cover") or "").strip()
            if cpath and os.path.isfile(cpath):
                try:
                    with open(cpath, "rb") as f:
                        cover = f.read()
                except OSError:
                    cover = None
            tag_info = {"written": [], "error": None}
            for p in [res.get("wav"), res.get("mp3")]:
                if not p:
                    continue
                r = tags.write(p, fields, cover, "set" if cover else "keep")
                if r.get("ok"):
                    tag_info["written"].append(os.path.basename(p))
                elif not tag_info["error"]:
                    tag_info["error"] = r.get("error")
        # 导出留痕：写「用哪个工具导出」的软标识（不可听、不动音频；平台/标签工具可查）
        stamped = []
        if payload.get("stamp") is not False:
            for p in [res.get("wav"), res.get("mp3")]:
                if not p:
                    continue
                r = tags.stamp(p)
                stamped.append({"file": os.path.basename(p), **r})
        res["stamp"] = stamped
        prov = hooks.export_provenance(self, res, payload)
        if prov:
            res["provenance"] = prov
        self._json({"ok": True, "result": res, "dir": project.exports_dir(), "tag": tag_info,
                    "url": "/exports/" + os.path.basename(res["wav"]),
                    "mp3_url": ("/exports/" + os.path.basename(res["mp3"])) if res.get("mp3") else None})

    def _preview(self, payload: dict):
        """试听：把当前设置（响度 / 裁剪 / 结尾）真的处理一遍，落两份文件供 A/B 对比。

        和导出走同一套 engine 调用，所以"试听听到的"就是"导出得到的"。
        """
        tracks = self._collect(payload)
        if not tracks:
            self._err("还没有音轨，无法试听")
            return
        master = _fnum(payload.get("masterGain", 1.0), 1.0, 0.0, 2.0)
        t0 = time.time()
        mix = mixer.build_mix(tracks, master_gain=master, master_fx=payload.get("masterFx"))
        out_dir = project.previews_dir()
        os.makedirs(out_dir, exist_ok=True)
        # 原声：只过母带，不做结尾/响度/裁剪
        src = audio_io.PROJECT_SR
        before_path = os.path.join(out_dir, "preview_before.wav")
        y = mix
        trim_info = {"applied": False}
        trim_spec = payload.get("trim")
        if isinstance(trim_spec, dict) and trim_spec.get("on"):
            y, trim_info = release_mod.trim_edges(
                y, src, head=_fnum(trim_spec.get("head", 1.5), 1.5),
                tail=_fnum(trim_spec.get("tail", 0.5), 0.5))
        loud_info = {"applied": False}
        loud_spec = payload.get("loud")
        if isinstance(loud_spec, dict) and loud_spec.get("on"):
            y, loud_info = release_mod.make_loud(y, src, loud_spec)
        y, end_info = release_mod.make_end(y, src, payload.get("end") or {"on": True, "auto": True, "tail": 0.3})
        after_path = os.path.join(out_dir, "preview_after.wav")
        before_rep = release_mod.analyze(mix, src)
        after_rep = release_mod.analyze(y, src)
        with _PREVIEW_LOCK:            # 连点两次渲染时不至于两份文件互相踩
            audio_io.write_wav(before_path, mix, src, 24)
            audio_io.write_wav(after_path, y, src, 24)
            stamp = int(time.time() * 1000)
        self._json({
            "ok": True,
            "before_url": "/preview/preview_before.wav?v=" + str(stamp),
            "after_url": "/preview/preview_after.wav?v=" + str(stamp),
            "before": {"duration": before_rep.get("duration"), "lufs": before_rep.get("lufs"),
                       "true_peak_db": before_rep.get("true_peak_db"),
                       "abrupt": (before_rep.get("end") or {}).get("abrupt"),
                       "tail_curve": before_rep.get("tail_curve")},
            "after": {"duration": after_rep.get("duration"), "lufs": after_rep.get("lufs"),
                      "true_peak_db": after_rep.get("true_peak_db"),
                      "abrupt": (after_rep.get("end") or {}).get("abrupt"),
                      "tail_curve": after_rep.get("tail_curve")},
            "end": end_info, "loud": loud_info, "trim": trim_info,
            "elapsed": round(time.time() - t0, 1),
        })

    def _release_check(self, payload: dict):
        """发行前检查：渲染一遍当前混音，给出结尾截断 / 峰值 / 响度等指标与淡出建议。"""
        tracks = self._collect(payload)
        if not tracks:
            self._err("还没有音轨，无法检查")
            return
        try:
            master = float(payload.get("masterGain", 1.0))
        except (TypeError, ValueError):
            master = 1.0
        if master != master:
            master = 1.0
        master = max(0.0, min(2.0, master))
        t0 = time.time()
        mix = mixer.build_mix(tracks, master_gain=master, master_fx=payload.get("masterFx"))
        info = release_mod.analyze(mix, audio_io.PROJECT_SR)
        info["elapsed"] = round(time.time() - t0, 1)
        info["tracks"] = len(tracks)
        self._json({"ok": True, "report": info})

    def _process_faded_file(self, path: str, end_spec: dict | None, fmt: str = "wav",
                            trim_spec: dict | None = None, suffix: str = "_已淡出",
                            out_dir: str | None = None) -> dict:
        """处理单个成品文件：裁空白（可选）→ 补淡出 → 落盘。给单文件接口和批量任务共用。"""
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as f:
            data = f.read()
        try:
            x, sr = audio_io.read_wav_bytes(data)
        except Exception:
            x, sr = audio_io.decode_with_ffmpeg_bytes(data, ext=ext.lstrip("."))
        if sr != audio_io.PROJECT_SR:
            x = audio_io.resample_linear(x, sr, audio_io.PROJECT_SR)
            sr = audio_io.PROJECT_SR
        before = release_mod.analyze(x, sr)
        trim_info = {"applied": False}
        if trim_spec and trim_spec.get("on"):
            x, trim_info = release_mod.trim_edges(
                x, sr, head=float(trim_spec.get("head", 1.5) or 0.0),
                tail=float(trim_spec.get("tail", 0.5) or 0.0))
        out, end_info = release_mod.make_end(x, sr, end_spec or {
            "on": True, "auto": True, "tail": 0.3})
        after = release_mod.analyze(out, sr)
        base = os.path.splitext(os.path.basename(path))[0]
        safe = "".join(c for c in f"{base}{suffix}" if c not in r'\/:*?"<>|').strip() or "faded"
        out_dir = out_dir or project.exports_dir()
        os.makedirs(out_dir, exist_ok=True)
        wav_path = os.path.join(out_dir, f"{safe}.wav")
        audio_io.write_wav(wav_path, out, sr, 24)
        mp3_name = None
        if fmt == "mp3":
            mp3_path = os.path.join(out_dir, f"{safe}.mp3")
            if mixer.export_mp3(wav_path, mp3_path):
                mp3_name = os.path.basename(mp3_path)
        return {"file": wav_path, "mp3": mp3_name, "end": end_info, "trim": trim_info,
                "before": before, "after": after, "source": path}

    def _fade_file(self, payload: dict):
        """给“已经导出 / 已经从别处拿到”的成品文件补淡出，直接生成可上传的新文件。

        平台拒收时最省事的补救：不用回工程重导，贴路径就行。
        """
        path = (payload.get("path") or "").strip('" ')
        if not path:
            self._err("请填要处理的音频文件路径")
            return
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            self._err(f"文件不存在：{path}", 404)
            return
        try:
            r = self._process_faded_file(path, payload.get("end"),
                                         str(payload.get("format") or "wav"),
                                         payload.get("trim"))
        except Exception as e:
            self._err(f"读不了这个文件（WAV 解析和 ffmpeg 解码都失败）：{e}", 400)
            return
        wav_path = r["file"]
        self._json({"ok": True, "dir": os.path.dirname(wav_path), "file": wav_path,
                    "mp3": r["mp3"],
                    "url": "/exports/" + os.path.basename(wav_path),
                    "mp3_url": ("/exports/" + r["mp3"]) if r["mp3"] else None,
                    "end": r["end"], "trim": r["trim"],
                    "before": r["before"], "after": r["after"],
                    "source": r["source"]})

    # ------------------------------------------------------------ 批量处理成品（后台任务）
    def _fade_folder(self, payload: dict):
        """给一个文件夹里的成品批量补淡出。只加淡出 / 裁空白，不动音量。"""
        folder = (payload.get("dir") or "").strip('" ')
        if not folder or not os.path.isdir(folder):
            self._err(f"文件夹不存在：{folder}", 404)
            return
        exts = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".aif", ".aiff"}
        recursive = bool(payload.get("recursive"))
        files = []
        if recursive:
            for root, _dirs, names in os.walk(folder):
                for n in names:
                    if os.path.splitext(n)[1].lower() in exts:
                        files.append(os.path.join(root, n))
        else:
            for n in os.listdir(folder):
                p = os.path.join(folder, n)
                if os.path.isfile(p) and os.path.splitext(n)[1].lower() in exts:
                    files.append(p)
        files.sort()
        if not files:
            self._err("这个文件夹里没有可处理的音频文件", 400)
            return
        fmt = str(payload.get("format") or "wav")
        end_spec = payload.get("end") or {"on": True, "auto": True, "tail": 0.3}
        trim_spec = payload.get("trim") or {"on": False}
        out_dir = os.path.join(folder, "_已淡出")
        jid = project.new_id("job")
        job = {"id": jid, "total": len(files), "done": 0, "current": "", "errors": [],
               "files": [], "out_dir": out_dir, "state": "running"}
        with JOBS_LOCK:
            JOBS[jid] = job
            for k in list(JOBS)[:-20]:          # 只留最近的任务记录
                JOBS.pop(k, None)

        def worker():
            for p in files:
                job["current"] = os.path.basename(p)
                try:
                    r = self._process_faded_file(p, end_spec, fmt, trim_spec,
                                                 suffix="_已淡出", out_dir=out_dir)
                    job["files"].append({"source": p, "file": r["file"],
                                         "fade_out": (r["end"] or {}).get("fade_out"),
                                         "cut": (r["trim"] or {}).get("applied", False)})
                except Exception as e:          # 单个文件失败不影响整批
                    job["errors"].append(f"{os.path.basename(p)}：{e}")
                job["done"] += 1
            job["state"] = "done"
            job["current"] = ""

        threading.Thread(target=worker, daemon=True).start()
        self._json({"ok": True, "job": jid, "total": len(files), "out_dir": out_dir})

    def _job_status(self, q: dict):
        jid = (q.get("id") or [""])[0]
        with JOBS_LOCK:
            job = JOBS.get(jid)
            snap = dict(job) if job else None
        if not snap:
            self._err("任务不存在或已过期", 404)
            return
        snap["files"] = snap["files"][-50:]
        self._json({"ok": True, "job": snap})

    def _export_stems(self, payload: dict):
        tracks = self._collect(payload)
        if not tracks:
            self._err("还没有音轨，无法导出")
            return
        try:
            master = float(payload.get("masterGain", 1.0))
        except (TypeError, ValueError):
            master = 1.0
        if master != master:
            master = 1.0
        master = max(0.0, min(2.0, master))
        any_solo = any(t["solo"] for t in tracks)
        stamp = time.strftime("%m%d_%H%M%S")
        out_dir = os.path.join(project.exports_dir(), f"stems_{stamp}")
        os.makedirs(out_dir, exist_ok=True)
        written = []
        do_stamp = payload.get("stamp") is not False
        state = project.load()
        mfx = payload.get("masterFx") or state.get("master_fx")
        for i, t in enumerate(tracks, 1):
            if t["mute"] or (any_solo and not t["solo"]):
                continue
            if not os.path.isfile(t["path"]):
                continue
            y = mixer.export_stem(t, audio_io.PROJECT_SR, mfx)
            y = y * master
            safe = "".join(c for c in t["name"] if c not in r'\/:*?"<>|').strip()[:40] or f"track{i}"
            p = os.path.join(out_dir, f"{i:02d}_{safe}.wav")
            audio_io.write_wav(p, y, audio_io.PROJECT_SR, 24)
            if do_stamp:
                tags.stamp(p)
            written.append(p)
        if not written:
            self._err("没有可导出的轨道（全部静音或文件缺失）")
            return
        prov = hooks.export_provenance(self, {"files": written}, payload)
        self._json({"ok": True, "dir": out_dir, "files": written, "provenance": prov})

    def _open_folder(self, payload: dict):
        target = os.path.normpath(payload.get("path") or project.exports_dir())
        root = os.path.normpath(project.data_dir())
        try:
            inside = os.path.commonpath([target, root]) == root
        except ValueError:
            inside = False
        # 批量处理成品时输出在用户自己的文件夹里（如 D:\Download\备份\_已淡出），
        # 只有显式带 external=true 且确实是已存在的目录才放行；默认仍限工程目录。
        external = bool(payload.get("external"))
        if not inside and not (external and os.path.isdir(target)):
            self._err("只允许打开工程目录内的文件夹", 403)
            return
        if not os.path.isdir(target):
            self._err("目录不存在", 404)
            return
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            self._json({"ok": True})
        except Exception as e:
            self._err(f"打开失败：{e}")

    # ------------------------------------------------------------ 文件资料（标签 / 封面）
    def _tag_path(self, q: dict) -> str | None:
        """取前端传来的文件路径：既接受 path= 绝对路径，也接受 trackId=（工程音轨）。"""
        p = (q.get("path") or [""])[0].strip()
        if not p:
            tid = (q.get("trackId") or [""])[0].strip()
            if tid:
                tr = project.find(project.load(), tid)
                if tr:
                    p = os.path.join(project.tracks_dir(), tr["file"])
        if not p:
            return None
        return os.path.normpath(os.path.abspath(p))

    def _tag_read(self, q: dict):
        path = self._tag_path(q)
        if not path:
            self._err("缺少 path 或 trackId")
            return
        self._json({"ok": True, "info": tags.read(path),
                    "mutagen": tags.has_mutagen()})

    def _tag_cover(self, q: dict):
        path = self._tag_path(q)
        got = tags.read_cover_raw(path) if path else None
        if not got:
            self._err("没有封面", 404)
            return
        self._send(200, got[0], got[1])

    def _tag_list(self, q: dict):
        """列文件：source=project（工程音轨）或 dir=（扫目录）。带每个文件的关键标签。"""
        src = (q.get("source") or ["project"])[0]
        files: list[str] = []
        names: dict[str, str] = {}
        ids: dict[str, str] = {}
        base = None
        truncated = False
        if src == "project":
            for tr in project.load()["tracks"]:
                p = os.path.join(project.tracks_dir(), tr["file"])
                files.append(p)
                names[p] = tr["name"]
                ids[p] = tr["id"]
        else:
            d = os.path.normpath(os.path.abspath((q.get("dir") or [""])[0].strip() or project.data_dir()))
            rec = (q.get("recursive") or ["1"])[0] not in ("0", "false", "")
            sc = tags.scan(d, recursive=rec)
            if not sc.get("ok"):
                self._err(sc.get("error") or "扫描失败")
                return
            files = sc["files"]
            base = d
            truncated = bool(sc.get("truncated"))
        items = []
        for f in files:
            info = tags.read(f)
            items.append({
                "path": f, "name": info["name"], "ok": info["ok"], "error": info["error"],
                "trackName": names.get(f), "trackId": ids.get(f),
                "tags": info["tags"], "cover": info["cover"], "tech": info["tech"],
            })
        self._json({"ok": True, "source": src, "dir": base, "truncated": truncated,
                    "files": items, "mutagen": tags.has_mutagen()})

    def _tag_write(self, payload: dict):
        """批量写入：只写前端给出的字段；封面支持 keep / set(base64) / remove。"""
        if not tags.has_mutagen():
            self._err("没有安装 mutagen，无法写入资料（python -m pip install mutagen）")
            return
        paths = payload.get("paths") or []
        if isinstance(payload.get("path"), str):
            paths = [payload["path"]]
        paths = [os.path.normpath(os.path.abspath(str(p))) for p in paths if str(p).strip()]
        if not paths:
            self._err("没有指定文件")
            return
        raw_tags = payload.get("tags") or {}
        clean_tags = {k: str(v) for k, v in raw_tags.items()
                      if k in tags.FIELD_LABEL and v is not None} if isinstance(raw_tags, dict) else {}
        action = str(payload.get("coverAction") or "keep")
        cover = None
        if action == "set":
            data = (payload.get("cover") or "")
            try:
                cover = base64.b64decode(data, validate=True) if data else None
            except Exception:
                self._err("封面数据不是合法的 base64")
                return
            if not cover:
                self._err("封面数据为空")
                return
        results = []
        for p in paths:
            r = tags.write(p, clean_tags, cover=cover, cover_action=action)
            r["path"] = p
            r["name"] = os.path.basename(p)
            if r.get("ok"):
                r["info"] = tags.read(p)
            results.append(r)
        bad = [r for r in results if not r.get("ok")]
        self._json({"ok": not bad, "written": len(results) - len(bad),
                    "failed": len(bad), "results": results,
                    "error": bad[0]["error"] if bad else None})

    # ------------------------------------------------------------ ACE-Step 外挂
    def _ace_config(self, payload: dict):
        cfg = ace.save_config(payload or {})
        info = ace.probe(cfg)
        self._json({"ok": True, "config": {k: cfg[k] for k in
                                           ("base", "model", "inference_steps", "audio_format")},
                    "has_key": bool(cfg.get("api_key")),
                    "reachable": info["reachable"], "models": info["models"],
                    "error": info["error"]})

    def _ace_test(self, payload: dict):
        patch = {k: v for k, v in (payload or {}).items() if k in ace.DEFAULT}
        cfg = ace.load_config()
        cfg.update(patch)
        info = ace.probe(cfg)
        self._json({"ok": True, "reachable": info["reachable"],
                    "models": info["models"], "error": info["error"],
                    "base": info["base"]})

    def _ace_generate(self, payload: dict):
        prompt = (payload.get("prompt") or "").strip()
        if not prompt:
            self._err("请先写一句提示词（风格、乐器、情绪）", 400)
            return
        try:
            duration = float(payload.get("duration") or 30)
        except (TypeError, ValueError):
            duration = 30.0
        bpm = payload.get("bpm")
        try:
            bpm = int(bpm) if bpm else None
        except (TypeError, ValueError):
            bpm = None
        res = ace.probe()
        if not res["reachable"]:
            self._err(f"连不上 ACE-Step 服务（{res['base']}）：{res['error'] or '请先在设置里填服务地址'}", 502)
            return
        try:
            job = ace.submit(prompt, lyrics=payload.get("lyrics") or "",
                             duration=duration, bpm=bpm,
                             key_scale=payload.get("keyScale") or "",
                             time_signature=payload.get("timeSignature") or "",
                             steps=payload.get("steps"), model=payload.get("model"))
        except Exception as e:  # noqa: BLE001
            self._err(f"提交任务失败：{e}", 502)
            return
        self._json({"ok": True, "taskId": job["task_id"],
                    "queuePosition": job.get("queue_position")})

    def _ace_status(self, payload: dict):
        task_id = (payload.get("taskId") or "").strip()
        if not task_id:
            self._err("缺少 taskId", 400)
            return
        try:
            st = ace.query(task_id)
        except Exception as e:  # noqa: BLE001
            self._err(f"查询失败：{e}", 502)
            return
        if not st["files"]:
            self._json({"ok": True, "done": False, "status": st["status"],
                        "label": st["label"], "progress": st["progress"]})
            return

        src = st["files"][0]
        fname = f"{project.new_id('ai')}.wav"
        dst = os.path.join(project.tracks_dir(), fname)
        try:
            ace.fetch_audio(src, dst)
            x, sr = audio_io.read_wav_file(dst)
        except Exception as e:  # noqa: BLE001
            self._err(f"取回音频失败：{e}", 502)
            return
        if sr != audio_io.PROJECT_SR:
            x = audio_io.resample_linear(x, sr, audio_io.PROJECT_SR)
            audio_io.write_wav(dst, x, audio_io.PROJECT_SR, 24)
        state = project.load()
        name = (payload.get("name") or "AI 生成").strip()[:40] or "AI 生成"
        tr = project.add_track(state, name=name, file=fname,
                               duration=audio_io.duration_of(x, audio_io.PROJECT_SR),
                               kind="ai", color="#34D399", start=float(payload.get("start") or 0.0))
        self._json({"ok": True, "done": True, "status": st["status"],
                    "track": tr, "state": project.load(), "source": src})


def gc_orphan_audio(min_age: float = 3600.0) -> int:
    """清掉 data\\tracks 里已经不被工程引用的音频（超过 1 小时的旧残留）。

    只删工程没引用的文件，且必须足够旧 —— 避免把正在写入/刚生成的轨误删。
    """
    try:
        state = project.load()
        used = {t.get("file") for t in state.get("tracks", [])}
        now = time.time()
        n = 0
        for f in os.listdir(project.tracks_dir()):
            if not f.lower().endswith((".wav", ".mp3", ".flac")):
                continue
            if f in used:
                continue
            p = os.path.join(project.tracks_dir(), f)
            try:
                if now - os.path.getmtime(p) < min_age:
                    continue
                os.remove(p)
                n += 1
            except OSError:
                pass
        return n
    except Exception:
        return 0


def main():
    project.ensure_dirs()
    hooks.bootstrap()
    n_orphan = gc_orphan_audio()
    srv = ThreadingHTTPServer((HOST, PORT), Api)
    srv.daemon_threads = True
    url = f"http://{HOST}:{PORT}/"
    print("=" * 58)
    print("  StemLab · 多轨编曲工作台")
    print(f"  地址: {url}")
    print(f"  工程目录: {BASE}")
    for _line in hooks.extra_banner():
        print(_line)
    if n_orphan:
        print(f"  已清理 {n_orphan} 个无主音频文件（data\\tracks 里工程没引用的旧文件）")
    print(f"  分轨引擎: DSP（本机）{' + Demucs' if dsp.demucs_available() else ''}")
    print("  " + hooks.STOP_HINT)
    print("=" * 58)
    if hooks.AUTO_OPEN:
        threading.Timer(0.9, lambda: None if os.environ.get("STEMLAB_NO_BROWSER") else webbrowser.open(url)).start()

    def _warm():
        # 后台先把乐器 sfz 解析一遍：10 个库首次解析要几秒，别让第一个页面白等
        try:
            _caps_slow()
            instruments.list_all()
        except Exception:
            pass
    threading.Thread(target=_warm, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()









