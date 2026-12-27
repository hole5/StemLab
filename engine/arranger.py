"""编曲助手：按调性 / 速度 / 风格 / 和弦走向，直接合成可编辑的伴奏轨。

全部为本机合成（加性合成 + 噪声打击乐），不调用外部服务，产出的是真实可用的音频素材：
鼓组、贝斯、和弦铺底、琶音。合成时长严格对齐 BPM 网格，方便与原曲咬合。
"""
from __future__ import annotations

import numpy as np

SR = 48000
RNG = np.random.default_rng(20261224)

NOTES = {"C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3, "E": 4, "F": 5,
         "F#": 6, "Gb": 6, "G": 7, "G#": 8, "Ab": 8, "A": 9, "A#": 10, "Bb": 10, "B": 11}

SCALES = {
    "major": [0, 2, 4, 5, 7, 9, 11],
    "minor": [0, 2, 3, 5, 7, 8, 10],
    "dorian": [0, 2, 3, 5, 7, 9, 10],
    "mixolydian": [0, 2, 4, 5, 7, 9, 10],
}

ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7}

# ---------------------------------------------------------------- 节奏型（16 分音符网格）

PATTERNS = {
    "pop": {
        "kick": [0, 8, 10], "snare": [4, 12], "hat": [0, 2, 4, 6, 8, 10, 12, 14],
        "open": [7, 15], "bass": [0, 3, 6, 8, 11, 14], "arp": [0, 2, 4, 6, 8, 10, 12, 14],
        "swing": 0.0,
    },
    "edm": {
        "kick": [0, 4, 8, 12], "snare": [4, 12], "hat": [2, 6, 10, 14],
        "open": [2, 6, 10, 14], "bass": [2, 6, 10, 14], "arp": [1, 3, 5, 7, 9, 11, 13, 15],
        "swing": 0.0,
    },
    "rock": {
        "kick": [0, 3, 8, 11], "snare": [4, 12], "hat": [0, 2, 4, 6, 8, 10, 12, 14],
        "open": [15], "bass": [0, 2, 4, 6, 8, 10, 12, 14], "arp": [],
        "swing": 0.0,
    },
    "lofi": {
        "kick": [0, 7, 10], "snare": [4, 12], "hat": [0, 2, 4, 6, 8, 10, 12, 14],
        "open": [14], "bass": [0, 7, 10], "arp": [2, 6, 10, 14],
        "swing": 0.12,
    },
    "ballad": {
        "kick": [0], "snare": [8], "hat": [0, 4, 8, 12],
        "open": [], "bass": [0, 8], "arp": [0, 4, 8, 12],
        "swing": 0.0,
    },
}

GENRE_LABEL = {"pop": "流行 Pop", "edm": "电子 EDM", "rock": "摇滚 Rock",
               "lofi": "Lo-fi", "ballad": "抒情 Ballad"}

# 每种风格默认用哪件真乐器弹和弦（用户选了具体音色就以用户的为准）
CHORD_TIMBRE = {"pop": "piano", "edm": "epiano", "rock": "organ",
                "lofi": "rhodes", "ballad": "piano"}

# 可选的音色（前端下拉里列这些；没装的真乐器会自动退回钢琴 / 合成）
TIMBRE_LABEL = {
    "auto": "自动（按风格）",
    "piano": "原声钢琴",
    "epiano": "电钢 · Wurlitzer",
    "rhodes": "电钢 · Rhodes",
    "organ": "管风琴",
    "guitar": "电吉他",
    "marimba": "马林巴",
    "cello": "大提琴",
    "sax": "萨克斯",
    "erhu": "二胡",
    "tuba": "大号",
    "steeldrum": "钢鼓",
    "flute": "长笛",
    "cithara": "中世纪里拉琴",
    "ganjo": "班卓琴",
    "squidpipes": "风笛",
    "bass": "电贝斯",
}

# 各声部的自动挑法（按顺序取第一个装了的）
AUTO_PICK = {
    "chords": None,                                  # 走 CHORD_TIMBRE（按风格）
    "pad": ("cello", "organ", "rhodes", "piano"),
    "lead": ("flute", "sax", "erhu", "marimba", "steeldrum", "ganjo", "guitar",
             "squidpipes", "cithara", "epiano", "piano"),
    "bass": ("bass", "tuba"),
}


