"""一键智能混音：按角色配平 + 频段互补 + 空间 + 总线胶水。

不是黑盒：所有结果都写回每轨的 gain / pan / fx（EQ、压缩、混响发送），
混音台里还能接着手改，也可以一键撤销（调用方自己记录旧值）。
"""
from __future__ import annotations

import math
import os

import numpy as np

from . import audio_io, project

BANDS = [(40, 90), (90, 200), (200, 400), (400, 800),
         (800, 1600), (1600, 3200), (3200, 6400), (6400, 14000)]
BAND_FC = [65, 140, 300, 600, 1200, 2400, 4800, 9000]

# 各角色相对"最响的那条轨"的偏移（dB）：稀疏的旋律线 RMS 天生低，
# 所以量的是"有效段电平"（短时 RMS 的 85 分位），不是整轨 RMS
ROLE_OFFSET = {
    "melody": -3.0, "counter": -8.0, "bass": -6.0, "drums": -4.0,
    "pad": -12.0, "comp": -9.0, "audio": 0.0, "other": -5.0,
}
EQ_ROLES = ("pad", "comp", "counter", "bass")     # 只给这些"铺底/次要"角色削频段；鼓与主奏不动
ROLE_PAN = {"melody": 0.06, "counter": -0.30, "bass": 0.0, "drums": 0.0,
            "pad": -0.15, "comp": 0.20, "audio": 0.0, "other": 0.0}
ROLE_REV = {"melody": 0.12, "counter": 0.20, "bass": 0.0, "drums": 0.06,
            "pad": 0.28, "comp": 0.18, "audio": 0.0, "other": 0.12}
PRIMARY = ("melody", "audio", "other")     # 这些角色的频段不被削


def _active_db(x: np.ndarray, sr: int) -> float:
    """有效段电平：50 ms 短时 RMS 的 85 分位（不被长段静音拖低）。"""
    m = x.mean(1) if x.ndim > 1 else x
    n = m.shape[0]
    fr = max(256, int(sr * 0.05))
    if n < fr * 2:
        return _rms_db(x)
    k = n // fr
    seg = m[:k * fr].reshape(k, fr).astype(np.float64)
    rms = np.sqrt(np.mean(seg ** 2, axis=1) + 1e-12)
    v = float(np.percentile(rms, 85))
    return 20.0 * math.log10(v + 1e-12)


def _role(tr: dict) -> str:
    kind = str(tr.get("kind") or "audio")
    return kind if kind in ROLE_OFFSET else "other"


def _rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return -90.0
    m = x.mean(1) if x.ndim > 1 else x
    r = float(np.sqrt(np.mean(m.astype(np.float64) ** 2)) + 1e-12)
    return 20.0 * math.log10(r)


def _bands_db(x: np.ndarray, sr: int) -> list[float]:
    m = x.mean(1) if x.ndim > 1 else np.asarray(x, dtype=np.float32)
    n = m.shape[0]
    if n < 4096:
        return [0.0] * len(BANDS)
    step = max(2048, int(sr * 0.5))
    acc = np.zeros(len(BANDS), dtype=np.float64)
    cnt = 0
    win = np.hanning(8192).astype(np.float32)
    freqs = np.fft.rfftfreq(8192, 1.0 / sr)
    for i in range(0, n - 8192, step):
        seg = m[i:i + 8192] * win
        spec = np.abs(np.fft.rfft(seg)) ** 2
        for b, (lo, hi) in enumerate(BANDS):
            sel = (freqs >= lo) & (freqs < hi)
            acc[b] += float(spec[sel].sum())
        cnt += 1
    if cnt == 0:
        return [0.0] * len(BANDS)
    acc /= cnt
    ref = max(1e-12, float(acc.max()))
    return [10.0 * math.log10(v / ref + 1e-12) for v in acc]


