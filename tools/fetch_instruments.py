"""下载真实乐器多层采样库（CC0 / Public Domain），装进 samples\\ 供编曲使用。

用法：
    python tools\\fetch_instruments.py            :: 装全部（约 360 MB 下载）
    python tools\\fetch_instruments.py piano      :: 只装某一个
    python tools\\fetch_instruments.py --list     :: 只看有哪些

每个库落地成：samples\\<id>\\<sfz + 采样目录> + CREDITS.txt

- FLAC 会转成 24bit WAV（运行时不依赖 soundfile / libFLAC，只用 numpy）
- sfz 里的 .flac 引用会同步改写成 .wav
- 已存在的库默认跳过（--force 重装）

需要的额外依赖只在"下载这一步"用到：soundfile（读 FLAC）。跑的时候：
    python -m pip install soundfile
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "samples")

LIBS = [
    {
        "id": "piano",
        "repo": "sfzinstruments/SplendidGrandPiano",
        "sfz": "Splendid Grand Piano.sfz",
        "license": "Public Domain（AKAI 采样，kinwie 转 SFZ）",
        "why": "多层力度的原声三角钢琴，用于和弦铺底与钢琴声部",
    },
    {
        "id": "bass",
        "repo": "sfzinstruments/karoryfer.swagbass",
        "sfz": "swagbass_clean.sfz",
        "license": "CC0-1.0（Karoryfer Samples）",
        "why": "真实电贝斯，5 路 round-robin + 多力度层",
    },
    {
        "id": "guitar",
        "repo": "sfzinstruments/karoryfer.emilyguitar",
        "sfz": "emily_clean.sfz",
        "license": "CC0-1.0（Karoryfer Samples）",
        "why": "真实电吉他（clean），用于琶音与分解和弦",
    },
    {
        "id": "drums",
        "repo": "sfzinstruments/virtuosity_drums",
        "sfz": "kit.sfz",
        "license": "CC0-1.0（Versilian Studios / Sam Gossner，Virtuosity Drums）",
        "why": "真实原声套鼓（Overhead 立体声麦），最多 16 层力度 + 4 路轮换",
        "sparse": True,
    },
    # ---- 第二批：把音色铺开（电钢 / 风琴 / 弦乐 / 马林巴 / 长笛）
    {
        "id": "epiano",
        "repo": "sfzinstruments/GregSullivan.E-Pianos",
        "sfz": "Wurlitzer EP200/Wurlitzer EP200.sfz",
        "license": "CC0-1.0（Greg Sullivan）",
        "why": "Wurlitzer EP200 电钢琴（另带 CP80、Hohner Pianet T），流行 / Lo-fi 和弦首选",
    },
    {
        "id": "rhodes",
        "repo": "sfzinstruments/jlearman.jRhodes3c",
        "sfz": "jRhodes3c-looped-flac-sfz/_jRhodes-both-looped.sfz",
        "license": "CC0-1.0（Jeff Learman，1977 Rhodes Mark I）",
        "why": "1977 Rhodes 电钢琴，带 loop 的短样本，铺底与琶音都合适",
    },
    {
        "id": "organ",
        "repo": "sfzinstruments/OrgueEglise",
        "sfz": "Orgue Eglise Full.sfz",
        "license": "CC0-1.0（Greg Sullivan）",
        "why": "教堂管风琴全音栓，持续音铺底（靠 loop 点延长）",
    },
    {
        "id": "cello",
        "repo": "sfzinstruments/karoryfer-bigcat.cello",
        "sfz": "Programs/01- Bowed (velocity layer).sfz",
        "license": "CC0-1.0（Karoryfer Samples × Bigcat Instruments）",
        "why": "真大提琴（弓奏多层力度 + 拨奏），做弦乐铺底与低音线条",
    },
    {
        "id": "marimba",
        "repo": "sfzinstruments/Terkelsen.Marimba",
        "sfz": "Terkelsen's Marimba.sfz",
        "license": "CC0-1.0（Anders Terkelsen）",
        "why": "真马林巴，琶音与点缀音色，自带柔和衰减",
    },
    {
        "id": "flute",
        "repo": "sfzinstruments/Ixox.Flute",
        "sfz": "Ixox Flute.sfz",
        "license": "CC0-1.0（Xavier Hosxe，Ixox）",
        "why": "长笛，用来在中高频加一条旋律线",
    },
    # ---- 第三批：配音 / 配乐常用（萨克斯 / 二胡 / 大号 / 钢鼓）
    {
        "id": "sax",
        "repo": "sfzinstruments/karoryfer.bear-sax",
        "sfz": "Programs/2-solo-poly.sfz",
        "license": "CC0-1.0（Karoryfer Samples，Bear Sax）",
        "why": "萨克斯独奏（单音/双音两套），爵士、都市、悬疑配乐的主旋律音色",
    },
    {
        "id": "erhu",
        "repo": "sfzinstruments/aliexpress-erhu",
        "sfz": "Programs/02-erhu_long.sfz",
        "license": "CC0-1.0（sfzinstruments 社区）",
        "why": "二胡长音（另有短音/顿弓/靠指板音色），国风与悲情段落的旋律",
    },
    {
        "id": "tuba",
        "repo": "sfzinstruments/karoryfer.war-tuba",
        "sfz": "Programs/2-solo-poly.sfz",
        "license": "CC0-1.0（Karoryfer Samples，War Tuba）",
        "why": "大号（Sousaphone），低沉铜管，做紧张/气势段落的低音线条",
    },
    {
        "id": "steeldrum",
        "repo": "sfzinstruments/jlearman.SteelDrum",
        "sfz": "jSteelDrum.sfz",
        "license": "Unlicense / CC0（Jeff Learman）",
        "why": "钢鼓（C 调中音），明亮的热带/轻快点缀音色",
    },
    {
        "id": "cithara",
        "repo": "sfzinstruments/cithara-barbarica",
        "sfz": "Programs/02-cithara_barbarica_finger.sfz",
        "license": "CC0-1.0（Karoryfer Samples，Cithara Barbarica）",
        "why": "中世纪十弦里拉琴（金属弦，手指拨），异域/古风/悬疑场景的拨弦色彩",
    },
    {
        "id": "ganjo",
        "repo": "sfzinstruments/ganjo",
        "sfz": "ganjo.sfz",
        "license": "CC0-1.0（itsclipping）",
        "why": "六弦班卓琴（banjo/guitjo），民谣、乡村、西部片的颗粒拨弦",
    },
    {
        "id": "squidpipes",
        "repo": "sfzinstruments/karoryfer.squidpipes",
        "sfz": "Programs/01-squidpipes.sfz",
        "license": "CC0-1.0（Karoryfer Samples，Squidpipes）",
        "why": "风笛（带持续低音 drone），凯尔特/战歌/异教氛围的独奏管乐",
    },
]

# 套鼓只装这几件、这几支麦（整库 1.4 GB 有 7 支麦，Overhead 一支就够编曲用）
DRUMS_REPO = "sfzinstruments/virtuosity_drums"
DRUMS_MIC = "oh"
DRUMS_PIECES = [
    # (映射文件, 部件名, GM 键位)
    ("kick_snon_map", "kick", 36),
    ("snare_center_map", "snare", 38),
    ("snare_rimshot_map", "snare_rim", 40),
    ("ltom_center_map", "ltom", 41),
    ("hh_closed_map", "hh_closed", 42),
    ("hh_pedal_map", "hh_pedal", 44),
    ("hh_open_map", "hh_open", 46),
    ("htom_center_map", "htom", 48),
    ("crash_crash_map", "crash", 49),
    ("ride_ride_map", "ride", 51),
]

# Overhead 麦拾到的电平差很大（oh 里军鼓比底鼓响 20 dB 以上），
# 装的时候按"每件鼓最响那一层的峰值"把各件拉到统一目标，层与层之间的落差原样保留。
DRUMS_TARGET = {
    "kick": 0.95, "snare": 0.90, "snare_rim": 0.75, "ltom": 0.85, "htom": 0.85,
    "hh_closed": 0.62, "hh_pedal": 0.55, "hh_open": 0.66, "crash": 0.60, "ride": 0.55,
}

UA = {"User-Agent": "StemLab/1.0 (local instrument fetcher)"}


def _human(n: float) -> str:
    return f"{n / 1048576:.1f} MB"


def download(repo: str, dst_dir: str) -> None:
    """下 zip 解到 dst_dir。默认分支 master / main 都试；
    直接落盘（不打进内存），这样日志里能看到进度、中途断了也不至于全白下。"""
    last_err: Exception | None = None
    zpath = os.path.join(tempfile.gettempdir(), f"stemlab_dl_{repo.split('/')[-1]}.zip")
    for branch in ("master", "main"):
        url = f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}"
        print(f"    下载 {repo}@{branch} …", flush=True)
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=180) as r, open(zpath, "wb") as fh:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        if total and got % (8 << 20) < (1 << 20):
                            print(f"    {_human(got)} / {_human(total)}  {got * 100 // total:3d}%",
                                  flush=True)
                print(f"    已下载 {_human(os.path.getsize(zpath))}", flush=True)
                with zipfile.ZipFile(zpath) as z:
                    z.extractall(dst_dir)
                os.remove(zpath)
                return
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    last_err = e
                    break
                last_err = e
                print(f"    HTTP {e.code}，重试 {attempt + 1}/3 …", flush=True)
            except Exception as e:
                last_err = e
                print(f"    {type(e).__name__}: {e}；重试 {attempt + 1}/3 …", flush=True)
            time.sleep(2)
    if os.path.isfile(zpath):
        try:
            os.remove(zpath)
        except OSError:
            pass
    raise SystemExit(f"下载失败：{repo} — {last_err}")


def convert_flac(folder: str) -> tuple[int, int]:
    """把文件夹里的 flac 转成 24bit WAV 并删掉原文件；返回 (转换数, 失败数)。"""
    try:
        import soundfile as sf
    except ImportError:
        raise SystemExit("需要 soundfile 才能转 FLAC：python -m pip install soundfile")
    ok = bad = 0
    for dirpath, _dirs, files in os.walk(folder):
        for f in files:
            if not f.lower().endswith(".flac"):
                continue
            src = os.path.join(dirpath, f)
            dst = src[:-5] + ".wav"
            try:
                data, sr = sf.read(src, dtype="float32", always_2d=True)
                sf.write(dst, data, sr, subtype="PCM_24")
                os.remove(src)
                ok += 1
            except Exception as e:  # 单文件坏了不整体失败
                bad += 1
                print(f"    ! {f}: {e}")
    return ok, bad


def rewrite_sfz(folder: str) -> int:
    """sfz 里对 .flac 的引用改写成 .wav（含 #define $EXT flac 这种写法）。"""
    n = 0
    for dirpath, _dirs, files in os.walk(folder):
        for f in files:
            if not f.lower().endswith(".sfz"):
                continue
            p = os.path.join(dirpath, f)
            raw = open(p, "r", encoding="utf-8", errors="replace").read()
            out = raw.replace(".flac", ".wav").replace(".FLAC", ".WAV")
            # #define $EXT flac 这种没有扩展点号的也要改
            out = out.replace("$EXT flac", "$EXT wav")
            if out != raw:
                open(p, "w", encoding="utf-8").write(out)
                n += 1
    return n