def _hz(midi: float) -> float:
    return 440.0 * 2.0 ** ((midi - 69.0) / 12.0)


def _t(n: int) -> np.ndarray:
    return np.arange(n, dtype=np.float32) / SR


def _one_pole_lp(x: np.ndarray, cutoff: float) -> np.ndarray:
    a = float(np.exp(-2.0 * np.pi * cutoff / SR))
    y = np.empty_like(x)
    acc = 0.0
    for i in range(x.shape[0]):
        acc = a * acc + (1.0 - a) * x[i]
        y[i] = acc
    return y


def _lp_fast(x: np.ndarray, cutoff: float) -> np.ndarray:
    if x.shape[0] > 20000:
        return _fft_lp(x, cutoff)
    return _one_pole_lp(x, cutoff)


def _fft_lp(x: np.ndarray, cutoff: float) -> np.ndarray:
    n = 1 << int(np.ceil(np.log2(max(2, x.shape[0]))))
    X = np.fft.rfft(x, n=n)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    X *= 1.0 / (1.0 + (f / cutoff) ** 4)
    return np.fft.irfft(X, n=n)[: x.shape[0]].astype(np.float32)


# ---------------------------------------------------------------- 打击乐

def _kick() -> np.ndarray:
    n = int(0.55 * SR)
    t = _t(n)
    f = 46.0 + 96.0 * np.exp(-t * 36.0)
    ph = 2.0 * np.pi * np.cumsum(f) / SR
    body = np.sin(ph) * np.exp(-t * 7.0)
    click = RNG.standard_normal(n).astype(np.float32) * np.exp(-t * 150.0) * 0.22
    return (body * 0.95 + click).astype(np.float32)


def _snare() -> np.ndarray:
    n = int(0.32 * SR)
    t = _t(n)
    noise = RNG.standard_normal(n).astype(np.float32)
    noise = np.diff(noise, prepend=0.0) * 0.5 + noise * 0.5
    body = (0.5 * np.sin(2 * np.pi * 186 * t) + 0.22 * np.sin(2 * np.pi * 335 * t)) * np.exp(-t * 26.0)
    return (body + noise * np.exp(-t * 19.0) * 0.7).astype(np.float32)


def _hat(open_: bool = False) -> np.ndarray:
    dur = 0.22 if open_ else 0.075
    n = int(dur * SR)
    t = _t(n)
    noise = RNG.standard_normal(n).astype(np.float32)
    hp = np.diff(noise, prepend=0.0)
    return (hp * np.exp(-t * (16.0 if open_ else 62.0)) * 0.22).astype(np.float32)


def _clap() -> np.ndarray:
    n = int(0.3 * SR)
    t = _t(n)
    sig = np.zeros(n, dtype=np.float32)
    for off, g in ((0.0, 1.0), (0.011, 0.7), (0.023, 0.5)):
        k = int(off * SR)
        tt = t[: n - k]
        sig[k:] += RNG.standard_normal(n - k).astype(np.float32) * np.exp(-tt * 55.0) * g
    return (np.diff(sig, prepend=0.0) * 0.6).astype(np.float32)


# ---------------------------------------------------------------- 音高乐器
#
# 三个音色都做了"往真实乐器靠"的处理：
#   bass  → 锯齿波堆叠 + 次低频 + tanh 饱和 + 跟随音高的低通，听感接近电贝斯；
#   chords→ FM 电钢（调制器按指数衰减），带轻微失谐与二次谐波，比正弦堆更像键盘；
#   arp   → Karplus-Strong 拨弦物理模型（噪声激励 + 延迟线低通反馈），比正弦更"有弦"。

