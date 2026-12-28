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
import time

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
    # 第二批（持续音乐器靠 loop 点延长，见 _loop_extend）
    "epiano": ("Wurlitzer EP200.sfz",),
    "rhodes": ("_jRhodes-both-looped.sfz", "_jRhodes-stereo-looped.sfz"),
    "organ": ("Orgue Eglise Full.sfz",),
    "cello": ("01- Bowed (velocity layer).sfz",),
    "marimba": ("Terkelsen's Marimba.sfz",),
    "flute": ("Ixox Flute.sfz",),
    # 第三批（配音 / 配乐常用）
    "sax": ("2-solo-poly.sfz",),
    "erhu": ("00-erhu_dynamic.sfz", "02-erhu_long.sfz", "01-erhu_keyswitch.sfz"),
    "tuba": ("2-solo-poly.sfz",),
    "steeldrum": ("jSteelDrum.sfz", "jSteelDrum-noxfade.sfz"),
    # 第四批（不常见的小件乐器：拨弦 / 管乐）
    "cithara": ("02-cithara_barbarica_finger.sfz", "03-cithara_barbarica_nail.sfz"),
    "ganjo": ("ganjo.sfz",),
    "squidpipes": ("00-squidpipes_dynamic.sfz", "01-squidpipes.sfz", "long_clean.sfz"),
}

# 各库录制电平差异较大，这里给一个固定补偿，让编曲里各类乐器音量齐平（实测标定值）
LIB_TRIM = {"piano": 1.0, "bass": 2.1, "guitar": 1.6, "drums": 1.0,
            "epiano": 1.5, "rhodes": 0.9, "organ": 1.2, "cello": 2.2,
            "marimba": 1.25, "flute": 0.85,
            "sax": 2.2, "erhu": 3.2, "tuba": 0.9, "steeldrum": 0.8,
            "cithara": 2.4, "ganjo": 1.05, "squidpipes": 2.4}

# 力度曲线已经录在样本里（vl1 就是轻打），再乘一遍会把弱奏压死
NO_VEL_CURVE = {"drums"}

# 这些库不做"力度跨层交叉淡化"：鼓的每一层就是一次不同力度的击打，混起来会糊成一团
NO_LAYER_XFADE = {"drums"}
# 只对"两层是真·不同音色"的库做交界淡化：原生多层库的层是同一音色不同强度、且录制电平
# 已对齐，硬切换本来就不刺耳；混起来反而会因为两段录音不相关而在交界处掉 3 dB 音量。
XFADE_ONLY = {"erhu", "squidpipes"}
# 交界带宽度（占相邻两层中点间距的比例）：0.18 = 只在中间 36% 的力度区间里混
XF_BAND = 0.18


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
        sample = ops.get("sample", "")
        if not sample:
            continue
        # CC 触发的层（延音踏板共鸣、颤音深度、半踏板、释放音）不改键位也能响，
        # 但不能当成主力音区：这里标记出来，选样本时优先挑"无条件"那一层。
        cc_only = any(k.startswith(("locc", "hicc", "sw_locc", "sw_hicc",
                                    "on_locc", "on_hicc")) for k in ops)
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
        # 循环点（弦乐 / 风琴 / 长笛这类持续音全靠它，没有就按 one-shot 播）
        mode = str(ops.get("loop_mode", "")).strip().lower()
        loop = mode in ("loop_continuous", "loop_sustain", "loop_until_release") or \
            ("loop_start" in ops and "loop_end" in ops and mode != "one_shot")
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
            "loop": bool(loop),
            "loop_start": int(_num(ops.get("loop_start", 0), 0)),
            "loop_end": int(_num(ops.get("loop_end", 0), 0)),
            "cc": bool(cc_only),
        })
    return out