def _http(url: str, timeout: int = 90) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _api_json(url: str) -> dict:
    """GitHub API 取 JSON。大仓库的 tree 列表偶尔 IncompleteRead，这里带重试和分块读。"""
    last: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={**UA, "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=90) as r:
                buf = io.BytesIO()
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    buf.write(chunk)
            return json.loads(buf.getvalue().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise last if last else RuntimeError("api 取数失败")


RAW_KEEP_EXT = (".sfz", ".wav", ".flac", ".txt", ".md")
RAW_SKIP_DIRS = ("gui/", "presets/", "samples/legato")   # GUI 图、Sforzando 预设不需要


def install_raw(lib: dict, force: bool = False) -> bool:
    """逐文件走 raw.githubusercontent.com 下载（zip 走不通 / 被限速时的兜底）。

    codeload.github.com 有时候连不上或几 KB/s，raw 反而稳定；文件级的进度也更好看。
    已经下过的文件会跳过，所以断了重跑能接着下。
    """
    import concurrent.futures as cf

    dst = os.path.join(LIB, lib["id"])
    if force and os.path.isdir(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    tree = None
    for branch in ("master", "main"):
        try:
            tree = _api_json(f"https://api.github.com/repos/{lib['repo']}/git/trees/{branch}?recursive=1")
            break
        except Exception as e:
            print(f"    列目录 {branch} 失败：{e}", flush=True)
    if not tree:
        raise SystemExit(f"列目录失败：{lib['repo']}")

    blobs = []
    for t in tree.get("tree", []):
        if t.get("type") != "blob":
            continue
        p = t["path"]
        low = p.lower()
        if not low.endswith(RAW_KEEP_EXT):
            continue
        if any(low.startswith(d) or f"/{d}" in low for d in RAW_SKIP_DIRS):
            continue
        blobs.append((p, t.get("size") or 0))
    if not blobs:
        raise SystemExit(f"仓库里没有可用的 sfz/采样：{lib['repo']}")
    total = sum(s for _p, s in blobs)
    print(f"    逐文件下载 {len(blobs)} 个（{_human(total)}）…", flush=True)

    done = [0, 0]        # 完成字节 / 完成个数
    lock = __import__("threading").Lock()

    def grab(item):
        p, size = item
        local = os.path.join(dst, p.replace("/", os.sep))
        if os.path.isfile(local) and os.path.getsize(local) == size:
            with lock:
                done[0] += size
                done[1] += 1
            return
        os.makedirs(os.path.dirname(local), exist_ok=True)
        url = f"https://raw.githubusercontent.com/{lib['repo']}/master/{urllib.parse.quote(p)}"
        last = None
        for _attempt in range(3):
            try:
                data = _http(url, timeout=120)
                break
            except Exception as e:
                last = e
                time.sleep(1.5)
        else:
            raise SystemExit(f"下载失败 {p}: {last}")
        with open(local, "wb") as fh:
            fh.write(data)
        with lock:
            done[0] += len(data)
            done[1] += 1
            if done[1] % 20 == 0 or done[1] == len(blobs):
                pct = done[0] * 100 // max(1, total)
                print(f"    {done[1]}/{len(blobs)}  {_human(done[0])}/{_human(total)}  {pct}%",
                      flush=True)

    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        list(ex.map(grab, blobs))

    n_conv, n_bad = convert_flac(dst)
    n_sfz = rewrite_sfz(dst)
    size = sum(os.path.getsize(os.path.join(dp, f))
               for dp, _dn, fs in os.walk(dst) for f in fs)
    with open(os.path.join(dst, "CREDITS.txt"), "w", encoding="utf-8") as fh:
        fh.write(f"{lib['id']} — {lib['why']}\n"
                 f"来源：https://github.com/{lib['repo']}\n"
                 f"授权：{lib['license']}\n"
                 f"处理：StemLab tools/fetch_instruments.py（逐文件 raw 下载 + FLAC→24bit WAV）\n")
    print(f"  [完成] {lib['id']:7s} {_human(size):>9s}  FLAC→WAV {n_conv} 个"
          f"{f'（失败 {n_bad}）' if n_bad else ''}  改写 sfz {n_sfz} 个", flush=True)
    return True


def _parse_map(txt: str) -> list[dict]:
    """解析 virtosity 那种只有 <region> sample= + lovel/hivel + seq_* 的映射文件。"""
    out = []
    for chunk in txt.split("<region>")[1:]:
        ops = {}
        for k, v in re.findall(r"([A-Za-z_][\w]*)\s*=\s*([^\s<]+)", chunk):
            ops[k.lower()] = v
        s = ops.get("sample")
        if not s:
            continue
        out.append({
            "sample": s,
            "lovel": int(float(ops.get("lovel", 0))),
            "hivel": int(float(ops.get("hivel", 127))),
            "seq_length": int(float(ops.get("seq_length", 1))),
            "seq_position": int(float(ops.get("seq_position", 1))),
        })
    return out


def install_drums(lib: dict, force: bool = False) -> bool:
    """套鼓走稀疏下载：只取需要的鼓件 + 单支麦，落成 kit.sfz + samples\\*.wav。"""
    try:
        import soundfile as sf
    except ImportError:
        raise SystemExit("需要 soundfile 才能转 FLAC：python -m pip install soundfile")
    import concurrent.futures as cf

    dst = os.path.join(LIB, lib["id"])
    if os.path.isdir(dst) and not force and os.path.isfile(os.path.join(dst, "kit.sfz")):
        print(f"  [跳过] {lib['id']} 已存在（--force 重装）")
        return True

    tmp = tempfile.mkdtemp(prefix="stemlab_drums_")
    sdst = os.path.join(dst, "samples")
    regions: list[dict] = []
    jobs: dict[str, str] = {}
    try:
        for map_name, piece, key in DRUMS_PIECES:
            url = (f"https://raw.githubusercontent.com/{DRUMS_REPO}/master/"
                   f"Programs/mappings/{DRUMS_MIC}/{map_name}.sfz")
            maps = _parse_map(_http(url).decode("utf-8", "replace"))
            for m in maps:
                rel = m["sample"].replace("\\", "/")
                rel = rel[rel.find("Samples/"):]          # ../Samples/oh/...
                fn = os.path.basename(rel)
                jobs[fn] = f"https://raw.githubusercontent.com/{DRUMS_REPO}/master/{rel}"
                regions.append({**m, "file": fn, "key": key, "piece": piece})
            print(f"    {piece:10s} 映射 {len(maps):2d} 个 region")

        print(f"    下载 {len(jobs)} 个采样（并发 8）…")
        done = [0]

        def grab(item):
            fn, u = item
            p = os.path.join(tmp, fn)
            data = _http(u, timeout=180)
            with open(p, "wb") as fh:
                fh.write(data)
            done[0] += 1
            if done[0] % 20 == 0:
                print(f"\r    {done[0]}/{len(jobs)}", end="")
            return fn

        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(grab, jobs.items()))
        print(f"\r    下载完成 {len(jobs)} 个" + " " * 12)

        os.makedirs(sdst, exist_ok=True)
        ok = bad = 0
        for fn in jobs:
            src = os.path.join(tmp, fn)
            stem = os.path.splitext(fn)[0]
            dst_wav = os.path.join(sdst, stem + ".wav")
            try:
                data, sr = sf.read(src, dtype="float32", always_2d=True)
                sf.write(dst_wav, data, sr, subtype="PCM_24")
                ok += 1
            except Exception as e:
                bad += 1
                print(f"    ! {fn}: {e}")

        # 生成 kit.sfz（key == pitch_keycenter，鼓件不做变速）
        # 先量每件鼓最响那一层的峰值，换算成 volume 补偿，免得底鼓被 OH 麦录得太小听不见
        peaks: dict[str, float] = {}
        for r in regions:
            stem = os.path.splitext(r["file"])[0]
            p = os.path.join(sdst, stem + ".wav")
            try:
                x, _sr = sf.read(p, dtype="float32", always_2d=True)
                peak = float(abs(x).max()) if x.size else 0.0
            except Exception:
                peak = 0.0
            peaks[r["piece"]] = max(peaks.get(r["piece"], 0.0), peak)

        gains: dict[str, float] = {}
        for piece, pk in peaks.items():
            target = DRUMS_TARGET.get(piece, 0.8)
            if pk > 1e-6:
                gains[piece] = max(0.0, min(36.0, 20.0 * math.log10(target / pk)))
            else:
                gains[piece] = 0.0
        print("    各件电平补偿：" + "、".join(
            f"{k} +{v:.1f}dB" for k, v in sorted(gains.items())))

        lines = ["// StemLab 生成的套鼓定义（Virtuosity Drums / Overhead 麦 / CC0）",
                 "// 每个 region 带 key=，不参与变速；力度层用 lovel/hivel 原样保留；",
                 "// volume= 是按部件实测峰值做的电平补偿（OH 麦各件电平差很大）。", ""]
        for r in regions:
            stem = os.path.splitext(r["file"])[0]
            line = (f"<region> sample=samples/{stem}.wav key={r['key']} "
                    f"pitch_keycenter={r['key']} lovel={r['lovel']} hivel={r['hivel']} "
                    f"volume={gains.get(r['piece'], 0.0):.2f}")
            if r["seq_length"] > 1:
                line += f" seq_length={r['seq_length']} seq_position={r['seq_position']}"
            lines.append(line)
        os.makedirs(dst, exist_ok=True)
        with open(os.path.join(dst, "kit.sfz"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        size = sum(os.path.getsize(os.path.join(dp, f))
                   for dp, _dn, fs in os.walk(dst) for f in fs)
        with open(os.path.join(dst, "CREDITS.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"drums — {lib['why']}\n"
                     f"来源：https://github.com/{DRUMS_REPO}\n"
                     f"授权：{lib['license']}\n"
                     f"处理：StemLab tools/fetch_instruments.py（稀疏下载单支麦 + FLAC→24bit WAV）\n"
                     f"鼓件：{', '.join(p for _m, p, _k in DRUMS_PIECES)}\n")
        print(f"  [完成] drums   {_human(size):>9s}  {ok} 个采样"
              f"{f'（失败 {bad}）' if bad else ''}  {len(regions)} 个 region")
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def install(lib: dict, force: bool = False, raw: bool = False) -> bool:
    if lib.get("sparse"):
        return install_drums(lib, force)
    if raw:
        return install_raw(lib, force)
    dst = os.path.join(LIB, lib["id"])
    if os.path.isdir(dst) and not force:
        print(f"  [跳过] {lib['id']} 已存在（--force 重装）")
        return True
    tmp = tempfile.mkdtemp(prefix="stemlab_inst_")
    try:
        try:
            download(lib["repo"], tmp)
        except SystemExit as e:
            # codeload 连不上/被限速时，退回逐文件 raw 下载
            print(f"    zip 下载失败（{e}），改走逐文件下载 …", flush=True)
            shutil.rmtree(tmp, ignore_errors=True)
            if lib.get("sfz"):
                return install_raw(lib, force)
            raise
        # zip 解出来会有一层 <repo>-master
        inner = [os.path.join(tmp, d) for d in os.listdir(tmp) if os.path.isdir(os.path.join(tmp, d))]
        src = inner[0] if len(inner) == 1 else tmp
        n_conv, n_bad = convert_flac(src)
        n_sfz = rewrite_sfz(src)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        size = sum(os.path.getsize(os.path.join(dp, f))
                   for dp, _dn, fs in os.walk(dst) for f in fs)
        with open(os.path.join(dst, "CREDITS.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"{lib['id']} — {lib['why']}\n"
                     f"来源：https://github.com/{lib['repo']}\n"
                     f"授权：{lib['license']}\n"
                     f"处理：StemLab tools/fetch_instruments.py（FLAC→24bit WAV）\n")
        print(f"  [完成] {lib['id']:7s} {_human(size):>9s}  FLAC→WAV {n_conv} 个"
              f"{f'（失败 {n_bad}）' if n_bad else ''}  改写 sfz {n_sfz} 个")
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    args = [a for a in sys.argv[1:] if a]
    if "--list" in args:
        for lib in LIBS:
            print(f"{lib['id']:8s} {lib['repo']:38s} {lib['license']}")
            print(f"         {lib['why']}  （sfz: {lib['sfz']}）")
        return 0
    force = "--force" in args
    raw_mode = "--raw" in args
    want = [a for a in args if not a.startswith("-")]
    libs = [l for l in LIBS if not want or l["id"] in want]
    if not libs:
        print(f"没有匹配的库：{want}（可选：{[l['id'] for l in LIBS]}）")
        return 1
    os.makedirs(LIB, exist_ok=True)
    print(f"装到 {LIB}")
    for lib in libs:
        print(f"[{lib['id']}] {lib['why']}")
        try:
            install(lib, force, raw=raw_mode)
        except SystemExit as e:
            print(f"  [失败] {lib['id']}：{e}（跳过，继续下一个）", flush=True)
    print("\n完成。刷新界面（或重启服务）后，「AI 编曲」会优先用这些真实乐器。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