def _bass_note(midi: float, dur: float, gain: float = 1.0) -> np.ndarray:
    n = max(1, int(dur * SR))
    t = _t(n)
    f = _hz(midi)
    sig = np.zeros(n, dtype=np.float32)
    kmax = int(min(24, max(1, 6000.0 // max(1.0, f))))
    for k in range(1, kmax + 1):
        if k % 2 == 0 and k > 8:
            continue
        sig += (np.sin(2 * np.pi * f * k * t + k * 0.5) * (1.0 / k ** 1.05)).astype(np.float32)
    sig = _fft_lp(sig, float(max(320.0, min(1800.0, f * 9.0))))
    sig += (np.sin(2 * np.pi * f * t) * 0.75).astype(np.float32)     # 次低频
    sig += (np.sin(2 * np.pi * f * 2 * t) * 0.25 * np.exp(-t * 9.0)).astype(np.float32)  # 拨片点击
    sig = np.tanh(sig * 1.5).astype(np.float32)
    env = np.minimum(1.0, t / 0.006) * (0.72 + 0.28 * np.exp(-t * 5.0))
    rel = np.clip((dur - t) / 0.03, 0, 1) if dur > 0.05 else np.ones_like(t)
    return (sig * env * rel * gain * 0.75).astype(np.float32)


def _pad_note(midi: float, dur: float, gain: float = 1.0) -> np.ndarray:
    n = max(1, int((dur + 0.4) * SR))
    t = _t(n)
    f = _hz(midi)
    # FM 电钢：调制指数随时间快速衰减，起音有"叮"，尾巴是干净的正弦
    idx = 0.22 + 2.8 * np.exp(-t * 7.5)
    car = np.sin(2 * np.pi * f * t + idx * np.sin(2 * np.pi * f * 2.0 * t + 0.3))
    car += 0.45 * np.sin(2 * np.pi * f * 1.0032 * t + 0.4)          # 轻微失谐 → 合唱感
    car += 0.30 * np.sin(2 * np.pi * f * 2.0 * t + 0.9) * np.exp(-t * 2.4)
    sig = _fft_lp(car.astype(np.float32), 3800.0)
    env = np.minimum(1.0, t / 0.045)
    env = env * np.where(t < dur, 1.0, np.exp(-(t - dur) * 5.0))
    env = env * (0.72 + 0.28 * np.exp(-t * 2.0))
    return (sig * env * 0.26 * gain).astype(np.float32)


def _pluck_note(midi: float, dur: float, gain: float = 1.0) -> np.ndarray:
    """Karplus-Strong：噪声激励 + 长度为一个周期的延迟线 + 一阶低通反馈。"""
    f = _hz(midi)
    n = max(1, int((dur + 0.25) * SR))
    N = max(2, int(round(SR / f)))
    buf = RNG.standard_normal(N).astype(np.float32)
    buf -= buf.mean()
    out = np.empty(n, dtype=np.float32)
    decay = 0.9955 - 0.000002 * f
    for i in range(0, n, N):
        m = min(N, n - i)
        out[i:i + m] = buf[:m]
        # 块级反馈：相邻样本平均（一阶低通）+ 衰减，等价于逐样本迭代但快 N 倍
        buf = ((0.5 * (buf + np.roll(buf, -1))) * decay).astype(np.float32)
    t = _t(n)
    env = np.exp(-t * 1.1) * np.minimum(1.0, t / 0.002)
    return (out * env * 0.55 * gain).astype(np.float32)


# ---------------------------------------------------------------- 和弦解析

def parse_roman(token: str) -> dict | None:
    tok = token.strip().replace(" ", "")
    if not tok:
        return None
    acc = 0
    # 先剥掉升降号，否则 "bVII" 的首字符 "b" 会被误判成小写（小三和弦）
    while tok and tok[0] in "#b":
        acc += 1 if tok[0] == "#" else -1
        tok = tok[1:]
    if not tok:
        return None
    seventh = tok.endswith("7")
    dim = tok.endswith("°") or tok.endswith("o")
    minor = tok[:1].islower()
    core = tok.replace("7", "").replace("°", "").replace("o", "").upper()
    deg = ROMAN.get(core)
    if not deg:
        return None
    return {"degree": deg, "acc": acc, "seventh": seventh, "dim": dim,
            "minor": minor}


def chord_notes(spec: dict, key_pc: int, scale: list[int]) -> list[int]:
    """把罗马数字转成具体音高（MIDI）。

    自然音级按音阶取三度/五度（C 大调的 vi 自然是小三和弦）；
    带升降号的变化和弦（bVII / bIII …）用调式外和弦，按大小写决定大小三度，
    否则 bVII 会算出 Bb-Db 这种非三度叠置的音簇。
    """
    deg = spec["degree"] - 1

    def deg_note(k: int) -> int:
        return 48 + key_pc + scale[k % 7] + 12 * (k // 7)

    root = deg_note(deg) + spec["acc"]
    if spec["acc"]:
        third = 3 if spec["minor"] else 4
        fifth = 6 if spec["dim"] else 7
        seventh = 10 if spec["minor"] else 11
    else:
        base = deg_note(deg)
        third = deg_note(deg + 2) - base
        fifth = deg_note(deg + 4) - base
        seventh = deg_note(deg + 6) - base
        # 大小写只做"降低三度/五度"的修正；自然音级本来就是小三度时不再重复压低
        if spec["minor"] and third >= 4:
            third -= 1
        if spec["dim"] and fifth >= 7:
            fifth -= 1

    out = [root, root + third, root + fifth]
    if spec["seventh"]:
        out.append(root + seventh)
    return out


def parse_progression(text: str, key_pc: int, scale: list[int]) -> list[list[int]]:
    tokens = [t for t in text.replace(",", " ").replace("|", " ").replace("-", " ").split() if t]
    chords = []
    for tk in tokens:
        spec = parse_roman(tk)
        if spec:
            chords.append(chord_notes(spec, key_pc, scale))
    if not chords:
        chords = [chord_notes(s, key_pc, scale) for s in
                  (parse_roman("I"), parse_roman("V"), parse_roman("vi"), parse_roman("IV"))]
    return chords


# ---------------------------------------------------------------- 主流程

def _steps_from(groove: dict, key: str, thresh: float,
                ensure: tuple[int, ...] = (), limit: int = 0,
                local: bool = False) -> list[int] | None:
    """把"每小节 16 格强弱"变成具体的触发格。给出 groove 就该跟原曲一个律动，
    而不是照风格模板硬来。local=True 时只取局部峰（和弦切分不要落在相邻两格上）。"""
    v = (groove or {}).get(key)
    if not v or len(v) != 16:
        return None
    arr = np.asarray(v, dtype=np.float64)
    peak = float(arr.max())
    if peak <= 0:
        return None
    arr = arr / peak
    steps = [i for i in range(16) if arr[i] >= thresh]
    if local and steps:
        steps = [i for i in steps
                 if arr[i] >= arr[(i - 1) % 16] and arr[i] >= arr[(i + 1) % 16]]
    for e in ensure:
        if e not in steps:
            steps.append(e)
    steps = sorted(set(steps))
    if limit and len(steps) > limit:            # 太密就只留最强的几格
        order = sorted(steps, key=lambda i: -arr[i])[:limit]
        steps = sorted(order)
    return steps or None


def arrange(bpm: float, key: str, scale_name: str, genre: str, bars: int,
            progression: str, parts: dict[str, bool],
            use_samples: bool = True, humanize: float = 0.35,
            use_instruments: bool = True, chords_inst: str = "auto",
            lead_inst: str = "auto", pad_inst: str = "auto",
            bass_inst: str = "auto", groove: dict | None = None,
            crash: bool = False, fill: bool = False, thin: bool = False) -> dict:
    key_pc = NOTES.get(key, 0)
    scale = SCALES.get(scale_name, SCALES["major"])
    pat = dict(PATTERNS.get(genre, PATTERNS["pop"]))
    # 原曲节奏指纹：不硬拿它替换鼓型（判错了会乱打），只用来
    #   ① 给鼓/贝斯做力度起伏（哪格更重就跟原曲一致）② 决定和弦切分砸在哪。
    acc = None
    g_chord = None
    if isinstance(groove, dict) and groove.get("steps") == 16 and groove.get("trust", True):
        # 相位差超过半格说明格子对不齐，硬搬只会把伴奏推到反拍上，这种就退回风格模板
        if abs(float(groove.get("shift") or 0.0)) <= 0.5:
            prof = np.asarray(groove.get("all") or [], dtype=np.float64)
            if prof.size == 16 and prof.max() > 0:
                acc = prof / prof.max()
                g_chord = _steps_from(groove, "all", 0.55, ensure=(0,), limit=4, local=True)
    prog = parse_progression(progression, key_pc, scale)
    hum = max(0.0, min(1.0, float(humanize)))

    spb = 60.0 / max(40.0, min(220.0, bpm))
    bar_dur = 4 * spb
    step = bar_dur / 16.0
    total = int((bars * bar_dur + 1.6) * SR)

    # humanize 用独立随机流：同样的参数 + 同样的种子 → 同样的结果（可复现）
    rng = np.random.default_rng(20261225 + int(bpm) * 7 + int(bars) * 13 + int(hum * 100))

    tracks = {k: np.zeros((total, 2), dtype=np.float32)
              for k in ("drums", "bass", "chords", "arp", "pad", "lead")}

    # ---- 真实乐器（多层采样）：装了就优先用，没装自动退回采样库 / 合成
    ins = {}
    if use_instruments:
        try:
            from . import instruments as _ins
            for iid in ("piano", "bass", "guitar", "drums",
                        "epiano", "rhodes", "organ", "cello", "marimba", "flute",
                        "sax", "erhu", "tuba", "steeldrum",
                        "cithara", "ganjo", "squidpipes"):
                got = _ins.get(iid)
                if got:
                    ins[iid] = got
        except Exception:
            ins = {}

    def _pick_id(choice: str, slot: str) -> str | None:
        """用户指定的音色（装了才用）→ 该声部的自动候选链 → 随便有哪个就用哪个。"""
        c = (choice or "auto").strip()
        if c and c != "auto" and c in ins:
            return c
        for iid in (AUTO_PICK.get(slot) or ()):
            if iid in ins:
                return iid
        return None

    # 和弦用哪件乐器：用户选了就用（没装自动退回），没选按风格
    chord_id = (chords_inst or "auto").strip()
    if chord_id == "auto" or chord_id not in ins:
        chord_id = CHORD_TIMBRE.get(genre, "piano")
    if chord_id not in ins:
        chord_id = "piano" if "piano" in ins else None
    # 铺底 / 旋律 / 低音也各有自动挑法与手选
    pad_id = _pick_id(pad_inst, "pad")
    lead_id = _pick_id(lead_inst, "lead")
    bass_id = _pick_id(bass_inst, "bass")

    kick, snare, hat, hat_o, clap = _kick(), _snare(), _hat(False), _hat(True), _clap()
    cym = _hat(True) * np.float32(0.9)                  # 没装真吊镲时的兜底：长开镲拉长
    src = {}
    if use_samples:
        try:
            from . import samples as _smp
            src = {"perc": _smp.counts()}
        except Exception:
            src = {}

    def jit(scale_sec: float) -> float:
        """时间抖动：hum=0 时严格在网格上，hum=1 时按 scale_sec 的标准差随机。"""
        return float(rng.normal(0.0, hum * scale_sec)) if hum > 0 else 0.0

    def vel(base: int, spread: int = 18) -> int:
        """力度：hum 越大起伏越明显（真乐器每个音都不一样）。"""
        return int(max(12, min(127, base + rng.normal(0.0, hum * spread))))

    def detune(spread_cents: float = 10.0) -> float:
        return float(rng.normal(0.0, hum * spread_cents)) if hum > 0 else 0.0

    def put(buf: np.ndarray, pos_sec: float, sig: np.ndarray, gain: float, pan: float = 0.0):
        i = int(max(0.0, pos_sec) * SR)
        if i >= total or i < 0:
            return
        j = min(total, i + sig.shape[0])
        seg = sig[: j - i] * gain
        l = np.sqrt((1.0 - pan) * 0.5)
        r = np.sqrt((1.0 + pan) * 0.5)
        if seg.ndim == 2:            # 立体声采样：保留原始左右，再按 pan 微调
            buf[i:j, 0] += seg[:, 0] * (l * 1.414)
            buf[i:j, 1] += seg[:, 1] * (r * 1.414)
        else:
            buf[i:j, 0] += seg * l * 1.414
            buf[i:j, 1] += seg * r * 1.414

    def hit(kind: str, fallback: np.ndarray, v: int = 100) -> np.ndarray | None:
        """优先用采样库里真实录音的 one-shot，没有就退回合成。返回 None 表示用 fallback。"""
        if not use_samples or not src.get("perc", {}).get(kind):
            return None
        try:
            from . import samples as _smp
            return _smp.perc(kind, rng, gain=(v / 100.0) ** 1.1)
        except Exception:
            return None

    def drum_hit(key: int, kind: str, fallback: np.ndarray, v: int,
                 dur: float | None = None, tail: float = 0.35) -> np.ndarray | None:
        """真套鼓优先（按 GM 键位触发一件鼓），没装就退回 one-shot / 合成。"""
        kit = ins.get("drums")
        if kit:
            try:
                y = kit.play(key, v, dur, rng, gain=1.0, pan=0.0, tail=tail)
                if y is not None:
                    return y
            except Exception:
                pass
        sig = hit(kind, fallback, v)
        return fallback if sig is None else sig

    def play(inst_id: str, midi: float, v: int, dur: float | None,
             gain: float, spread: float = 10.0) -> np.ndarray | None:
        inst = ins.get(inst_id)
        if not inst:
            return None
        try:
            return inst.play(midi, v, dur, rng, gain=gain,
                             detune_cents=detune(spread), pan=0.0)
        except Exception:
            return None

    def fit(inst_id: str | None, midi: float) -> float:
        """把音高挪进这件乐器的采样音域（长笛 60–96、大提琴 24–77、大号更低…），
        越界就整体移八度，避免变速采样把音色拉得不像话。"""
        inst = ins.get(inst_id or "")
        if not inst:
            return midi
        lo, hi = inst.keys
        while midi < lo:
            midi += 12
        while midi > hi:
            midi -= 12
        return midi

    # 节奏型里那个"格相位"要一起搬过去，否则鼓会比原曲早/晚几十毫秒
    goff = 0.0
    if g_chord is not None and isinstance(groove, dict):
        goff = float(groove.get("shift") or 0.0) * step

    # 和弦切分点：跟底鼓砸 + 反拍补两下；有原曲重音指纹就按原曲的重音砸
    if g_chord:
        chord_steps = sorted(set(list(g_chord) + [0]))[:5]
    else:
        chord_steps = sorted(set(list(pat["kick"]) + [6, 14]))[:6]
    if not chord_steps:
        chord_steps = [0, 8]

    def accent(s: int, base: float) -> float:
        """力度起伏：有原曲指纹就跟着原曲重音走（重的格更重），没有就正拍重反拍轻。"""
        if acc is not None and 0 <= s < 16:
            return base * (0.80 + 0.42 * float(acc[s]))
        return base * (1.0 if s % 4 == 0 else 0.86)

    for b in range(bars):
        t0 = b * bar_dur + goff
        chord = prog[b % len(prog)]
        root = chord[0] - 12

        # ---- 鼓组（真套鼓优先：GM 键位，Overhead 立体声保留原始声像）
        if parts.get("drums", True):
            for s in pat["kick"]:
                v = vel(int(accent(s, 108 if s == 0 else 96)), 12)
                sig = drum_hit(36, "kick", kick, v, dur=0.42, tail=0.30)
                put(tracks["drums"], t0 + s * step + jit(0.006),
                    sig, 1.30 if s == 0 else 1.18, pan=0.0)
            for s in pat["snare"]:
                v = vel(int(accent(s, 104)), 14)
                sig = drum_hit(38, "snare", snare, v, dur=0.40, tail=0.45)
                sw = pat["swing"] * step * (0.5 if s % 8 == 4 else 1.0)
                put(tracks["drums"], t0 + s * step + sw + jit(0.010),
                    sig, 1.62, pan=0.0)
            if b % 4 == 3 and not thin:
                v = vel(96, 10)
                sig = hit("clap", clap, v)
                put(tracks["drums"], t0 + 12 * step + jit(0.008),
                    clap if sig is None else sig, 0.72, pan=0.0)
            hat_steps = [s for s in pat["hat"] if (s % 4 == 0) or not thin]
            for i, s in enumerate(hat_steps):
                sw = pat["swing"] * step if (s % 4 == 0 and s % 8 != 0) else 0.0
                v = vel(84 if i % 2 else 70, 16)     # 正反拍本来就是轻重交替
                sig = drum_hit(42, "hat", hat, v, dur=0.16, tail=0.10)
                put(tracks["drums"], t0 + s * step + sw + jit(0.012),
                    sig, (0.98 if i % 2 else 0.72) * (0.86 if thin else 1.0), pan=0.0)
            if not thin:
                for s in pat["open"]:
                    v = vel(88, 12)
                    sig = drum_hit(46, "ohat", hat_o, v, dur=0.55, tail=0.55)
                    put(tracks["drums"], t0 + s * step + jit(0.010),
                        sig, 0.80, pan=0.0)
            if crash:                                   # 段落起点：吊镲铺开
                sig = drum_hit(49, "crash", cym, 104, dur=1.6, tail=1.8)
                put(tracks["drums"], t0 + jit(0.004), sig, 0.92, pan=0.06)
            # 过门：段落末小节最后一拍 16 分推进（逐小节渲染时 b%8 永远不成立，靠 fill 显式给）
            if fill or b % 8 == 7:
                seq = ((48, "htom"), (41, "ltom"), (38, "snare"), (38, "snare"))
                for i, s in enumerate((12, 13, 14, 15)):
                    key, kind = seq[i]
                    v = vel(int(76 + 10 * i), 8)         # 后两下更重，才有推进感
                    sig = drum_hit(key, kind, snare, v, dur=0.38, tail=0.40)
                    put(tracks["drums"], t0 + s * step + jit(0.010),
                        sig, 0.88 + 0.10 * i, pan=(0.0 if i < 2 else 0.08))

        # ---- 贝斯（电贝斯 / 大号，按音色选择）
        if parts.get("bass", True):
            for s in pat["bass"]:
                octave = 12 if (s in (10, 14) and genre in ("pop", "lofi")) else 0
                midi = root + octave
                if bass_id == "tuba":
                    midi = max(28, min(60, midi))     # 大号音域低，别飞出可用区
                midi = fit(bass_id, midi)
                sig = play(bass_id or "bass", midi, vel(int(accent(s, 100)), 14), step * 3.6, 0.85, spread=7)
                if sig is None and use_samples:
                    try:
                        from . import samples as _smp
                        sig = _smp.tonal("bass", midi, rng)
                    except Exception:
                        sig = None
                put(tracks["bass"], t0 + s * step + jit(0.008),
                    _bass_note(midi, step * 3.4) if sig is None else sig, 0.85)

        # ---- 和弦（按节奏切分砸出去，不再一小节一条长音；底下留一点轻押底）
        if parts.get("chords", True):
            strum = 0.004 + 0.020 * hum          # 和弦扫弦/手指不同时落下的错位
            # 拨弦类（班卓 / 里拉 / 马林巴 / 钢鼓 / 吉他）衰减快，RMS 天生比钢琴低 10 dB 左右，抬一点
            ck_gain = 1.35 if chord_id in ("ganjo", "cithara", "marimba", "steeldrum", "guitar") else 0.85
            for si, s in enumerate(chord_steps):
                nxt = chord_steps[si + 1] if si + 1 < len(chord_steps) else 16
                span = max(1.0, float(nxt - s))
                dur = min(bar_dur * 0.55, step * span * 1.10)
                gk = accent(s, 1.0)
                for i, midi in enumerate(chord):
                    pan = -0.35 if i % 2 == 0 else 0.35
                    sig = play(chord_id or "piano", midi, vel(int(90 * gk), 14),
                               dur, ck_gain * 0.88, spread=6)
                    if sig is None:
                        sig = _pad_note(midi, dur * 0.98) * np.float32(0.8)
                    put(tracks["chords"], t0 + s * step + i * strum + jit(0.004),
                        sig, 0.60 * gk, pan=pan)
            # 底下留一条很轻的长音当"押底"，只为了不空，不做主角
            for i, midi in enumerate(chord[:2]):
                sig = play(chord_id or "piano", midi, vel(62, 8), bar_dur * 1.0,
                           ck_gain * 0.42, spread=4)
                if sig is None:
                    sig = _pad_note(midi, bar_dur * 0.98)
                put(tracks["chords"], t0 + i * 0.010 + jit(0.004), sig, 0.20, pan=0.0)
            # 空气层：留一点点氛围采样垫在真乐器下面（压低，别糊掉切分）
            if use_samples:
                try:
                    from . import samples as _smp
                    tex = _smp.texture("pad", bar_dur, rng, gain=0.5)
                except Exception:
                    tex = None
                if tex is not None:
                    put(tracks["chords"], t0, tex, 0.07)

        # ---- 琶音（真吉他；没有就用分解和弦的钢琴）
        if parts.get("arp", True) and pat["arp"]:
            tones = [n + 12 for n in chord] + [n + 24 for n in chord[:2]]
            # 吉他那套库的音域是 33–89，超出就整体降八度，避免"变调采样"的音色畸变
            tones = [(n - 12 if n > 86 else n) for n in tones]
            for i, s in enumerate(pat["arp"]):
                midi = tones[i % len(tones)]
                pan = 0.45 if i % 2 else -0.45
                sig = play("guitar", midi, vel(96, 18), step * 1.8, 0.9, spread=9)
                if sig is None:
                    sig = play("piano", midi, vel(90, 18), step * 1.8, 0.9, spread=6)
                put(tracks["arp"], t0 + s * step + jit(0.012),
                    _pluck_note(midi, step * 1.6) if sig is None else sig, 0.72, pan=pan)

        # ---- 弦乐 / 风琴铺底：整小节长音（靠样本 loop 点延长），垫在下面补厚度
        if parts.get("pad", False):
            low = [n - 12 for n in chord[:2]] + [chord[0] + 7 - 12]
            # 大提琴/管风琴/Rhodes/钢琴本来就是铺底音色，0.42 够；
            # 萨克斯/二胡/长笛这类主奏乐器拿来当铺底会明显偏薄，抬一点电平补回来
            pad_gain = 0.42 if pad_id in (None, "cello", "organ", "rhodes", "piano") else 0.90
            for i, midi in enumerate(low):
                midi = max(36, min(84, midi))
                midi = fit(pad_id, midi)
                sig = play(pad_id, midi, vel(74, 10), bar_dur * 1.02, pad_gain, spread=4) \
                    if pad_id else None
                if sig is None:
                    sig = _pad_note(midi, bar_dur * 1.0) * np.float32(0.55)
                put(tracks["pad"], t0 + i * 0.012, sig, 0.55,
                    pan=(-0.25 if i % 2 == 0 else 0.25))

        # ---- 旋律线：和弦音 + 经过音，落在强拍附近（长笛 / 萨克斯 / 二胡 / 马林巴按选择）
        if parts.get("lead", False):
            top = [n + 12 for n in chord]
            top = [n if n <= 84 else n - 12 for n in top]
            shape = [0, 2, 1, 2, 0, 1, 2, 1]           # 和弦音序，末音回落到五度
            slots = (0, 3, 6, 8, 11, 14) if genre in ("pop", "ballad") else (0, 4, 8, 12)
            for k, s in enumerate(slots):
                midi = top[shape[k % len(shape)] % len(top)]
                if k % 4 == 3:                          # 每四拍补一个经过音
                    midi += 2 if genre != "rock" else -2
                midi = fit(lead_id, midi)
                dur_note = step * (5.2 if genre == "ballad" else 3.2)
                sig = play(lead_id, midi, vel(92, 14), dur_note, 0.55, spread=5) \
                    if lead_id else None
                if sig is None:
                    sig = _pluck_note(midi, dur_note * 0.9)
                put(tracks["lead"], t0 + s * step + jit(0.010), sig, 0.55,
                    pan=(0.12 if k % 2 else -0.12))

    # 统一刻度：按"四轨相加"的峰值留 1dB 余量，避免混音时削波
    if tracks:
        mix_peak = float(np.max(np.abs(sum(tracks.values()))))
        if mix_peak > 0.89:
            k = 0.89 / mix_peak
            for name in tracks:
                tracks[name] *= k

    # 只返回真正有内容的声部（例如 rock 没有琶音型时不再产出一条空轨）
    used = {k: v for k, v in tracks.items()
            if parts.get(k, True) and float(np.max(np.abs(v))) > 1e-6}
    if not used:
        raise ValueError("所有声部都没有可用内容（检查风格与声部选择）")
    return {"tracks": used, "bar_dur": bar_dur, "bpm": bpm, "bars": bars,
            "genre": genre, "key": key, "scale": scale_name, "progression": progression,
            "humanize": hum, "instruments": sorted(ins), "groove": bool(g_chord)}


PART_LABEL = {"drums": "鼓组", "bass": "贝斯", "chords": "和弦铺底", "arp": "琶音",
              "pad": "弦乐铺底", "lead": "旋律线"}