def auto_mix(opts: dict | None = None) -> dict:
    """分析全部轨道并给出/写回混音参数。返回逐轨明细，供界面展示。"""
    opts = opts or {}
    apply = opts.get("apply", True)
    rev_scale = float(opts.get("rev") or 1.0)
    comp_on = opts.get("comp", True)
    state = project.load()
    tracks = [t for t in state.get("tracks", []) if isinstance(t, dict)]
    if not tracks:
        return {"ok": False, "error": "工程里没有轨道"}

    rows = []
    for tr in tracks:
        p = os.path.join(project.tracks_dir(), tr.get("file") or "")
        if not os.path.isfile(p):
            continue
        try:
            x, sr = audio_io.read_wav_file(p)
        except Exception:
            continue
        role = _role(tr)
        rows.append({"id": tr["id"], "name": tr.get("name"), "role": role,
                     "rms": round(_active_db(x, sr), 1), "bands": _bands_db(x, sr)})
    if not rows:
        return {"ok": False, "error": "没有可读的轨道音频"}

    # 1) 静态配平：以"最响那条轨"为锚，按角色偏移给每一轨定电平；
    #    单轨调整限制在 -18..+6 dB（gain 字段上限 2.0 就是 +6 dB）
    anchor = max(float(r["rms"]) for r in rows)
    for r in rows:
        tgt = anchor + ROLE_OFFSET.get(r["role"], -5.0)
        want = tgt - float(r["rms"])
        delta = max(-18.0, min(6.0, want))
        r["gainDb"] = round(delta, 1)
        # 单轨增益上限 +6 dB（= gain 2.0）。想提更多说明这条轨本身录得薄，
        # 记个标记让界面/文档说清楚，而不是悄悄截断
        r["capped"] = bool(want > 6.05)
        r["gain"] = round(max(0.0, min(2.0, float(10.0 ** (delta / 20.0)))), 4)

    # 2) 频段互补：只给铺底/次要角色，与主角色重叠最多的那一段做窄带削减
    for r in rows:
        if r["role"] not in EQ_ROLES:
            r["eq"] = None
            continue
        worst_b, worst_v = 1, 0.0
        for b in range(1, len(BANDS)):
            others = max([o["bands"][b] for o in rows
                          if o is not r and o["role"] in PRIMARY] or [-99.0])
            overlap = min(0.0, r["bands"][b] - others)      # 越接近 0 越重叠
            if overlap < 0:
                overlap = 0.0
            if overlap == 0.0 and r["bands"][b] > -6.0:
                overlap = 3.0
            if overlap > worst_v:
                worst_b, worst_v = b, overlap
        if worst_v <= 0:
            r["eq"] = None
            continue
        cut = -2.5 if worst_v >= 3.0 else -1.5
        r["eq"] = {"on": True, "hp": 0.0 if r["role"] in ("bass", "drums") else 60.0,
                   "mid": cut, "midF": float(BAND_FC[worst_b]), "midQ": 1.2}

    # 2.5) 把"要写回去的完整参数"定型（界面直接照这张表显示，写回的就是它）
    for r in rows:
        eq = r.get("eq") or {}
        if r["role"] == "audio":
            # 原曲本身是成品混音：不再给它加混响、也不做低切，避免二次处理染色
            r["eq"] = {"on": False, "low": 0.0, "mid": 0.0, "high": 0.0}
            r["eqText"] = "不动（原曲已成型）"
        elif eq.get("on") and (eq.get("mid") or 0) != 0:
            r["eq"] = {"on": True, "hp": float(eq.get("hp") or 0.0), "low": 0.0,
                       "mid": float(eq.get("mid")), "midF": float(eq.get("midF") or 1200.0),
                       "midQ": float(eq.get("midQ") or 1.2), "high": 0.0}
            r["eqText"] = f"削 {abs(r['eq']['mid']):.1f} dB @ {int(r['eq']['midF'])} Hz"
            if r["eq"]["hp"]:
                r["eqText"] += f" · 低切 {int(r['eq']['hp'])} Hz"
        elif r["role"] in ("bass", "drums"):
            r["eq"] = {"on": False, "low": 0.0, "mid": 0.0, "high": 0.0}
            r["eqText"] = "不削"
        else:
            r["eq"] = {"on": True, "hp": 60.0, "low": 0.0, "mid": 0.0, "high": 0.0,
                       "midF": 1200.0, "midQ": 1.0}
            r["eqText"] = "低切 60 Hz"
        if comp_on and r["role"] in ("pad", "comp", "counter"):
            r["comp"] = {"on": True, "thr": -20.0, "ratio": 2.0,
                         "att": 12.0, "rel": 140.0, "makeup": 1.0}
            r["compText"] = "2:1 -20dB"
        elif r["role"] == "drums":
            r["comp"] = {"on": True, "thr": -16.0, "ratio": 1.6,
                         "att": 20.0, "rel": 90.0, "makeup": 0.5}
            r["compText"] = "1.6:1 -16dB"
        else:
            r["comp"] = {"on": False}
            r["compText"] = "—"
        r["pan"] = ROLE_PAN.get(r["role"], 0.0)
        r["rev"] = round(ROLE_REV.get(r["role"], 0.1) * rev_scale, 3)

    # 3) 写回（only 给了就只写这些轨——界面里用户勾掉的不动）
    applied = []
    only = opts.get("only")
    only_set = set(only) if isinstance(only, (list, tuple, set)) and only else None
    if apply:
        for r in rows:
            if only_set is not None and r["id"] not in only_set:
                continue
            tr = project.find(state, r["id"])
            if not tr:
                continue
            patch = {"gain": r["gain"], "pan": r["pan"]}
            fxp = {"rev": {"on": r["rev"] > 0.01, "send": r["rev"]}, "eq": r["eq"], "comp": r["comp"]}
            project.update_track(state, r["id"], patch)
            project.update_track(state, r["id"], {"fx": fxp})
            applied.append(r["id"])
    for r in rows:
        r.pop("bands", None) if not opts.get("detail") else None
    return {"ok": True, "tracks": rows, "applied": applied,
            "state": project.load() if apply else state}
