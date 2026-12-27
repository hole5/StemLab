# -*- coding: utf-8 -*-
"""自训的小型条件 MIDI 生成器：给已有歌曲写一条新声部（bass / lead / counter）。

模型：`models/midi_lm.onnx`（`train/midi_lm.py export` 产出，自用、权重不进仓库）。
推理只依赖 numpy + onnxruntime，主服务进程（没有 torch）也能跑；没有权重时
`available()` 为 False，调用方照旧走规则算法。

条件与原曲分析同构：逐小节和弦音级（12 维多热）+ 16 格鼓点指纹 + 小节能量 + 槽位位置 + 角色。
整首写法：把全曲按 8 小节分窗、**批量**喂进模型（一次前向并行算所有窗），
再把每窗音符按真实小节起点落到秒，所以配乐跟着原曲的段落和鼓点走，而不是一条匀速长音。
"""
from __future__ import annotations

import json
import os

import numpy as np

from . import melody as melody_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_PATH = os.path.join(ROOT, "models", "midi_lm.onnx")
SMOKE_PATH = os.path.join(ROOT, "models", "midi_smoke.onnx")
ROLES = ["bass", "lead", "counter"]
GRID = 16
DUR_BUCKETS = [1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128]
VEL_BUCKETS = [40, 55, 70, 85, 100, 112, 124]
_session = None


def model_file(path: str | None = None) -> str | None:
    """优先 `models/midi_lm.onnx`，没有就退到冒烟权重 `midi_smoke.onnx`。"""
    for p in (path, MODEL_PATH, SMOKE_PATH):
        if p and os.path.isfile(p):
            return p
    return None


def available(path: str | None = None) -> bool:
    if not model_file(path):
        return False
    try:
        import onnxruntime  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def _sess(path: str | None = None):
    global _session
    p = model_file(path)
    if p is None:
        raise FileNotFoundError("models/midi_lm.onnx 不存在，先跑 train/midi_lm.py export")
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        _session = ort.InferenceSession(p, opts, providers=["CPUExecutionProvider"])
    return _session


def _window_feats(an: dict, bar0s: list[int], bars: int, role: str,
                  plan: dict) -> tuple[np.ndarray, list[list[tuple[float, float]]]]:
    """B 个窗口的条件张量 (B, N, F) + 每窗每小节的真实时间跨度。"""
    key, scale = an.get("key"), an.get("scale")
    romans = [str(x) for x in (an.get("chords") or [])]
    g = melody_mod._bars_grid(an)
    starts = list(g["starts"])
    bar_sec = float(g["barSec"])
    en = [float(v) for v in (plan.get("e") or [])]
    groove = melody_mod._groove_weights(an) or [0.0] * GRID
    rh = [1.0 if r == role else 0.0 for r in ROLES]
    feats, spans_all, hots = [], [], []
    for bar0 in bar0s:
        rows, spans = [], []
        for b in range(bars):
            bi = bar0 + b
            pcs: list[int] = []
            if 0 <= bi < len(romans):
                try:
                    tones = melody_mod.chord_tones(romans[bi], key, scale)
                    pcs = sorted({int(round(t)) % 12 for t in tones})
                except Exception:  # noqa: BLE001
                    pcs = []
            hot = [1.0 if i in pcs else 0.0 for i in range(12)]
            e = en[bi] if 0 <= bi < len(en) else 0.5
            if bi < len(starts):
                t0 = starts[bi]
                t1 = starts[bi + 1] if bi + 1 < len(starts) else t0 + bar_sec
            else:
                t0 = (starts[-1] if starts else 0.0) + bar_sec * (bi - len(starts) + 1)
                t1 = t0 + bar_sec
            spans.append((t0, t1))
            for s in range(GRID):
                rows.append(hot + [float(groove[s]) if s < len(groove) else 0.0, e,
                                   s / (GRID - 1.0)] + rh)
        feats.append(rows)
        spans_all.append(spans)
        hots.append([[1.0 if (tok - 1) % 12 in {i for i, v in enumerate(r[:12]) if v > 0} else 0.0
                      for tok in range(129)] for r in rows])
    return np.asarray(feats, dtype=np.float32), spans_all, np.asarray(hots, dtype=np.float32)



def write(an: dict, role: str = "lead", bars: int = 8, bar0: int = 0,
          key: str | None = None, scale: str | None = None, base: int | None = None,
          span: int = 24, temp: float = 0.9, seed: int = 7,
          model: str | None = None) -> list[dict]:
    """写一段（单窗口 8 小节）。"""
    return write_song(an, role=role, bars=bars, bar0s=[bar0], key=key, scale=scale,
                      base=base, span=span, temp=temp, seed=seed, model=model)


