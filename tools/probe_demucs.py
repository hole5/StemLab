"""Demucs 真跑一次的通路验证（导入 10 秒片段 → demucs 分轨 → 查结果 → 清理）。"""
import json
import time
import urllib.request
import urllib.parse

BASE = "http://127.0.0.1:8770"


def post(path, payload, raw=None, ctype="application/json"):
    data = raw if raw is not None else json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data, method="POST",
                                 headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=1800) as r:
        return json.loads(r.read().decode())


def delete(path):
    req = urllib.request.Request(BASE + path, method="DELETE")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


with open(r"D:\StemLab\data\_probe_demucs.wav", "rb") as f:
    body = f.read()
q = urllib.parse.urlencode({"name": "demucs探测.wav"})
r = post("/api/tracks?" + q, None, raw=body, ctype="application/octet-stream")
tid = r["track"]["id"]
print("导入 OK", tid)

t0 = time.time()
r = post("/api/separate", {"trackId": tid, "engine": "demucs"})
print(f"分轨耗时 {time.time() - t0:.1f}s  引擎={r.get('engine')}  警告={r.get('warning')}")
for t in r.get("tracks", []):
    print("   ", t["name"], t["file"], round(t.get("duration", 0), 2), "s")

ids = [t["id"] for t in r.get("tracks", [])] + [tid]
for i in ids:
    delete("/api/tracks/" + i)
print("已清理测试轨道", len(ids))
