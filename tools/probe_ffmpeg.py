"""验证"分轨器自带 ffmpeg"这件事：flac / mp3 / m4a(aac) / ogg 直接原样上传，服务端自己解码。"""
import json
import os
import subprocess
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8770"
FF = r"D:\StemLab\bin\ffmpeg.exe"
SRC = r"D:\StemLab\data\tracks\tk_79d428405d.wav"
TMP = os.path.join(os.environ["TEMP"], "stemlab_ffprobe")
os.makedirs(TMP, exist_ok=True)

FORMATS = {
    "flac": ["-t", "12", "-c:a", "flac"],
    "mp3": ["-t", "12", "-c:a", "libmp3lame", "-b:a", "192k"],
    "m4a": ["-t", "12", "-c:a", "aac", "-b:a", "192k"],
    "ogg": ["-t", "12", "-c:a", "libvorbis"],
}


def make(ext, args):
    out = os.path.join(TMP, f"probe.{ext}")
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-i", SRC] + args + [out]
    subprocess.run(cmd, check=True, capture_output=True)
    return out


def post_track(path):
    with open(path, "rb") as f:
        body = f.read()
    q = urllib.parse.urlencode({"name": os.path.basename(path)})
    req = urllib.request.Request(BASE + "/api/tracks?" + q, data=body, method="POST",
                                 headers={"Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode())


def delete(tid):
    req = urllib.request.Request(BASE + "/api/tracks/" + tid, method="DELETE")
    urllib.request.urlopen(req, timeout=60).read()


caps = json.load(urllib.request.urlopen(BASE + "/api/caps"))["caps"] if False else json.load(
    urllib.request.urlopen(BASE + "/api/caps"))
print("caps.ffmpeg =", caps.get("ffmpeg"), "来源 =", caps.get("ffmpeg_source"))
print("caps.ffmpeg_path =", caps.get("ffmpeg_path"))

ok = 0
for ext, args in FORMATS.items():
    p = make(ext, args)
    r = post_track(p)
    t = r.get("track") or {}
    good = bool(t.get("id")) and t.get("duration", 0) > 11
    print(f"{'PASS' if good else 'FAIL'}  {ext:4} 上传 -> 轨道 {t.get('name')} 时长 {round(t.get('duration',0),2)}s")
    if t.get("id"):
        delete(t["id"])
        ok += good
print(f"\n{ok}/{len(FORMATS)} 格式由内置 ffmpeg 解码成功")
