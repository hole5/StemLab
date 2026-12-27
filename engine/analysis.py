"""原曲分析：速度 / 拍位 / 调性 / 每小节和弦 / 段落能量。

纯 numpy 实现（项目里没有 librosa，也不打算加），思路是经典的：
1. 单声道 22.05 kHz，STFT → 幅度谱；
2. 谱通量（spectral flux）→ onset 包络；
3. onset 包络自相关找周期（60–200 BPM），再用"脉冲串与包络的相关"定相位；
4. chroma（12 个音级能量）→ Krumhansl 调性模板判调；
5. 每小节 chroma 与 24 个三和弦模板匹配 → 每小节和弦 → 罗马数字；
6. 每小节 RMS 能量 → 平滑 → 分成 2~3 档，作为段落（主歌 / 副歌）标记。

只求"够用且快"：一首 4 分钟的歌在 CPU 上 2~5 秒出结果。
"""
from __future__ import annotations

import numpy as np

SR_AN = 22050
HOP = 256          # 约 11.6 ms 一帧
NFFT = 2048
FPS = SR_AN / HOP  # 帧率 ≈ 86.13

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Krumhansl-Kessler 调性轮廓
_MAJ_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09,
                         2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MIN_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53,
                         2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


# ------------------------------------------------------------------ 基础
def _mono(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    return x.mean(axis=1) if x.ndim == 2 else x


def _resample(x: np.ndarray, sr: int, target: int = SR_AN) -> np.ndarray:
    if sr == target:
        return x.astype(np.float32, copy=False)
    n = int(round(len(x) * target / sr))
    t_in = np.arange(len(x), dtype=np.float64)
    t_out = np.linspace(0.0, len(x) - 1.0, n)
    return np.interp(t_out, t_in, x).astype(np.float32)


def _stft_mag(x: np.ndarray) -> np.ndarray:
    """返回 (帧数, NFFT/2+1) 的幅度谱。用 stride 分帧，避免 Python 循环。"""
    win = np.hanning(NFFT).astype(np.float32)
    if len(x) < NFFT:
        x = np.pad(x, (0, NFFT - len(x)))
    n_frames = 1 + (len(x) - NFFT) // HOP
    idx = np.arange(NFFT)[None, :] + HOP * np.arange(n_frames)[:, None]
    frames = x[idx] * win
    spec = np.fft.rfft(frames, axis=1)
    return np.abs(spec).astype(np.float32)


def _log_mag(S: np.ndarray, floor: float = 1e-6) -> np.ndarray:
    return np.log1p(S / floor)


def energy_onset(xa: np.ndarray) -> tuple[np.ndarray, int]:
    """时域能量 onset（1 ms 一格）：STFT 谱通量有约一个窗长(≈80 ms)的前视偏差，
    精定拍位用它来校正。返回 (包络, 每帧样本数)。"""
    step = max(1, int(SR_AN / 1000.0))
    n = len(xa) // step
    if n < 4:
        return np.zeros(4, dtype=np.float32), step
    a = np.abs(xa[: n * step]).reshape(n, step).max(axis=1)
    d = np.diff(a, prepend=a[:1])
    env = np.maximum(d, 0.0).astype(np.float32)
    if env.size > 5:                        # 5 ms 平滑
        k = np.ones(5, dtype=np.float32) / 5.0
        env = np.convolve(env, k, mode="same").astype(np.float32)
    return env, step


# ------------------------------------------------------------------ 速度
def onset_envelope(S: np.ndarray) -> np.ndarray:
    """谱通量：只取能量增加的部分，再按帧做一次轻平滑。"""
    L = _log_mag(S)
    diff = np.diff(L, axis=0)
    flux = np.maximum(diff, 0.0).sum(axis=1)
    flux = np.concatenate([[0.0], flux]).astype(np.float32)
    if flux.size > 3:                       # 3 帧滑动平均，压掉毛刺
        k = np.ones(3, dtype=np.float32) / 3.0
        flux = np.convolve(flux, k, mode="same").astype(np.float32)
    m = float(flux.mean())
    s = float(flux.std()) or 1.0
    return (flux - m) / s


def estimate_tempo(oe: np.ndarray) -> tuple[float, float]:
    """自相关找拍周期 → BPM。返回 (bpm, 置信度 0~1)。"""
    if oe.size < 32:
        return 96.0, 0.0
    e = oe - oe.mean()
    ac = np.correlate(e, e, mode="full")[e.size - 1:]
    ac = ac / (ac[0] + 1e-9)
    lo_lag = int(FPS * 60.0 / 200.0)        # 200 BPM
    hi_lag = int(FPS * 60.0 / 60.0)         # 60 BPM
    hi_lag = min(hi_lag, ac.size - 2)
    if hi_lag <= lo_lag + 2:
        return 96.0, 0.0
    seg = ac[lo_lag:hi_lag]
    # 谐波增强：把 2 倍、3 倍周期的相关也加进来，避免锁到半拍/双拍
    score = seg.copy()
    for mult, w in ((2, 0.5), (3, 0.25), (4, 0.12)):
        lag2 = (np.arange(lo_lag, hi_lag) * mult)
        ok = lag2 < ac.size
        score[ok] += w * ac[lag2[ok]]
    lag = lo_lag + int(np.argmax(score))
    bpm = 60.0 * FPS / lag
    # 折到 70~160 的常用区间（太慢的会当成半速）
    while bpm < 70.0:
        bpm *= 2.0
    while bpm > 172.0:
        bpm /= 2.0
    conf = float(np.clip((score.max() - np.median(score)) * 3.0, 0.0, 1.0))
    return float(bpm), conf


def beat_phase(oe: np.ndarray, bpm: float) -> tuple[int, float]:
    """在给定 BPM 下找拍网格相位（帧偏移）。返回 (phase_frames, 强度)。"""
    period = FPS * 60.0 / max(bpm, 1e-6)
    n = int(np.floor((oe.size - 1) / period))
    if n < 2:
        return 0, 0.0
    best_p, best_v = 0, -1e9
    for p in range(int(round(period))):
        idx = np.round(p + period * np.arange(n)).astype(int)
        idx = idx[idx < oe.size]
        v = float(oe[idx].mean())
        if v > best_v:
            best_v, best_p = v, p
    # 每拍 ±10% 周期内微调到最近的包络峰，让鼓点更贴
    return best_p, best_v


def beat_times(oe: np.ndarray, bpm: float, phase: int,
               eon: np.ndarray | None = None, eon_step: int = 44) -> np.ndarray:
    """拍位时间（帧号）。

    关键是"刚性网格 + 全局精修"，不要逐拍去追包络峰：逐拍追峰（人声、军鼓、混响
    都会抢峰）会让拍间距抖到 ±100 ms，后面按小节切 window 判和弦就全糊在一起了。
    做法：先用自相关给的周期建刚性网格，再用时域能量包络在 ±120 ms 内找**整条网格
    平移量**（谱通量峰比真实起音早约一个窗长 ≈93 ms，这一步把偏差修掉）；
    最后按 16 拍一块修正一点慢速漂移，块间线性插值，既贴拍又保持平滑。"""
    period = FPS * 60.0 / max(bpm, 1e-6)
    if period < 4 or oe.size < period * 2:
        return np.array([int(round(phase))], dtype=int)
    n = int(np.floor((oe.size - 1 - phase) / period)) + 1
    if n < 2:
        return np.array([int(round(phase))], dtype=int)
    grid = phase + period * np.arange(n)

    def eon_at(t_frames: np.ndarray, shift: float) -> float:
        if eon is None or eon.size == 0:
            return 0.0
        ms = np.round((t_frames / FPS + shift) * 1000.0).astype(int)
        ms = ms[(ms >= 0) & (ms < eon.size)]
        return float(eon[ms].mean()) if ms.size else 0.0

    # ① 全局平移精修
    best_s, best_v = 0.0, -1e9
    for s_ms in np.arange(-120.0, 121.0, 2.0):
        v = eon_at(grid, s_ms / 1000.0)
        if v > best_v:
            best_v, best_s = v, s_ms / 1000.0
    grid = grid + best_s * FPS

    # ② 每 16 拍修一次慢速漂移，块间线性插值
    if eon is not None and eon.size and n >= 48:
        block = 16
        shifts, centers = [], []
        for s in range(0, n, block):
            e = min(n, s + block)
            seg = grid[s:e]
            bb, bv = 0.0, -1e9
            for d_ms in np.arange(-45.0, 46.0, 5.0):
                v = eon_at(seg, d_ms / 1000.0)
                if v > bv:
                    bv, bb = v, d_ms / 1000.0
            shifts.append(bb)
            centers.append(0.5 * (seg[0] + seg[-1]) / FPS)
        shifts = np.array(shifts)
        k = np.ones(3) / 3.0                     # 相邻块平滑，避免台阶
        if shifts.size >= 3:
            shifts = np.convolve(shifts, k, mode="same")
        centers = np.array(centers)
        per_beat = np.interp(grid / FPS, centers, shifts)
        grid = grid + per_beat * FPS

    beats = np.round(grid).astype(int)
    beats = beats[(beats >= 0) & (beats < oe.size)]
    return np.unique(beats)


def downbeat_offset(beats: np.ndarray, S: np.ndarray, beats_per_bar: int = 4,
                    chroma: np.ndarray | None = None) -> int:
    """4 个相位里挑一个当"第一拍"。

    两个依据：① 低频能量（底鼓常在小节头）；② 和声变化（换和弦通常发生在小节头，
    对只有和弦/没有鼓的歌尤其管用）。两者归一后相加比。"""
    if beats.size < beats_per_bar:
        return 0
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR_AN)
    low = (freqs > 35) & (freqs < 160)
    low_e = S[:, low].sum(axis=1)
    low_e = low_e / (float(low_e.mean()) + 1e-9)
    period = int(np.median(np.diff(beats))) if beats.size > 1 else 4
    bar = max(2, period * beats_per_bar)
    best_k, best_v = 0, -1e9
    for k in range(beats_per_bar):
        idx = beats[k::beats_per_bar]
        if idx.size == 0:
            continue
        acc, cnt = 0.0, 0
        for j in idx:
            a = max(0, j - 1)
            b = min(low_e.size, j + max(2, period // 2))
            if b > a:
                acc += float(low_e[a:b].max())
                cnt += 1
        v = acc / max(1, cnt)
        if chroma is not None and chroma.shape[0] > bar * 2:
            sims = []
            for j in idx:
                p0, p1 = int(j) - bar, int(j)
                c0, c1 = int(j), int(j) + bar
                if p0 < 0 or c1 > chroma.shape[0]:
                    continue
                m0 = chroma[p0:p1].mean(axis=0)
                m1 = chroma[c0:c1].mean(axis=0)
                m0 = m0 / (np.linalg.norm(m0) + 1e-9)
                m1 = m1 / (np.linalg.norm(m1) + 1e-9)
                sims.append(1.0 - float(m0 @ m1))
            if sims:
                v += 9.0 * float(np.mean(sims))
        if v > best_v:
            best_v, best_k = v, k
    return best_k


# ------------------------------------------------------------------ 音高内容
def chroma_from_spec(S: np.ndarray, lo: float = 55.0, hi: float = 2200.0) -> np.ndarray:
    """(帧数, NFFT/2+1) → (帧数, 12) 音级能量。

    按 bin 频率折成半音再按音级求和。试过"谐波求和"版本，在真混音（鼓+失真+混响）
    上反而把所有小节糊成同一个和弦——宽带成分被 5 次谐波摊到 12 个音级上，
    小节之间的差别就没了。纯 bin 折叠虽然低频分辨率粗，但更能保留小节之间的差异。"""
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR_AN)
    band = (freqs >= lo) & (freqs <= hi) & (freqs > 0)
    f = freqs[band]
    midi = 69.0 + 12.0 * np.log2(np.maximum(f, 1e-6) / 440.0)
    semi = np.round(midi).astype(int)
    w = S[:, band].astype(np.float32)
    out = np.zeros((S.shape[0], 12), dtype=np.float32)
    for k in range(12):
        m = np.mod(semi, 12) == k
        if np.any(m):
            out[:, k] = w[:, m].sum(axis=1)
    return out


def detect_key(chroma_mean: np.ndarray) -> tuple[str, str, float]:
    """Krumhansl 模板相关 → (key, scale, 置信度)。"""
    v = np.asarray(chroma_mean, dtype=np.float64)
    if v.sum() <= 0:
        return "C", "major", 0.0
    v = v / v.sum()
    best = ("C", "major", -9.0)
    for root in range(12):
        for scale, prof in (("major", _MAJ_PROFILE), ("minor", _MIN_PROFILE)):
            p = np.roll(prof, root)
            p = p / p.sum()
            c = float(np.corrcoef(v, p)[0, 1])
            if c > best[2]:
                best = (NOTE_NAMES[root], scale, c)
    return best[0], best[1], float(np.clip(best[2], 0.0, 1.0))


def groove_profile(S: np.ndarray, beats: np.ndarray, bar_frames: float,
                   n_bars: int, first_beat: float | None = None) -> dict:
    """把原曲打成"每小节 16 格"的节奏型：底鼓 / 军鼓 / 踩镲 / 重音 各自落在哪几格。

    做法：分频段算谱通量 → 减去滑动均值（只留"突然起来"的那一下，去掉混音底噪和拖尾）
    → 按第一拍 + 小节长度把每格取平均、跨小节再平均 → 每段归一到 0~1。
    生成伴奏时按这份"节奏指纹"落鼓、走贝斯、砸和弦切分，伴奏才会跟原曲同一个律动，
    而不是一条从头铺到尾的长音。"""
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR_AN)
    bands = {"kick": (30.0, 160.0), "snare": (180.0, 3200.0),
             "hat": (5000.0, 10500.0), "all": (40.0, 3000.0)}
    L = _log_mag(S)
    diff = np.maximum(np.diff(L, axis=0), 0.0)
    diff = np.concatenate([np.zeros((1, diff.shape[1]), dtype=np.float32), diff], axis=0)
    flux = {}
    for name, (lo, hi) in bands.items():
        m = (freqs >= lo) & (freqs <= hi)
        v = diff[:, m].sum(axis=1).astype(np.float64)
        if v.size > 9:
            # 滑动均值当"底噪水平"：减掉之后只有真正的起音是正的，拖尾被抹平
            win = 41
            pad = win // 2
            ext = np.pad(v, (pad, pad), mode="edge")
            base = np.convolve(ext, np.ones(win) / win, mode="same")[pad:pad + v.size]
            v = np.maximum(v - base, 0.0)
        flux[name] = v

    step = max(1.0, bar_frames / 16.0)
    # 必须从小节线起算（不是从"随便一个拍"起算），否则整份节奏型会整体偏几格
    t0 = float(first_beat) if first_beat is not None else (float(beats[0]) if beats.size else 0.0)

    def acc_at(shift_steps: float) -> dict:
        acc = {k: np.zeros(16, dtype=np.float64) for k in bands}
        used = 0
        for b in range(max(0, n_bars)):
            base = t0 + b * bar_frames + shift_steps * step
            if base + bar_frames >= S.shape[0] or base < 0:
                continue
            used += 1
            for s in range(16):
                a = int(base + s * step)
                c = int(min(S.shape[0], base + (s + 1) * step))
                if c <= a:
                    continue
                for k in bands:
                    acc[k][s] += float(flux[k][a:c].mean())
        return {k: (v / max(1, used)) for k, v in acc.items()}

    def sharp(prof: dict) -> float:
        v = prof["all"]
        lo, hi = float(v.min()), float(v.max())
        v = (v - lo) / max(1e-6, hi - lo)
        return float(np.sum(v ** 2))                 # 越"格是格、空是空"越大

    # 微调：谱通量比真实起音早看约 0.1 s（一个窗长/2），小节线也常差小半格。
    # 扫一遍 ±1 格找最"锐"的相位，让每一格真正吃掉一下起音。
    best_shift, best_prof, best_score = 0.0, acc_at(0.0), -1.0
    for i in range(-16, 17):
        sh = i / 16.0
        prof = acc_at(sh)
        sc = sharp(prof)
        if sc > best_score + 1e-9:
            best_shift, best_prof, best_score = sh, prof, sc
    if not best_prof or float(np.max(best_prof["all"])) <= 0:
        return {}
    out = {}
    for k, v in best_prof.items():
        lo, hi = float(v.min()), float(v.max())
        rng = max(1e-6, hi - lo)
        out[k] = [round(float((x - lo) / rng), 3) for x in v]
    # 密度：原曲有多少格"明显有东西"（0~1），生成时可据此决定铺多满
    dens = float(np.mean(np.array(out["all"]) > 0.45))
    out["density"] = round(dens, 3)
    out["steps"] = 16
    out["shift"] = round(best_shift, 3)              # 单位：16 分音符格
    # 可信度：起伏够大才拿它去指挥鼓组；糊成一片就退回风格模板，免得乱打
    arr = np.asarray(out["all"], dtype=np.float64)
    contrast = float(np.percentile(arr, 75) - np.percentile(arr, 25))
    out["trust"] = bool(contrast >= 0.30 and 0.08 <= dens <= 0.9)
    return out


