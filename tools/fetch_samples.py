"""下载一套免费鼓组采样（tidalcycles/Dirt-Samples，MIT 仓库，样本来自 freesound 社区）。

用法：
    python tools\\fetch_samples.py            # 下载默认精选集到 samples\\kit-dirt
    python tools\\fetch_samples.py --list     # 只看会下载哪些文件

说明：
  * 只下载精选的 ~40 个小文件（约 8 MB），不是整套 2270 个。
  * 目录映射：bd→kick, sn→snare, hc→hat, ho→ohat, cp+realclaps→clap, perc→perc,
              bass→bass, pad→pad, arpy→pluck。
  * 商用发行请换成自己有授权的采样，这批只适合本地创作使用。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "samples", "kit-dirt")
API = "https://api.github.com/repos/tidalcycles/Dirt-Samples/git/trees/master?recursive=1"
RAW = "https://raw.githubusercontent.com/tidalcycles/Dirt-Samples/master/"

# 每类取多少个、从哪些仓库目录取
PLAN = {
    "kick": [("bd", 5), ("909", 0)],
    "snare": [("sn", 5)],
    "hat": [("hc", 5)],
    "ohat": [("ho", 4)],
    "clap": [("cp", 2), ("realclaps", 3)],
    "perc": [("perc", 4)],
    "bass": [("bass", 3)],
    "pad": [("pad", 3)],
    "pluck": [("arpy", 4)],
}


def tree() -> list[dict]:
    req = urllib.request.Request(API, headers={"User-Agent": "StemLab/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["tree"]


def build_plan(nodes: list[dict]) -> list[tuple[str, str]]:
    files = [n["path"] for n in nodes
             if n.get("type") == "blob" and n["path"].lower().endswith((".wav", ".flac"))]
    out: list[tuple[str, str]] = []
    for kind, dirs in PLAN.items():
        for d, n in dirs:
            if n <= 0:
                continue
            picked = sorted(p for p in files if p.startswith(d + "/"))[:n]
            out += [(kind, p) for p in picked]
    return out


def fetch(url: str, dst: str, tries: int = 4) -> bool:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "StemLab/1.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                data = r.read()
            if len(data) < 200:
                raise IOError("too small")
            tmp = dst + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dst)
            return True
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                print(f"    ! 失败 {url.split('/')[-1]}: {e}")
            time.sleep(1.5 * (i + 1))
    return False


def main() -> int:
    only_list = "--list" in sys.argv
    print("读取仓库清单…")
    nodes = tree()
    plan = build_plan(nodes)
    print(f"计划下载 {len(plan)} 个文件")
    if only_list:
        for kind, p in plan:
            print(f"  {kind:6s} {p}")
        return 0

    ok = 0
    for kind, path in plan:
        d = os.path.join(OUT, kind)
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, os.path.basename(path))
        if os.path.exists(dst):
            ok += 1
            continue
        print(f"  {kind:6s} <- {path}")
        if fetch(RAW + urllib.parse.quote(path), dst):
            ok += 1

    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _, fs in os.walk(OUT) for f in fs if f.endswith((".wav", ".flac")))
    print(f"\n完成：{ok}/{len(plan)} 个文件，共 {total / 1024 / 1024:.1f} MB → {OUT}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
