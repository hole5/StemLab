"""真实乐器音源：读 SFZ 定义，按音高 + 力度选真实录音样本播放。

不是完整 SFZ 引擎，只实现编曲真正需要的部分：

  * 分组继承：`<global>` → `<master>` → `<group>` → `<region>` 的 opcode 覆盖
  * 键区 / 力度区：`key lokey hikey lovel hivel`
  * 根音与音准：`pitch_keycenter tune`
  * 电平/声像：`volume pan`
  * round-robin 轮换：`seq_length seq_position`（同音多次触发不重复同一个采样）
  * `#define` 宏展开、`<control> default_path`
  * 忽略包络/循环/滤波等 opcode——样本按 one-shot 播放，靠音符长度裁剪

目录约定：`samples\\<lib>\\<某个>.sfz` + 它引用的采样文件。
`noises/`、`release/` 之类的音效/释放样本不算乐器音区，默认跳过。

对外 API：
    instruments.list_all()            -> [{id, name, regions, keys, vels, ...}]
    instruments.get("piano")          -> Instrument | None
    inst.play(midi, vel, dur, rng)    -> 立体声 float32（48k）| None
"""
from __future__ import annotations

import os
import re

import numpy as np

from . import audio_io

SR = audio_io.PROJECT_SR
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB_ROOT = os.path.join(ROOT, "samples")

# 这些子目录里的样本是"噪音/释放音"，不是可演奏音区
SKIP_DIRS = ("noises", "noise", "release", "rel", "fx")

_NOTE_BASE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}

_CACHE: dict[str, tuple[float, np.ndarray]] = {}
_INSTS: dict[str, tuple[float, "Instrument"]] = {}

# 每个库用哪个 sfz 当主定义（没有就退到"文件名最短的那个"）
PRIMARY = {
    "piano": ("Splendid Grand Piano.sfz", "rain.sfz"),
    "bass": ("swagbass_clean.sfz",),
    "guitar": ("emily_clean.sfz",),
    "drums": ("kit.sfz",),
}

# 各库录制电平差异较大，这里给一个固定补偿，让编曲里三类乐器音量齐平（实测标定值）
LIB_TRIM = {"piano": 1.0, "bass": 2.1, "guitar": 1.6, "drums": 1.0}

# 力度曲线已经录在样本里（vl1 就是轻打），再乘一遍会把弱奏压死
NO_VEL_CURVE = {"drums"}


# ---------------------------------------------------------------- 工具

def _key_to_midi(txt: str, default: int = 60) -> int:
    """'C4' / 'c#4' / '60' → MIDI 号。SFZ 约定 c4 = 60。"""
    s = str(txt).strip().lower()
    if not s:
        return default
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    m = re.fullmatch(r"([a-g])([#s]?)(-?\d+)", s)
    if not m:
        return default
    semi = _NOTE_BASE[m.group(1)] + (1 if m.group(2) else 0)
    return semi + (int(m.group(3)) + 1) * 12


def _num(txt, default: float) -> float:
    try:
        return float(str(txt).strip())
    except (TypeError, ValueError):
        return default


def _db_to_gain(db: float) -> float:
    return float(10.0 ** (db / 20.0))


# ---------------------------------------------------------------- SFZ 解析

def _expand(s: str, defines: dict[str, str]) -> str:
    for _ in range(4):
        m = re.search(r"\$[A-Za-z_][A-Za-z0-9_]*", s)
        if not m or m.group(0) not in defines:
            break
        s = s.replace(m.group(0), defines[m.group(0)])
    return s