def _chord_templates() -> list[tuple[int, str, np.ndarray]]:
    tpl = []
    for root in range(12):
        for quality, intervals in (("", (0, 4, 7)), ("m", (0, 3, 7))):
            v = np.zeros(12, dtype=np.float64)
            for i in intervals:
                v[(root + i) % 12] = 1.0
            # 五度给点权重，三音给多一点：让大三/小三区分更稳
            v[root] *= 1.15
            v[(root + intervals[1]) % 12] *= 1.10
            tpl.append((root, quality, v / np.linalg.norm(v)))
    return tpl


_CHORDS = _chord_templates()


def chord_per_segment(chroma_seg: np.ndarray, key_pc: int | None = None,
                      scale: str | None = None) -> tuple[int, str, float]:
    """一段 chroma 平均后匹配三和弦模板。返回 (根音 pc, 质量, 得分)。

    给了调性就先只看调内和弦（流行歌 95% 是调内的），调内全都弱才放开看全部 24 个。"""
    v = np.asarray(chroma_seg, dtype=np.float64)
    if v.sum() <= 0:
        return 0, "", 0.0
    v = v / np.linalg.norm(v)

    def best_of(cands):
        best = (0, "", -1.0)
        for root, quality, t in cands:
            s = float(np.dot(v, t))
            extra = float(v[[k for k in range(12) if t[k] == 0]].sum())
            s -= 0.25 * extra
            if s > best[2]:
                best = (root, quality, s)
        return best

    if key_pc is not None:
        if scale == "minor":
            degrees = [(0, "m"), (2, ""), (3, ""), (5, "m"), (7, "m"), (8, ""), (10, "")]
        else:
            degrees = [(0, ""), (2, "m"), (4, "m"), (5, ""), (7, ""), (9, "m"), (11, "")]
        allowed = {((key_pc + d) % 12, q) for d, q in degrees}
        cands = [t for t in _CHORDS if (t[0], t[1]) in allowed]
        r = best_of(cands)
        if r[2] >= 0.35:
            return r
    return best_of(_CHORDS)