def write_song(an: dict, role: str = "lead", bars: int = 8, bar0s: list[int] | None = None,
               key: str | None = None, scale: str | None = None, base: int | None = None,
               span: int = 24, temp: float = 0.9, seed: int = 7,
               model: str | None = None) -> list[dict]:
    """整首写：按 8 小节分窗、批量并行推理，返回秒级绝对时间音符（已做调内吸附/连奏）。"""
    sess = _sess(model)
    n_bars = int(an.get("bars") or 0) or bars
    if not bar0s:
        bar0s = list(range(0, max(bars, n_bars), bars))
    key_name = key if key is not None else an.get("key")
    scale_name = scale if scale is not None else an.get("scale")
    plan = melody_mod.energy_plan(an)
    feats, spans_all, chord_tok = _window_feats(an, bar0s, bars, role, plan)  # (B,N,F)
    B, N, _F = feats.shape
    rng = np.random.default_rng(seed)

    if base is None:
        base = {"bass": 40, "lead": 74, "counter": 60}.get(role, 64)
    lo = max(21, int(base - span / 2))
    hi = min(108, int(base + span / 2))

    toks = np.zeros((B, N), dtype=np.int64)
    onset_conf = np.zeros((B, N))
    vocab = 129
    # 采样掩码：只允许休止 + 音域内的音高 token。模型若吐出超范围音，
    # 后面再 clip 会把它压到上下边界，整条线变成"一个高音反复敲"——必须先禁掉。
    mask = np.zeros(vocab, dtype=bool)
    mask[0] = True
    for tok in range(1, vocab):
        mask[tok] = lo - 1 <= tok - 1 <= hi + 1
    for i in range(N):
        outs = sess.run(None, {"pitch_in": toks, "feats": feats})
        logits = outs[0][:, i].astype(np.float64) / max(0.1, float(temp))
        if mask.shape[0] != logits.shape[1]:
            mask = np.resize(mask, logits.shape[1])
        logits[:, ~mask[:logits.shape[1]]] = -1e9
        # 音乐化解码偏置（只在选择时起作用，不改模型）：
        # 1) 强拍（1/4 拍位）偏向当前和弦音；2) 抑制大跳，近音优先 —— 让线"唱得出来"
        if i % 4 == 0:
            logits[:, :129] += 0.9 * chord_tok[:, i]
        if i > 0:
            prev = toks[:, i - 1]
            step = np.abs(np.arange(129)[None, :] - prev[:, None])  # 与上一音的级差
            leap = np.clip(step - 2.0, 0.0, None)
            logits[:, :129] -= 0.45 * leap
            logits[:, :129] -= 0.30 * (step < 0.5)   # 同音反复轻罚，避免"一个音敲到底"
            logits[prev <= 0, :] = logits[prev <= 0, :]      # 上一音是休止则不约束
        logits -= logits.max(axis=1, keepdims=True)
        p = np.exp(logits)
        p /= p.sum(axis=1, keepdims=True)
        onset_conf[:, i] = 1.0 - p[:, 0]                 # 这一格"要出声"的把握
        cdf = np.cumsum(p, axis=1)
        u = rng.random((B, 1))
        toks[:, i] = (cdf < u).sum(axis=1)

    # 疏密控制：模型会比人更"话多"，整首十六分全填满就没有乐句了。
    # 按原曲逐小节能量 + 鼓点权重给每小节定落点数（低能量 3 个、高潮 7 个），
    # 只在候选里留把握最大的那几个，其余改成休止。
    for b in range(B):
        for bar in range(N // GRID):
            s0 = bar * GRID
            e = float(feats[b, s0, 13])
            groove = feats[b, s0:s0 + GRID, 12].astype(np.float64)
            k = int(max(3, min(7, round(3 + 4 * e))))
            score = onset_conf[b, s0:s0 + GRID] * (0.55 + 0.45 * groove)
            order = np.argsort(-score)
            keep = order[:k]
            for s in range(GRID):
                if s not in keep:
                    toks[b, s0 + s] = 0
    full = sess.run(None, {"pitch_in": toks, "feats": feats})
    durs, vels = full[1], full[2]

    pcs = melody_mod._scale_pcs(key_name, scale_name)
    notes: list[dict] = []
    for b in range(B):
        for i in range(N):
            tok = int(toks[b, i])
            if tok <= 0:
                continue
            midi = tok - 1
            midi = int(np.clip(midi, lo, hi))
            if pcs:
                midi = _snap(midi, pcs, lo, hi)
            spans = spans_all[b]
            bar = min(i // GRID, len(spans) - 1)
            t0, t1 = spans[bar]
            bar_sec = max(0.2, t1 - t0)
            start = t0 + (i % GRID) / GRID * bar_sec
            di = int(np.argmax(durs[b, i]))
            dur = DUR_BUCKETS[max(0, min(len(DUR_BUCKETS) - 1, di))] / GRID * bar_sec
            vi = int(np.argmax(vels[b, i]))
            vel = VEL_BUCKETS[max(0, min(len(VEL_BUCKETS) - 1, vi))]
            notes.append({"t0": round(start, 4), "t1": round(start + max(0.06, dur), 4),
                          "midi": float(midi), "vel": int(vel)})

    # 单声部线条：同一时刻只留一个音，再连奏到下一音前 20 ms（不然是机关枪断奏）
    notes.sort(key=lambda x: (x["t0"], -x["midi"]))
    dedup: list[dict] = []
    for n in notes:
        if dedup and n["t0"] - dedup[-1]["t0"] < 0.01:
            if n["midi"] >= dedup[-1]["midi"]:
                dedup[-1] = n
            continue
        dedup.append(n)
    for a, b in zip(dedup, dedup[1:]):
        a["t1"] = max(a["t1"], min(b["t0"] - 0.02, a["t0"] + 2.0))
    return dedup


def _snap(midi: int, pcs: list[int], lo: int = 21, hi: int = 108) -> int:
    """吸附到最近的调内音，但**不越出本声部音域**。"""
    midi = int(np.clip(midi, lo, hi))
    for d in range(0, 13):
        for cand in (midi - d, midi + d):
            if lo <= cand <= hi and cand % 12 in pcs:
                return cand
    return midi


def info() -> dict:
    ok = available()
    meta = {}
    if ok:
        try:
            meta = json.load(open(os.path.join(ROOT, "models", "midi_lm.json"), encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    return {"available": ok, "path": model_file() if ok else None,
            "roles": ROLES, "meta": meta}



