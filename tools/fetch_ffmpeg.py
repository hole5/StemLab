"""把 ffmpeg 装进工程自带的 bin\\ 目录（装一次，之后整个文件夹拷到哪里都能解码）。

用法：
    python tools\\fetch_ffmpeg.py            # 下载 Windows 静态版（约 60-90 MB，解压出 ffmpeg.exe）
    python tools\\fetch_ffmpeg.py --pip      # 不改工程目录，改用 pip 包（约 30 MB，装在 site-packages）

为什么要有这一步：浏览器解不了的格式（flac / m4a / wma / aiff / ape）需要服务端解码。
工程默认不依赖任何外部软件，所以这里把 ffmpeg 拉到 bin\\ 里当内部组件用。

只用标准库 urllib，不额外装包。下载失败会自动退回 pip 方案。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(BASE, "bin")
sys.path.insert(0, BASE)

IS_WIN = os.name == "nt"
EXE = "ffmpeg.exe" if IS_WIN else "ffmpeg"

# BtbN 的 Windows 静态构建：单文件、带 libmp3lame / aac / flac / opus，够用了
WIN_URLS = [
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
]
LINUX_URLS = [
    "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def already() -> bool:
    target = os.path.join(BIN, EXE)
    if os.path.isfile(target):
        log(f"已经装好了：{target}")
        return True
    return False


def download(url: str, dst: str) -> None:
    log(f"下载 {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "StemLab/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                pct = done * 100 // total
                print(f"\r  {done/1048576:6.1f} / {total/1048576:.1f} MB  {pct:3d}%", end="", flush=True)
        print()


def extract(archive: str, workdir: str) -> str:
    """从压缩包里揪出 ffmpeg 可执行文件，返回解出来的路径。"""
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if info.filename.endswith(("/" + EXE, EXE)):
                    z.extract(info, workdir)
                    return os.path.join(workdir, info.filename)
    else:
        with tarfile.open(archive) as t:
            for m in t.getmembers():
                if m.name.endswith(("/" + EXE, EXE)) and m.isfile():
                    t.extract(m, workdir)
                    return os.path.join(workdir, m.name)
    raise RuntimeError("压缩包里没找到 ffmpeg 可执行文件")


def install_bundled() -> bool:
    urls = WIN_URLS if IS_WIN else LINUX_URLS
    os.makedirs(BIN, exist_ok=True)
    target = os.path.join(BIN, EXE)
    for url in urls:
        tmpdir = tempfile.mkdtemp(prefix="stemlab_ff_")
        try:
            archive = os.path.join(tmpdir, "ff" + (".zip" if url.endswith(".zip") else ".tar.xz"))
            download(url, archive)
            found = extract(archive, tmpdir)
            shutil.copy2(found, target)
            if not IS_WIN:
                os.chmod(target, 0o755)
            log(f"已安装：{target}（{os.path.getsize(target)/1048576:.1f} MB）")
            return True
        except Exception as e:
            log(f"  这个源不行：{e}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return False


def install_pip() -> bool:
    log("改用 pip 安装 imageio-ffmpeg（二进制随包，不改工程目录）")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "imageio-ffmpeg"])
        return True
    except Exception as e:
        log(f"pip 安装失败：{e}")
        return False


def verify() -> None:
    from engine import audio_io

    audio_io._FF_CACHE.clear()
    path, srcc = audio_io.ffmpeg_source()
    if not path:
        log("装完还是没找到 ffmpeg，请把 ffmpeg.exe 手动放进 bin\\ 目录")
        return
    try:
        out = subprocess.run([path, "-hide_banner", "-version"], capture_output=True,
                             text=True, timeout=30, errors="ignore").stdout.splitlines()
        ver = out[0] if out else "?"
    except Exception as e:
        ver = f"调用失败：{e}"
    enc = audio_io.mp3_encoder(path) or "无 libmp3lame"
    log(f"可用 ffmpeg：{path}")
    log(f"  来源：{srcc}")
    log(f"  版本：{ver}")
    log(f"  MP3 编码器：{enc}")


def main() -> int:
    args = set(sys.argv[1:])
    if already() and "--force" not in args:
        verify()
        return 0
    if "--pip" in args:
        ok = install_pip()
    else:
        ok = install_bundled() or install_pip()
    verify()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