_DEGREE_MAJOR = {0: "I", 2: "II", 4: "III", 5: "IV", 7: "V", 9: "VI", 11: "VII"}
_DEGREE_MINOR = {0: "I", 2: "II", 3: "III", 5: "IV", 7: "V", 8: "VI", 10: "VII"}


def roman_of(root_pc: int, quality: str, key_pc: int, scale: str) -> str:
    """把和弦转成罗马数字（小写=小三和弦，加 b 表示调外音）。"""
    deg = (root_pc - key_pc) % 12
    table = _DEGREE_MAJOR if scale == "major" else _DEGREE_MINOR
    base = table.get(deg)
    if base is None:
        # 调外：找最近的级数并加降号/升号
        near = min(table, key=lambda d: min((deg - d) % 12, (d - deg) % 12))
        diff = ((deg - near + 6) % 12) - 6      # -6..5
        base = ("b" if diff < 0 else "#") + table[near]
    return base.lower() if quality == "m" else base


# ------------------------------------------------------------------ 段落
def section_map(rms_db: np.ndarray) -> list[dict]:
    """每小节能量 → 2~3 档段落标签，合并相邻同档。"""
    n = len(rms_db)
    if n == 0:
        return []
    v = np.asarray(rms_db, dtype=np.float64)
    if n >= 5:                                  # 3 小节平滑
        k = np.ones(3) / 3.0
        v = np.convolve(v, k, mode="same")
    if n < 4:
        return [{"startBar": 0, "endBar": n, "level": "A", "rmsDb": round(float(v.mean()), 1)}]
    # k-means（2 类，几轮迭代就够）
    c0, c1 = float(np.percentile(v, 25)), float(np.percentile(v, 75))
    for _ in range(8):
        lab = np.abs(v - c0) <= np.abs(v - c1)
        if lab.all() or (~lab).all():
            break
        c0, c1 = float(v[lab].mean()), float(v[~lab].mean())
    lab = np.abs(v - c0) <= np.abs(v - c1)
    if abs(c1 - c0) < 3.0:                       # 差别太小就当成一段
        return [{"startBar": 0, "endBar": n, "level": "A", "rmsDb": round(float(v.mean()), 1)}]
    out, cur, start = [], lab[0], 0
    for i in range(1, n):
        if lab[i] != cur:
            out.append({"startBar": start, "endBar": i,
                        "level": "A" if cur else "B",
                        "rmsDb": round(float(v[start:i].mean()), 1)})
            cur, start = lab[i], i
    out.append({"startBar": start, "endBar": n,
                "level": "A" if cur else "B", "rmsDb": round(float(v[start:n].mean()), 1)})
    for s in out:                                # A 段（能量低）叫主歌，B 段叫副歌
        s["label"] = "主歌" if s["level"] == "A" else "副歌"
    return out