def _loop_extend(x: np.ndarray, loop_start: int, loop_end: int, need: int) -> np.ndarray:
    """把样本按 loop 段循环复制到 need 帧，并在两处接缝做 6ms 交叉淡化，避免咔哒声。

    弦乐 / 风琴 / 长笛这类持续音，SFZ 里通常只录了 1–3 秒 + loop 点，
    不支持 loop 就只能发出一个短促的音，编曲里根本铺不出长和弦。
    """
    n = x.shape[0]
    ls = max(0, min(int(loop_start or 0), n - 2))
    le = int(loop_end or 0)
    if le <= ls + 8 or le > n:
        le = n
        ls = max(0, min(ls, n // 2))
    seg = x[ls:le].copy()
    if seg.shape[0] < 8:
        return x
    fade = min(int(0.006 * SR), max(4, seg.shape[0] // 20))
    # 循环段自己首尾先融合一下，循环起来才没有接缝
    ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
    head = seg[:fade].copy()
    seg[:fade] = seg[:fade] * ramp + seg[-fade:] * (1.0 - ramp)
    seg[-fade:] = seg[-fade:] * (1.0 - ramp) + head * ramp

    out = [x[:le]]
    total = le
    while total < need:
        out.append(seg)
        total += seg.shape[0]
    y = np.concatenate(out, axis=0)[:need]
    return np.ascontiguousarray(y, dtype=np.float32)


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

def _tone_by_vel(y: np.ndarray, vel: int) -> np.ndarray:
    """力度 → 音色亮度（频域一阶倾斜，不需要 scipy）。

    只有单层/两层力度的库才走这里：这些库的采样本身没有音色层次，
    单靠音量变化会显得"电子"。轻奏压高频（更柔），重奏放到 15 kHz。
    """
    n = y.shape[0]
    if n < 128:
        return y
    v = float(max(20, min(124, vel)))
    cut = 5600.0 * (v / 40.0) ** 0.95
    cut = float(min(15000.0, max(3800.0, cut)))
    f = np.fft.rfftfreq(n, 1.0 / SR)
    resp = 1.0 / np.sqrt(1.0 + (f / cut) ** 4)
    for c in (0, 1):
        if y.shape[1] <= c:
            break
        spec = np.fft.rfft(y[:, c])
        y[:, c] = np.fft.irfft(spec * resp, n).astype(np.float32)
    return y


_PLAY_CACHE: dict[tuple, np.ndarray] = {}
_PLAY_BYTES = {"n": 0.0}
PLAY_CACHE_MB = 220.0


def play_cached(inst: "Instrument", midi: float, vel: int, dur: float,
                detune_cents: float = 0.0, tail: float = 0.6) -> np.ndarray | None:
    """带缓存的 play()：同样的音高/力度/时长只算一次。

    编辑时逐次重渲染全靠它——钢琴一条 900 音的轨全量重渲染从 60 s 降到秒级以内。
    缓存的是"居中声像"的信号，声像在调用方乘上去。
    """
    key = (inst.id, round(float(midi), 2), int(vel),
           round(float(dur or 0.0) * 20.0) / 20.0,       # 时值按 50 ms 分桶，命中率才高
           round(float(detune_cents), 1), round(float(tail) * 10.0) / 10.0)
    hit = _PLAY_CACHE.get(key)
    if hit is not None:
        return hit
    y = inst.play(midi, vel, dur, None, 1.0, detune_cents, tail, pan=0.0)
    if y is None:
        return None
    nbytes = float(y.nbytes)
    while _PLAY_BYTES["n"] + nbytes > PLAY_CACHE_MB * 1024 * 1024 and _PLAY_CACHE:
        old, _ = next(iter(_PLAY_CACHE.items()))
        _PLAY_BYTES["n"] -= float(_PLAY_CACHE.pop(old).nbytes)
    _PLAY_CACHE[key] = y
    _PLAY_BYTES["n"] += nbytes
    return y


def clear_play_cache() -> None:
    _PLAY_CACHE.clear()
    _PLAY_BYTES["n"] = 0.0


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
        base = [r for r in self.regions if r["lokey"] <= midi <= r["hikey"]]
        if not base:
            base = self.regions
        # 优先"不靠 CC 触发"的那一层：CC 层通常是颤音 / 半踏板 / 释放音等叠加层
        plain = [r for r in base if not r.get("cc")]
        if plain:
            base = plain
        cands = [r for r in base if r["lovel"] <= vel <= r["hivel"]]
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

    # -- 单层渲染（一个 region → 一段立体声，含本层 volume/pan/tune/力度音量）----
    def _voice(self, r: dict, midi: float, vel: int, dur: float | None,
               detune_cents: float, tail: float, gain: float,
               pan: float | None, rng: np.random.Generator | None) -> np.ndarray | None:
        x = _load_sample(r["sample"])
        if x is None:
            return None
        semis = (float(midi) - r["center"]) + (r["tune"] + detune_cents) / 100.0
        ratio = float(2.0 ** (semis / 12.0))

        # 持续音乐器：样本带 loop 点、并且这次要按的时长比样本本身长，就把 loop 段接起来
        if r.get("loop") and dur is not None and dur > 0:
            need = int((dur + 0.12) * SR * ratio) + 2
            if need > x.shape[0]:
                x = _loop_extend(x, r.get("loop_start", 0), r.get("loop_end", 0), need)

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
        p = r["pan"] if pan is None else pan
        if rng is not None and abs(p) < 1e-6:
            p = float(rng.uniform(-0.08, 0.08))
        l = float(np.sqrt((1.0 - p) * 0.5)) * 1.414
        rr = float(np.sqrt((1.0 + p) * 0.5)) * 1.414
        y[:, 0] *= amp * l
        y[:, 1] *= amp * rr
        return y

    # -- 力度层交界交叉淡化 -------------------------------------------
    def _layer_pair(self, midi: int, vel: int):
        """返回 (A 层 region, B 层 region, B 的权重)；不在交界带里给 None。

        以前是"力度过半格就换采样"，两层库在交界上（二胡的 63/64 尤其明显）是音色断层。
        这里在两层中点附近 ±XF_BAND 的力度区间里按 smoothstep 把两层混起来：过带之后仍是
        纯真采样，不引入任何模拟滤波；只有落在带内的音才会多渲一层。
        """
        if self.id in NO_LAYER_XFADE or self.id not in XFADE_ONLY:
            return None
        regs = [r for r in self.regions
                if r["lokey"] <= midi <= r["hikey"] and not r.get("cc")]
        if len(regs) < 2:
            return None
        groups: dict[tuple, list] = {}
        for r in regs:
            groups.setdefault((r["lovel"], r["hivel"]), []).append(r)
        if not 2 <= len(groups) <= 8:
            return None
        keys = sorted(groups, key=lambda k: (k[0] + k[1]) / 2.0)
        centers = [(a + b) / 2.0 for a, b in keys]
        if vel <= centers[0] or vel >= centers[-1]:
            return None
        i = 0
        for j in range(len(centers) - 1):
            if centers[j] <= vel <= centers[j + 1]:
                i = j
                break
        gap = centers[i + 1] - centers[i]
        if gap <= 0:
            return None
        t = (vel - centers[i]) / gap
        if abs(t - 0.5) > XF_BAND:
            return None
        w = 0.5 + (t - 0.5) / (2.0 * XF_BAND)
        w = float(w * w * (3.0 - 2.0 * w))           # smoothstep
        if w <= 0.02 or w >= 0.98:
            return None
        ra = self._pick_from(groups[keys[i]], midi, vel)
        rb = self._pick_from(groups[keys[i + 1]], midi, vel)
        if ra is None or rb is None:
            return None
        return ra, rb, w

    def _pick_from(self, cands: list, midi: int, vel: int):
        cands = sorted(cands, key=lambda r: r["seq_pos"])
        if len(cands) == 1:
            return cands[0]
        k = (midi, vel // 12, len(cands))
        i = self._rr.get(k, 0)
        self._rr[k] = (i + 1) % 4096
        return cands[i % len(cands)]

    # -- 播放 --------------------------------------------------------
    def play(self, midi: float, vel: int = 100, dur: float | None = None,
             rng: np.random.Generator | None = None, gain: float = 1.0,
             detune_cents: float = 0.0, tail: float = 0.9,
             pan: float | None = None) -> np.ndarray | None:
        """取一个样本，按目标音高变速重采样，返回 48k 立体声。"""
        midi_i = int(round(midi))
        r = self.pick(midi_i, vel, rng)
        if r is None:
            return None
        y = self._voice(r, midi, vel, dur, detune_cents, tail, gain, pan, rng)
        if y is None:
            return None
        # 力度跨层交叉淡化：只有落在两层交界带里才多渲一层
        pair = self._layer_pair(midi_i, vel)
        if pair is not None:
            ra, rb, w = pair
            if ra["sample"] != r["sample"] or rb["sample"] != r["sample"]:
                ya = self._voice(ra, midi, vel, dur, detune_cents, tail, gain, pan, None)
                yb = self._voice(rb, midi, vel, dur, detune_cents, tail, gain, pan, None)
                if ya is not None and yb is not None:
                    n = min(ya.shape[0], yb.shape[0])
                    a = float(1.0 - w)
                    b = float(w)
                    # 等功率：两段录音互不相关，线性相加会在 w=0.5 处掉 3 dB
                    g = 1.0 / max(1e-6, float(np.sqrt(a * a + b * b)))
                    y = (ya[:n] * np.float32(a) + yb[:n] * np.float32(b)) * np.float32(g)
        # 单层/两层乐器：力度只改音量会显得"电子"——顺带把音色亮度也跟着力度走
        if self.id not in NO_VEL_CURVE:
            try:
                if self.info().get("vel_layers", 1) <= 2:
                    y = _tone_by_vel(y, vel)
            except Exception:
                pass
        return y

    def info(self) -> dict:
        cached = getattr(self, "_info", None)
        if cached is not None:
            return dict(cached)
        samples = {r["sample"] for r in self.regions}
        # 力度层数：按"单个键区"里有多少层算（套鼓每件鼓单独有自己的层）
        by_key: dict[tuple, set] = {}
        for r in self.regions:
            by_key.setdefault((r["lokey"], r["hikey"]), set()).add(r["lovel"])
        layers = max((len(s) for s in by_key.values()), default=0)
        # round-robin：同一音高/力度下的 seq_length 最大轮数
        rr = max((r["seq_len"] for r in self.regions), default=1)
        d = {"id": self.id, "sfz": os.path.basename(self.sfz), "regions": len(self.regions),
             "samples": len(samples), "keys": list(self.keys),
             "vels": layers, "vel_layers": layers, "round_robin": rr}
        self._info = d
        return dict(d)


_SCAN_CACHE: dict = {"ts": 0.0, "val": {}}
_SCAN_TTL = 20.0


def _scan() -> dict[str, tuple[float, str]]:
    """{lib_id: (mtime, sfz_path)}：每个库取 PRIMARY 指定的 sfz，没有就退到名字最短的那个。

    有的库把 sfz 放在子目录里（`Programs/`、`Wurlitzer EP200/`），所以这里递归找。
    结果缓存 20 秒——目录很大（几百 MB、上千个 wav），每次请求都走一遍太慢。
    """
    if _SCAN_CACHE["val"] and time.time() - _SCAN_CACHE["ts"] < _SCAN_TTL:
        return _SCAN_CACHE["val"]
    out: dict[str, tuple[float, str]] = {}
    if not os.path.isdir(LIB_ROOT):
        return out
    for lib in sorted(os.listdir(LIB_ROOT)):
        d = os.path.join(LIB_ROOT, lib)
        if not os.path.isdir(d):
            continue
        found: dict[str, str] = {}
        for dirpath, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if x.lower() not in SKIP_DIRS]
            for f in files:
                if f.lower().endswith(".sfz"):
                    found.setdefault(f, os.path.join(dirpath, f))
        if not found:
            continue
        pick = next((found[w] for w in PRIMARY.get(lib, ()) if w in found), None)
        if pick is None:
            pick = min(found.values(), key=lambda p: (len(os.path.basename(p)), p))
        try:
            out[lib] = (os.path.getmtime(pick), pick)
        except OSError:
            pass
    _SCAN_CACHE["val"] = out
    _SCAN_CACHE["ts"] = time.time()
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
