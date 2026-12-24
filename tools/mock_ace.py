"""假的 ACE-Step 服务：只为本地联调 StemLab 的「AI 生成」面板，不产生任何真实生成。

接口和真服务一致：/health、/v1/models、/release_task、/query_result、/v1/audio
第一次查状态返回"生成中"，第二次就返回一段真音频（用 StemLab 自己的编曲器合成）。

用法：
    python tools\\mock_ace.py            # 监听 127.0.0.1:8101
然后在 StemLab 的「AI 生成」里把服务地址改成 http://127.0.0.1:8101 测试连通与导入链路。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from engine import arranger, audio_io  # noqa: E402

PORT = int(os.environ.get("MOCK_ACE_PORT", "8101"))
OUT = os.path.join(BASE, "data", "_mockace")
JOBS: dict[str, dict] = {}


def make_audio(bpm: int = 100, seconds: float = 12.0) -> str:
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, "mock_gen.wav")
    bars = max(1, int(round(seconds / (4 * 60.0 / bpm))))
    res = arranger.arrange(bpm, "C", "major", "pop", bars, "I-V-vi-IV",
                           {"drums": True, "bass": True, "chords": True, "arp": True})
    mix = sum(res["tracks"].values())
    audio_io.write_wav(path, mix, audio_io.PROJECT_SR, 24)
    return path


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 安静点
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/health":
            self._json({"status": "ok", "mock": True})
        elif u.path == "/v1/models":
            self._json({"data": [{"id": "acestep-v15-turbo"}, {"id": "mock"}]})
        elif u.path == "/v1/audio":
            p = (q.get("path") or [""])[0]
            if not os.path.isfile(p):
                self._json({"error": "not found"}, 404)
                return
            with open(p, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "unknown"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else "{}"
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {}
        u = urllib.parse.urlparse(self.path)
        if u.path == "/release_task":
            tid = f"mock-{int(time.time() * 1000)}"
            JOBS[tid] = {"polls": 0, "prompt": body.get("prompt", ""),
                         "duration": body.get("audio_duration") or 12.0}
            self._json({"data": {"task_id": tid, "status": "queued", "queue_position": 1}})
        elif u.path == "/query_result":
            ids = body.get("task_id_list") or "[]"
            if isinstance(ids, str):
                try:
                    ids = json.loads(ids)
                except ValueError:
                    ids = []
            out = []
            for tid in ids:
                job = JOBS.get(tid)
                if not job:
                    out.append({"task_id": tid, "result": "[]", "status": 0})
                    continue
                job["polls"] += 1
                if job["polls"] < 2:
                    out.append({"task_id": tid, "result": "[]", "status": 1,
                                "progress_text": "正在生成（mock 第 1 次查询）"})
                else:
                    path = make_audio(seconds=float(job["duration"] or 12.0))
                    item = [{"file": path, "status": 2, "create_time": int(time.time())}]
                    out.append({"task_id": tid, "result": json.dumps(item, ensure_ascii=False),
                                "status": 2, "progress_text": "完成"})
            self._json({"data": out})
        else:
            self._json({"error": "unknown"}, 404)


if __name__ == "__main__":
    print(f"mock ACE-Step 服务: http://127.0.0.1:{PORT}/  （Ctrl+C 停止）")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