# ------------------------------------------------------------------ 主入口
def analyze(x: np.ndarray, sr: int, max_sec: float = 300.0) -> dict:
    x = _mono(x)
    if max_sec and len(x) / sr > max_sec:
        x = x[: int(max_sec * sr)]
    dur = len(x) / float(sr)
    xa = _resample(x, sr)
    if xa.size < NFFT * 4:
        raise ValueError("音频太短，无法分析")
    # 前面补一个窗长的静音再算：否则"第 0 秒正好落一拍"的歌，首帧差分为 0，
    # 第一拍会被漏掉，整条拍网格就往后退一拍。补完再把帧号减回去。
    SHIFT = NFFT // HOP
    xap = np.concatenate([np.zeros(NFFT, dtype=xa.dtype), xa])
    S = _stft_mag(xap)
    oe = onset_envelope(S)
    eon, eon_step = energy_onset(xap)
    bpm, conf = estimate_tempo(oe)
    phase, phase_str = beat_phase(oe, bpm)
    beats_p = beat_times(oe, bpm, phase, eon=eon, eon_step=eon_step)
    if beats_p.size < 4:
        raise ValueError("找不到稳定的节拍")
    chroma_p = chroma_from_spec(S)                    # 55–2200 Hz：和弦 / 旋律
    bass_p = chroma_from_spec(S, lo=40.0, hi=260.0)   # 40–260 Hz：贝斯线定根音
    db_off = downbeat_offset(beats_p, S, 4, chroma=chroma_p)
    first_beat = int(beats_p[db_off]) - SHIFT if db_off < beats_p.size else int(beats_p[0]) - SHIFT
    beats = np.clip(beats_p - SHIFT, 0, None)
    S = S[SHIFT:]
    chroma = chroma_p[SHIFT:]
    bass_ch = bass_p[SHIFT:]
    first_beat = max(0, first_beat)
    bar_frames = float(np.median(np.diff(beats))) * 4.0 if beats.size > 1 else FPS * 2.0
    if bar_frames <= 0:
        bar_frames = FPS * 60.0 / bpm * 4.0
    # 把起点收进"第一个小节线"里：挑中的小节相位可能落在第 5、9 小节，
    # 往前整小节对齐到最靠近 0 秒的那条小节线，配乐才会从歌的第一小节开始铺。
    while first_beat - bar_frames >= -0.25 * bar_frames:
        first_beat -= bar_frames
    if first_beat < 0:
        first_beat = 0
    offset_sec = float(first_beat) / FPS

    ch_mean = chroma.mean(axis=0)
    key, scale, key_conf = detect_key(ch_mean)
    key_pc = NOTE_NAMES.index(key)

    # 每小节和弦：先把每小节的 chroma 算好，再按"循环单元"折叠平均后判和弦。
    # 单看一小节在真实混音里噪声很大（人声、鼓、混响都掺进去），折叠到 4/8 小节
    # 的同一位置再判，稳定得多——流行歌本来也是 4 或 8 小节一个循环。
    per_bar_v, per_bar_rms = [], []
    t0 = first_beat
    while t0 + bar_frames <= chroma.shape[0]:
        a, b = int(t0), int(min(chroma.shape[0], t0 + bar_frames))
        if b - a < 2:
            break
        full_v = chroma[a:b].mean(axis=0)
        bass_v = bass_ch[a:b].mean(axis=0)
        bass_v = bass_v / (bass_v.sum() + 1e-9)
        merged = 0.62 * (full_v / (full_v.sum() + 1e-9)) + 0.38 * bass_v
        per_bar_v.append(merged / (np.linalg.norm(merged) + 1e-9))
        seg = S[a:b]
        per_bar_rms.append(float(20.0 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-12)))
        t0 += bar_frames
    if not per_bar_v:
        raise ValueError("音轨里没有足够的节拍内容")

    V = np.stack(per_bar_v)                      # (小节数, 12)
    n_bars = V.shape[0]

    def loop_score(L: int) -> float:
        if n_bars < L * 2:
            return -1.0
        sims = []
        for slot in range(L):
            idx = np.arange(slot, n_bars, L)
            m = V[idx].mean(axis=0)
            m = m / (np.linalg.norm(m) + 1e-9)
            sims.extend((V[idx] @ m).tolist())
        return float(np.mean(sims))

    cands = [(L, loop_score(L)) for L in (4, 8, 2, 1)]
    best_L, best_s = 4, -1.0
    for L, sc in cands:
        if sc < 0:
            continue
        if sc > best_s + 0.02 or (abs(sc - best_s) <= 0.02 and L in (4, 8) and best_L == 1):
            best_L, best_s = L, max(best_s, sc)

    slot_roots = []
    for slot in range(best_L):
        idx = np.arange(slot, n_bars, best_L)
        m = V[idx].mean(axis=0)
        root, quality, score = chord_per_segment(m, key_pc, scale)
        slot_roots.append((root, quality, round(score, 3)))

    bars = []
    for i in range(n_bars):
        root, quality, score = slot_roots[i % best_L]
        bars.append({"root": NOTE_NAMES[root], "quality": quality, "score": score,
                     "rmsDb": round(float(per_bar_rms[i]), 1)})
    if not bars:
        raise ValueError("音轨里没有足够的节拍内容")

    key_pc = NOTE_NAMES.index(key)
    for b in bars:
        b["roman"] = roman_of(NOTE_NAMES.index(b["root"]), b["quality"], key_pc, scale)

    romans = [b["roman"] for b in bars]
    loop = romans[:best_L]
    sections = section_map([b["rmsDb"] for b in bars])
    total_bars = len(bars)
    groove = groove_profile(S, beats, bar_frames, total_bars, first_beat=first_beat)

    # ---- 逐小节真实和弦：V 里每一行就是这一小节自己的 chroma。
    # 上面 bars[].roman 是"折到循环槽位"的结果（4/8 小节一套和弦），
    # 拿它铺整首会和原曲和声脱节；这里再单独判一次"每小节自己是什么和弦"，
    # 只做"孤立一小节突变"的中值剔除，不做长时间平滑——副歌换和弦要跟得上。
    per_bar = []
    for i in range(n_bars):
        r, q, sc = chord_per_segment(V[i], key_pc, scale)
        per_bar.append((r, q, float(sc)))
    for i in range(1, n_bars - 1):
        a, b = per_bar[i - 1], per_bar[i + 1]
        if (a[0], a[1]) == (b[0], b[1]) and (per_bar[i][0], per_bar[i][1]) != (a[0], a[1]):
            per_bar[i] = a                                  # 孤立一格的误判直接抹掉
    bar_romans = [roman_of(r, q, key_pc, scale) for r, q, _ in per_bar]
    return {
        "duration": round(dur, 2),
        "bpm": round(bpm, 2),
        "bpmConfidence": round(conf, 2),
        "beatOffset": round(offset_sec, 4),
        "barSeconds": round(bar_frames / FPS, 4),
        "key": key,
        "scale": scale,
        "keyConfidence": round(key_conf, 2),
        "chords": [b["roman"] for b in bars],
        "chordNames": [b["root"] + b["quality"] for b in bars],
        "chordsPerBar": bar_romans,
        "firstBeat": round(float(first_beat) / FPS, 4),
        "beatTimes": [round(float(t) / FPS, 4) for t in beats],
        "bars": total_bars,
        "loopBars": best_L,
        "loop": loop,
        "loopHitRate": round(float(max(best_s, 0.0)), 2),
        "sections": sections,
        "groove": groove,
    }
