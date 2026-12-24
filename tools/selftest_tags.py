"""标签引擎自检：对 mp3 / flac / m4a / wav / ogg 各跑一遍 读→写→再读（含封面与清空）。

用法：python tools\\selftest_tags.py
"""
import os
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from engine import audio_io, tags  # noqa: E402

FF = audio_io.find_ffmpeg()
TMP = tempfile.mkdtemp(prefix="stemlab_tags_")
SRC = os.path.join(BASE, "data", "tracks", "tk_79d428405d.wav")

# 一张 8x8 的 PNG 当封面
COVER = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000008000000080806000000"
    "c40fbe8b0000000d4944415478da63fcffff3f0300050001a5f64540"
    "0000000049454e44ae426082"
)

FAIL = []


def check(label, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + f"  {label}" + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        FAIL.append(label)


def make(ext, args):
    out = os.path.join(TMP, f"sample.{ext}")
    src = SRC if os.path.isfile(SRC) else os.path.join(TMP, "silence.wav")
    if not os.path.isfile(SRC):
        audio_io.write_wav(src, [[0.1, 0.1]] * 24000 and __import__("numpy").zeros((48000, 2), "float32"), 48000)
    subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-t", "1"]
                   + args + [out], check=True, capture_output=True)
    return out


def main():
    if not FF:
        print("没有 ffmpeg，无法生成测试文件")
        return 1
    if not tags.has_mutagen():
        print("没有 mutagen：python -m pip install mutagen")
        return 1

    cases = [
        ("mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
        ("flac", ["-c:a", "flac"]),
        ("m4a", ["-c:a", "aac", "-b:a", "160k"]),
        ("wav", ["-c:a", "pcm_s16le"]),
        ("ogg", ["-c:a", "libvorbis"]),
    ]

    want = {
        "title": "借我一夜", "artist": "余烧", "album": "爱上你这伴事",
        "albumartist": "余烧", "composer": "余烧", "year": "20261223",
        "track": "3/12", "disc": "1/1", "genre": "Rock & Roll", "comment": "made with suno",
    }

    for ext, args in cases:
        print(f"== {ext} ==")
        p = make(ext, args)
        before = tags.read(p)
        check(f"{ext} 能被读取", before["ok"], before.get("error"))
        check(f"{ext} 识别格式", bool(before["tech"]["format"]), before["tech"])
        r = tags.write(p, want, cover=COVER, cover_action="set")
        check(f"{ext} 写入成功", r["ok"], r)
        after = tags.read(p)
        same = all(after["tags"][k] == v for k, v in want.items())
        diff = {k: (after["tags"][k], v) for k, v in want.items() if after["tags"][k] != v}
        check(f"{ext} 10 个字段回读一致", same, diff)
        check(f"{ext} 封面写入并可预览", bool(after["cover"]) and after["cover"]["size"] == len(COVER),
              after.get("cover"))
        if after["cover"]:
            got = tags.read_cover_raw(p)
            check(f"{ext} 封面字节完整", bool(got) and got[0] == COVER)
        # 只改一个字段，其它字段不能被清掉
        tags.write(p, {"genre": "Pop"})
        keep = tags.read(p)
        check(f"{ext} 局部写不误伤其它字段",
              keep["tags"]["genre"] == "Pop" and keep["tags"]["title"] == want["title"]
              and bool(keep["cover"]), {k: keep["tags"][k] for k in ("genre", "title")})
        # 清空一个字段
        tags.write(p, {"comment": ""})
        check(f"{ext} 清空注释生效", tags.read(p)["tags"]["comment"] == "")
        # 删封面
        tags.write(p, {}, cover_action="remove")
        check(f"{ext} 删封面生效", tags.read(p)["cover"] is None)

    print("\n== 目录扫描 ==")
    sc = tags.scan(TMP)
    check("扫描到 5 个文件", sc["ok"] and len(sc["files"]) >= 5, sc.get("files"))

    print("\n结果：" + ("全部通过 ✔" if not FAIL else f"{len(FAIL)} 项失败"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