def _read_lines(path: str, defines: dict[str, str], depth: int = 0) -> list[str]:
    """读 sfz 文本，就地展开 #define 与 #include（钢琴那种把 region 拆到 Data\\PP.txt 的写法）。"""
    try:
        raw = open(path, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    out: list[str] = []
    base = os.path.dirname(os.path.abspath(path))
    for line in raw.replace("\r\n", "\n").split("\n"):
        line = line.split("//")[0].strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("#define"):
            parts = line.split(None, 2)
            if len(parts) == 3:
                defines[parts[1]] = _expand(parts[2].strip(), defines)
            continue
        if low.startswith("#include"):
            arg = line.split(None, 1)[1].strip().strip('"').replace("\\", "/") if " " in line else ""
            arg = _expand(arg, defines)
            if arg and depth < 4:
                cand = arg if os.path.isabs(arg) else os.path.join(base, arg)
                if os.path.isfile(cand):
                    out.extend(_read_lines(cand, defines, depth + 1))
            continue
        out.append(line)
    return out


def parse_sfz(path: str) -> list[dict]:
    """返回 region 列表（已合并继承的 opcode、已解析出绝对路径）。"""
    defines: dict[str, str] = {}
    lines = _read_lines(path, defines)

    base_dir = os.path.dirname(os.path.abspath(path))
    control: dict[str, str] = {}
    glob: dict[str, str] = {}
    master: dict[str, str] = {}
    group: dict[str, str] = {}
    cur: dict[str, str] = glob
    regions_raw: list[dict[str, str]] = []
    region: dict[str, str] | None = None

    _OP = re.compile(r"([A-Za-z_$][\w$]*)=((?:(?!\s+[A-Za-z_$][\w$]*=).)*)", re.S)

    for line in lines:
        if line.startswith("<"):
            head, _sep, rest = line[1:].partition(">")
            head = head.strip().lower()
            region = None
            if head == "control":
                cur = control
            elif head == "global":
                glob = {}
                cur = glob
            elif head == "master":
                master = {}
                cur = master
            elif head == "group":
                group = {}
                cur = group
            elif head == "region":
                region = {}
                # 先把当前 global/master/group 快照下来，否则后面所有 region 都会吃到最后一个 group
                base = {}
                base.update(glob)
                base.update(master)
                base.update(group)
                regions_raw.append((base, region))
                cur = region
            else:
                cur = {}
            # 有些库把 opcode 写在 header 同一行：<region> lokey=21 hikey=24 sample=PP A0.wav
            for k, v in _OP.findall(rest or ""):
                cur[k.strip().lower()] = _expand(v.strip(), defines)
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        cur[k.strip().lower()] = _expand(v.strip(), defines)

    default_path = control.get("default_path", "").replace("\\", "/").strip("/")

    out: list[dict] = []
    for base, rg in regions_raw:
        ops = {}
        ops.update(base)
        ops.update(rg)
        # CC 触发的层（延音踏板共鸣、半踏板、释放音）不是按键触发，跳过
        if any(k.startswith(("locc", "hicc", "sw_locc", "sw_hicc", "on_locc")) for k in ops):
            continue
        sample = ops.get("sample", "")
        if not sample:
            continue
        rel = _expand(sample, defines).replace("\\", "/").lstrip("/")
        if any(rel.lower().startswith(d + "/") or f"/{d}/" in rel.lower() for d in SKIP_DIRS):
            continue
        cand = [os.path.join(base_dir, rel)]
        if default_path and not rel.lower().startswith(default_path.lower() + "/"):
            cand.append(os.path.join(base_dir, default_path, rel))
        cand.append(os.path.join(base_dir, os.path.basename(rel)))
        path_ok = next((c for c in cand if os.path.isfile(c)), None)
        if not path_ok:
            continue
        lo = _key_to_midi(ops.get("lokey", ops.get("key", 0)), 0)
        hi = _key_to_midi(ops.get("hikey", ops.get("key", 127)), 127)
        if ops.get("key") and "lokey" not in ops:
            lo = hi = _key_to_midi(ops["key"])
        out.append({
            "sample": path_ok,
            "lokey": max(0, min(lo, hi)),
            "hikey": min(127, max(lo, hi)),
            "lovel": int(_num(ops.get("lovel", 0), 0)),
            "hivel": int(_num(ops.get("hivel", 127), 127)),
            "center": _key_to_midi(ops.get("pitch_keycenter", 60), 60),
            "tune": _num(ops.get("tune", 0), 0.0),
            "volume": _num(ops.get("volume", 0), 0.0),
            "pan": max(-1.0, min(1.0, _num(ops.get("pan", 0), 0.0) / 100.0)),
            "seq_len": int(_num(ops.get("seq_length", 1), 1)),
            "seq_pos": int(_num(ops.get("seq_position", 1), 1)),
        })
    return out


# ---------------------------------------------------------------- 样本读取

def _load_sample(path: str) -> np.ndarray | None:
    try:
        st = os.path.getmtime(path)
    except OSError:
        return None
    hit = _CACHE.get(path)
    if hit and hit[0] == st:
        return hit[1]
    try:
        x, sr = audio_io.read_wav_file(path)
    except Exception:
        return None
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    if sr != SR:
        x = audio_io.resample_linear(x, sr, SR)
    # 不做逐样本归一化：真实音源库的力度层/音区本来就靠录制电平区分，
    # 归一化会把 p 层抬得和 ff 层一样响，力度层次就没了。只对过热样本做衰减。
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak > 0.89:
        x = x * np.float32(0.89 / peak)
    x = np.ascontiguousarray(x, dtype=np.float32)
    if len(_CACHE) > 320:          # 约 320 个样本常驻，够钢琴 + 套鼓同时编曲用
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[path] = (st, x)
    return x


# ---------------------------------------------------------------- 乐器

class Instrument:
    def __init__(self, iid: str, sfz_path: str, regions: list[dict]):
        self.id = iid
        self.sfz = sfz_path
        self.regions = regions
        self._rr: dict[tuple, int] = {}
        self.keys = (min(r["lokey"] for r in regions), max(r["hikey"] for r in regions))
        self.vels = (min(r["lovel"] for r in regions), max(r["hivel"] for r in regions))

    # -- 选样本 ------------------------------------------------------
    def pick(self, midi: int, vel: int = 100, rng: np.random.Generator | None = None) -> dict | None:
        vel = int(max(0, min(127, vel)))
        cands = [r for r in self.regions
                 if r["lokey"] <= midi <= r["hikey"] and r["lovel"] <= vel <= r["hivel"]]
        if not cands:                      # 力度落在空隙里：只看键区，力度取最近层
            cands = [r for r in self.regions if r["lokey"] <= midi <= r["hikey"]]
            if not cands:                  # 音高超出音域：找最近的键区并移调
                def dist(r):
                    return 0 if r["lokey"] <= midi <= r["hikey"] else min(abs(midi - r["lokey"]),
                                                                         abs(midi - r["hikey"]))
                best = min(dist(r) for r in self.regions)
                cands = [r for r in self.regions if dist(r) == best]
            if not cands:
                return None
        # 优先"键区最窄"的那组（标准采样器做法），再按力度层最接近
        span = min(r["hikey"] - r["lokey"] for r in cands)
        cands = [r for r in cands if r["hikey"] - r["lokey"] == span]
        vmid = min(abs((r["lovel"] + r["hivel"]) / 2.0 - vel) for r in cands)
        cands = [r for r in cands if abs((r["lovel"] + r["hivel"]) / 2.0 - vel) == vmid]
        cands.sort(key=lambda r: r["seq_pos"])
        if len(cands) == 1:
            return cands[0]
        key = (midi, vel // 12)
        i = self._rr.get(key, 0)
        self._rr[key] = (i + 1) % 4096
        return cands[i % len(cands)]

    # -- 播放 --------------------------------------------------------
    def play(self, midi: float, vel: int = 100, dur: float | None = None,
             rng: np.random.Generator | None = None, gain: float = 1.0,
             detune_cents: float = 0.0, tail: float = 0.9,
             pan: float | None = None) -> np.ndarray | None:
        """取一个样本，按目标音高变速重采样，返回 48k 立体声。"""
        r = self.pick(int(round(midi)), vel, rng)
        if r is None:
            return None
        x = _load_sample(r["sample"])
        if x is None:
            return None
        semis = (float(midi) - r["center"]) + (r["tune"] + detune_cents) / 100.0
        ratio = float(2.0 ** (semis / 12.0))
        n_out = max(2, int(round(x.shape[0] / ratio)))
        idx = np.arange(n_out) * ratio
        idx = np.clip(idx, 0, x.shape[0] - 1)
        left = np.interp(idx, np.arange(x.shape[0]), x[:, 0]).astype(np.float32)
        right = np.interp(idx, np.arange(x.shape[0]), x[:, 1]).astype(np.float32)
        y = np.stack([left, right], axis=1)

        if dur is not None and dur > 0:
            n_keep = int((dur + tail) * SR)
            if y.shape[0] > n_keep:
                y = y[:n_keep].copy()
                fade = min(int(0.04 * SR), max(8, n_keep // 8))
                y[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)[:, None]

        # 力度曲线：真采样本身有层次，这里只做整体响度整形
        if self.id in NO_VEL_CURVE:
            amp = 1.0                       # 鼓组样本的响度就是力度，别再乘一遍
        else:
            amp = (max(1, min(127, vel)) / 100.0) ** 1.15
        amp *= _db_to_gain(r["volume"]) * gain * LIB_TRIM.get(self.id, 1.0)
        pan = r["pan"] if pan is None else pan
        if rng is not None and abs(pan) < 1e-6:
            pan = float(rng.uniform(-0.08, 0.08))
        l = float(np.sqrt((1.0 - pan) * 0.5)) * 1.414
        rr = float(np.sqrt((1.0 + pan) * 0.5)) * 1.414
        y[:, 0] *= amp * l
        y[:, 1] *= amp * rr
        return y

    def info(self) -> dict:
        samples = {r["sample"] for r in self.regions}
        # 力度层数：按"单个键区"里有多少层算（套鼓每件鼓单独有自己的层）
        by_key: dict[tuple, set] = {}
        for r in self.regions:
            by_key.setdefault((r["lokey"], r["hikey"]), set()).add(r["lovel"])
        layers = max((len(s) for s in by_key.values()), default=0)
        # round-robin：同一音高/力度下的 seq_length 最大轮数
        rr = max((r["seq_len"] for r in self.regions), default=1)
        return {"id": self.id, "sfz": os.path.basename(self.sfz), "regions": len(self.regions),
                "samples": len(samples), "keys": list(self.keys),
                "vels": layers, "vel_layers": layers, "round_robin": rr}


def _scan() -> dict[str, tuple[float, str]]:
    """{lib_id: (mtime, sfz_path)}：每个库取名字最短的 sfz 当主定义。"""
    out: dict[str, tuple[float, str]] = {}
    if not os.path.isdir(LIB_ROOT):
        return out
    for lib in sorted(os.listdir(LIB_ROOT)):
        d = os.path.join(LIB_ROOT, lib)
        if not os.path.isdir(d):
            continue
        sfzs = [f for f in os.listdir(d) if f.lower().endswith(".sfz")]
        if not sfzs:
            continue
        want = [w for w in PRIMARY.get(lib, ()) if w in sfzs]
        if want:
            sfzs = want
        else:
            sfzs.sort(key=lambda f: (len(f), f))
        p = os.path.join(d, sfzs[0])
        try:
            out[lib] = (os.path.getmtime(p), p)
        except OSError:
            pass
    return out


def get(iid: str) -> Instrument | None:
    hit = _scan().get(iid)
    if not hit:
        return None
    mtime, path = hit
    cached = _INSTS.get(iid)
    if cached and cached[0] == mtime:
        return cached[1]
    regions = parse_sfz(path)
    if not regions:
        return None
    inst = Instrument(iid, path, regions)
    _INSTS[iid] = (mtime, inst)
    return inst


def list_all() -> list[dict]:
    out = []
    for iid in _scan():
        inst = get(iid)
        if inst:
            out.append(inst.info())
    return out


def summary() -> str:
    items = list_all()
    if not items:
        return "未装真实乐器库（跑 tools\\fetch_instruments.py）"
    return "真实乐器：" + "、".join(
        f"{i['id']}({i['samples']}样本/{i['vel_layers']}层力度)" for i in items)


def summary_line() -> str:
    return summary()
