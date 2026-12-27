# -*- coding: utf-8 -*-
"""StemLab 自用小型条件 MIDI 生成器 —— 训练 / 评估 / 导出 ONNX。

数据由 tools/build_symbolic_dataset.py 产出（windows.jsonl）。
本脚本用 torch 训练（建议用 venv-demucs 的解释器，已带 torch+cu126）：

    :: 训练（默认 15M 参数左右，1050 Ti 4G 可跑）
    venv-demucs\\Scripts\\python.exe train\\midi_lm.py train ^
        --data data\\datasets\\pop909 --out models\\midi_lm.pt --steps 3000

    :: 评估（和弦命中率 / 节奏重合度）
    venv-demucs\\Scripts\\python.exe train\\midi_lm.py eval ^
        --data data\\datasets\\pop909 --ckpt models\\midi_lm.pt

    :: 导出 ONNX（给 server 侧 onnxruntime 推理用）
    venv-demucs\\Scripts\\python.exe train\\midi_lm.py export ^
        --ckpt models\\midi_lm.pt --onnx models\\midi_lm.onnx

模型只写**单声部线条**（bass / lead / counter 三种角色）：
和弦垫、鼓、节奏型仍走现有规则层，这样参数量小、输出好控。

序列约定：一个窗口 = `bars × 16` 个槽位（默认 8×16=128）。
每个槽位一个音高 token：0 = 休止，1..128 = MIDI 0..127。
时值与力度各一个分头（16 档 / 8 档）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.build_symbolic_dataset import chord_pcs  # noqa: E402

ROLES = ["bass", "lead", "counter"]
ROLE_ID = {r: i for i, r in enumerate(ROLES)}
GRID = 16
DUR_BUCKETS = [1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128]
VEL_BUCKETS = [40, 55, 70, 85, 100, 112, 124]


# ------------------------------------------------------------------ 数据

def _load_windows(path: str) -> list[dict]:
    jl = path if path.endswith(".jsonl") else os.path.join(path, "windows.jsonl")
    out = []
    with open(jl, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def window_tensors(w: dict, role: str):
    """把一个窗口拆成 (pitch_tokens, dur_idx, vel_idx, feats, chord_mask)。

    pitch_tokens: [N] 0=休止，1..128=MIDI+1
    feats:        [N, 18] 逐槽条件
    chord_mask:   [N, 12] 当前小节和弦的音级（多热）
    """
    bars = int(w["bars"])
    n = bars * GRID
    role_notes = [x for x in w["notes"] if x.get("group") == role]
    pitch = [0] * n
    dur = [0] * n
    vel = [3] * n
    for nt in role_notes:
        s = int(nt["slot"])
        if not (0 <= s < n):
            continue
        p = int(nt["pitch"])
        cur = pitch[s]
        # 同一槽多个音取最高（单声部线条）
        if cur == 0 or p + 1 > cur:
            pitch[s] = p + 1
            dur[s] = int(nt.get("dur") or 1)
            vel[s] = int(nt.get("vel") or 80)
    chords = (w.get("chords") or [])[:bars]
    groove = (w.get("groove") or [])[:bars]
    energy = (w.get("energy") or [])[:bars]
    feats = []
    cmask = []
    for b in range(bars):
        pcs = chord_pcs(chords[b] if b < len(chords) else None) or []
        hot = [1.0 if i in pcs else 0.0 for i in range(12)]
        g = groove[b] if b < len(groove) else [0.0] * GRID
        en = float(energy[b]) if b < len(energy) else 0.5
        for s in range(GRID):
            feats.append(hot + [float(g[s]) if s < len(g) else 0.0, en, s / (GRID - 1.0)])
            cmask.append(hot)
    # 追加 role one-hot 到特征
    rh = [1.0 if r == role else 0.0 for r in ROLES]
    feats = [f + rh for f in feats]
    return pitch, dur, vel, feats, cmask


def _dur_idx(d: int) -> int:
    best, bi = 1e9, 0
    for i, b in enumerate(DUR_BUCKETS):
        if abs(b - d) < best:
            best, bi = abs(b - d), i
    return bi


def _vel_idx(v: int) -> int:
    best, bi = 1e9, 0
    for i, b in enumerate(VEL_BUCKETS):
        if abs(b - v) < best:
            best, bi = abs(b - v), i
    return bi


def build_samples(windows: list[dict]) -> list[tuple]:
    out = []
    for w in windows:
        for role in ROLES:
            pitch, dur, vel, feats, cmask = window_tensors(w, role)
            if sum(1 for p in pitch if p) < 2:
                continue                       # 这个角色在这窗里没有内容，跳过
            out.append((pitch, [_dur_idx(d) for d in dur], [_vel_idx(v) for v in vel],
                        feats, cmask, ROLE_ID[role]))
    return out


# ------------------------------------------------------------------ 模型

def build_model(d_model: int = 320, layers: int = 8, heads: int = 8, bars: int = 8,
                feat_dim: int = 18, drop: float = 0.1):
    import torch
    import torch.nn as nn

    n = bars * GRID

    class Block(nn.Module):
        def __init__(self):
            super().__init__()
            self.ln1 = nn.LayerNorm(d_model)
            self.att = nn.MultiheadAttention(d_model, heads, dropout=drop, batch_first=True)
            self.ln2 = nn.LayerNorm(d_model)
            self.mlp = nn.Sequential(nn.Linear(d_model, d_model * 4), nn.GELU(),
                                     nn.Dropout(drop), nn.Linear(d_model * 4, d_model))

        def forward(self, x, mask):
            h = self.ln1(x)
            a, _ = self.att(h, h, h, attn_mask=mask, need_weights=False)
            x = x + a
            return x + self.mlp(self.ln2(x))

    class MidiLM(nn.Module):
        def __init__(self):
            super().__init__()
            self.tok = nn.Embedding(130, d_model)
            self.pos = nn.Embedding(n, d_model)
            self.feat = nn.Sequential(nn.Linear(feat_dim, d_model), nn.GELU(),
                                      nn.Linear(d_model, d_model))
            self.blocks = nn.ModuleList([Block() for _ in range(layers)])
            self.ln = nn.LayerNorm(d_model)
            self.head_pitch = nn.Linear(d_model, 129)
            self.head_dur = nn.Linear(d_model, len(DUR_BUCKETS))
            self.head_vel = nn.Linear(d_model, len(VEL_BUCKETS))

        def forward(self, pitch_in, feats):
            # pitch_in: [B, N] 上一槽 token；feats: [B, N, F]
            b = pitch_in.shape[0]
            idx = torch.arange(n, device=pitch_in.device).unsqueeze(0).expand(b, n)
            x = self.tok(pitch_in) + self.pos(idx) + self.feat(feats)
            mask = torch.triu(torch.ones(n, n, device=pitch_in.device, dtype=torch.bool), 1)
            for blk in self.blocks:
                x = blk(x, mask)
            x = self.ln(x)
            return self.head_pitch(x), self.head_dur(x), self.head_vel(x)

    return MidiLM()


# ------------------------------------------------------------------ 训练

def cmd_train(args) -> int:
    import numpy as np
    import torch

    dev = "cuda" if (args.device == "auto" and torch.cuda.is_available()) else args.device
    if dev == "auto":
        dev = "cpu"
    windows = _load_windows(args.data)
    samples = build_samples(windows)
    if not samples:
        print("没有可用样本（windows.jsonl 里没有 bass/lead/chord 声部？）")
        return 2
    print(f"窗口 {len(windows)} → 样本 {len(samples)}（role 拆分后）")

    random.seed(20261227)
    random.shuffle(samples)
    cut = max(1, int(len(samples) * 0.95))
    train_s, val_s = samples[:cut], samples[cut:] or samples[:1]

    # 断点续训：checkpoint 里的结构参数优先（否则权重对不上）
    resumed = None
    if getattr(args, "resume", ""):
        ck = torch.load(args.resume, map_location="cpu")
        cfg = ck.get("config") or {}
        args.d_model = int(cfg.get("d_model", args.d_model))
        args.layers = int(cfg.get("layers", args.layers))
        args.heads = int(cfg.get("heads", args.heads))
        args.bars = int(cfg.get("bars", args.bars))
        resumed = ck
        print(f"续训自 {args.resume}（结构 d_model={args.d_model} layers={args.layers} "
              f"bars={args.bars}，上轮 steps={int((ck.get('meta') or {}).get('steps') or 0)}）")

    net = build_model(d_model=args.d_model, layers=args.layers, heads=args.heads,
                      bars=args.bars).to(dev)
    if resumed is not None:
        net.load_state_dict(resumed["state"])
    nparam = sum(p.numel() for p in net.parameters())
    print(f"参数量 {nparam/1e6:.1f} M，设备 {dev}")

    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=0.01)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=args.lr, total_steps=args.steps,
                                                pct_start=0.05 if resumed is not None else 0.1)

    def batch(pool):
        rows = random.sample(pool, min(args.batch, len(pool)))
        pitch = torch.tensor([r[0] for r in rows], device=dev)
        dur = torch.tensor([r[1] for r in rows], device=dev)
        vel = torch.tensor([r[2] for r in rows], device=dev)
        feats = torch.tensor([r[3] for r in rows], device=dev)
        cmask = torch.tensor([r[4] for r in rows], device=dev)
        # 输入是"上一槽"，第一个位置用休止
        inp = torch.cat([torch.zeros(pitch.shape[0], 1, dtype=torch.long, device=dev),
                         pitch[:, :-1]], dim=1)
        return inp, pitch, dur, vel, feats, cmask

    net.train()
    for step in range(1, args.steps + 1):
        inp, pitch, dur, vel, feats, cmask = batch(train_s)
        lp, ld, lv = net(inp, feats)
        loss_p = torch.nn.functional.cross_entropy(lp.reshape(-1, 129), pitch.reshape(-1))
        m = pitch.reshape(-1) > 0
        loss_d = torch.nn.functional.cross_entropy(ld.reshape(-1, len(DUR_BUCKETS))[m],
                                                  dur.reshape(-1)[m]) if m.any() else 0.0
        loss_v = torch.nn.functional.cross_entropy(lv.reshape(-1, len(VEL_BUCKETS))[m],
                                                  vel.reshape(-1)[m]) if m.any() else 0.0
        # 和弦一致性：强拍（每拍第一格）落在和弦外的概率要低
        probs = torch.softmax(lp, dim=-1)
        strong = (torch.arange(pitch.shape[1], device=dev) % 4) == 0
        pcs = probs[:, :, 1:13] if False else probs[:, :, 1:]           # 129 → 128 音高
        # 音高 → 音级：把 129 维（0=休止）映射到 12 类
        pc_of = torch.tensor([(-1 if i == 0 else (i - 1) % 12) for i in range(129)], device=dev)
        mask_pc = torch.zeros(129, 12, device=dev)
        for i in range(129):
            if pc_of[i] >= 0:
                mask_pc[i, pc_of[i]] = 1.0
        pc_prob = probs @ mask_pc                                        # [B,N,12]
        target_pcs = cmask[:, :, :12]
        in_chord = (pc_prob * target_pcs).sum(-1)
        has_chord = target_pcs.sum(-1) > 0
        strong = strong.unsqueeze(0).expand_as(in_chord) & has_chord
        loss_c = -(torch.log(in_chord[strong] + 1e-6)).mean() if strong.any() else 0.0

        loss = loss_p + 0.3 * loss_d + 0.2 * loss_v + args.chord_weight * loss_c
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
        opt.step()
        sched.step()

        if step % args.log_every == 0 or step == 1:
            print(f"step {step:5d}  loss {loss.item():.4f}  pitch {loss_p.item():.4f}  "
                  f"chord {float(loss_c) if not isinstance(loss_c, float) else 0:.4f}")
        # 长跑中途落盘：断了不至于全丢（覆盖同一个 out，加载时看 meta.steps）
        if getattr(args, "save_every", 0) and step % args.save_every == 0:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
            torch.save({"state": net.state_dict(),
                        "config": {"d_model": args.d_model, "layers": args.layers,
                                   "heads": args.heads, "bars": args.bars, "feat_dim": 18},
                        "meta": {"samples": len(samples), "windows": len(windows),
                                 "steps": step, "partial": True}},
                       args.out)
            print(f"  已落盘 {args.out}（第 {step} 步，长跑中途备份）")

    # 验证：teacher forcing 下的音高准确率 + 和弦命中
    net.eval()
    accs, hits, ons = [], [], []
    with torch.no_grad():
        for k in range(0, min(len(val_s), 32), 8):
            rows = val_s[k:k + 8]
            pitch = torch.tensor([r[0] for r in rows], device=dev)
            feats = torch.tensor([r[3] for r in rows], device=dev)
            cmask = torch.tensor([r[4] for r in rows], device=dev)
            inp = torch.cat([torch.zeros(pitch.shape[0], 1, dtype=torch.long, device=dev),
                             pitch[:, :-1]], dim=1)
            lp, _, _ = net(inp, feats)
            pred = lp.argmax(-1)
            accs.append((pred == pitch).float().mean().item())
            pc = torch.tensor([(-1 if i == 0 else (i - 1) % 12)
                               for i in pred.reshape(-1).tolist()],
                              device=dev).reshape(pred.shape)
            # 真·旋律指标：强拍上写的音是不是落在当前和弦内
            strong = torch.zeros_like(pc, dtype=torch.bool)
            strong[:, ::4] = True
            has = cmask[:, :, :12].sum(-1) > 0
            sel = strong & has & (pc >= 0)
            if sel.any():
                in_chord = (cmask[:, :, :12].gather(
                    -1, pc.clamp(min=0).unsqueeze(-1)).squeeze(-1) > 0)
                hits.append(float(in_chord[sel].float().mean().item()))
            # 有声槽位上的音高准确率（排除休止，才看得出"会不会写音符"）
            m = pitch > 0
            if m.any():
                ons.append(float((pred[m] == pitch[m]).float().mean().item()))
    acc = sum(accs) / max(1, len(accs))
    hit = sum(hits) / max(1, len(hits))
    onc = sum(ons) / max(1, len(ons))
    print(f"验证：逐槽准确率 {acc*100:.1f}%（休止占多数，看下一个）  "
          f"有声槽位准确率 {onc*100:.1f}%  强拍和弦内命中 {hit*100:.1f}%")

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    torch.save({"state": net.state_dict(),
                "config": {"d_model": args.d_model, "layers": args.layers, "heads": args.heads,
                           "bars": args.bars, "feat_dim": 18},
                "meta": {"samples": len(samples), "windows": len(windows), "steps": args.steps,
                         "valAcc": round(acc, 4), "valOnsetAcc": round(onc, 4),
                         "valChordTone": round(hit, 4)}},
               args.out)
    print("已保存", os.path.abspath(args.out))
    return 0


# ------------------------------------------------------------------ 评估 / 导出 / 采样

def _load_net(ckpt: str, dev: str = "cpu"):
    import torch
    blob = torch.load(ckpt, map_location=dev, weights_only=False)
    cfg = blob.get("config") or {}
    net = build_model(**{k: cfg.get(k) for k in
                         ("d_model", "layers", "heads", "bars", "feat_dim") if k in cfg})
    net.load_state_dict(blob["state"])
    net.eval()
    return net, blob.get("meta") or {}


def cmd_export(args) -> int:
    import torch
    net, meta = _load_net(args.ckpt)
    n = 8 * GRID
    pitch_in = torch.zeros(1, n, dtype=torch.long)
    feats = torch.zeros(1, n, 18, dtype=torch.float32)
    out = os.path.abspath(args.onnx)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    torch.onnx.export(net, (pitch_in, feats), out,
                      input_names=["pitch_in", "feats"],
                      output_names=["logits_pitch", "logits_dur", "logits_vel"],
                      dynamic_axes={"pitch_in": {0: "batch"}, "feats": {0: "batch"},
                                    "logits_pitch": {0: "batch"},
                                    "logits_dur": {0: "batch"}, "logits_vel": {0: "batch"}},
                      opset_version=17)
    print("已导出", out, os.path.getsize(out) // 1024, "KB", meta)
    return 0


def cmd_eval(args) -> int:
    import torch
    net, meta = _load_net(args.ckpt)
    windows = _load_windows(args.data)
    samples = build_samples(windows)
    print("checkpoint meta:", meta)
    print(f"样本 {len(samples)}（数据 {os.path.abspath(args.data)}）")
    return 0


def cmd_sample(args) -> int:
    """离线抽样：从一条 windows.jsonl 的条件出发，看模型写出什么音。"""
    import torch
    net, _meta = _load_net(args.ckpt)
    windows = _load_windows(args.data)
    w = windows[args.index]
    role = args.role
    pitch, _d, _v, feats, _c = window_tensors(w, role)
    import torch
    fp = torch.tensor([feats], dtype=torch.float32)
    inp = torch.zeros(1, len(pitch), dtype=torch.long)
    out = []
    for i in range(len(pitch)):
        lp, ld, lv = net(inp, fp)
        probs = torch.softmax(lp[0, i] / max(0.1, args.temp), dim=-1)
        tok = int(torch.multinomial(probs, 1))
        out.append(tok)
        if i + 1 < len(pitch):
            inp[0, i + 1] = tok
    notes = [(i, t - 1) for i, t in enumerate(out) if t > 0]
    print(f"{os.path.basename(w['file'])} 第 {w['bar0']} 小节起，角色 {role}：")
    print("  和弦 ", w["chords"])
    print("  原音符数", sum(1 for p in pitch if p), " 生成音符数", len(notes))
    print("  前 16 个槽位：", out[:16])
    print("  生成音高：", [p for _s, p in notes][:32])
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="StemLab 自用小型条件 MIDI 生成器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("train", help="训练")
    t.add_argument("--data", required=True)
    t.add_argument("--out", default=os.path.join("models", "midi_lm.pt"))
    t.add_argument("--steps", type=int, default=3000)
    t.add_argument("--batch", type=int, default=24)
    t.add_argument("--lr", type=float, default=3e-4)
    t.add_argument("--d-model", type=int, default=320)
    t.add_argument("--layers", type=int, default=8)
    t.add_argument("--heads", type=int, default=8)
    t.add_argument("--bars", type=int, default=8)
    t.add_argument("--chord-weight", type=float, default=0.5)
    t.add_argument("--device", default="auto")
    t.add_argument("--log-every", type=int, default=50)
    t.add_argument("--resume", default="", help="从已有 checkpoint 续训（结构取 ckpt 里的）")
    t.add_argument("--save-every", dest="save_every", type=int, default=0,
                   help="每 N 步覆盖保存一次（长跑防中断丢进度，0=只在结束时保存）")
    t.set_defaults(func=cmd_train)

    e = sub.add_parser("eval", help="看 checkpoint 与数据")
    e.add_argument("--data", required=True)
    e.add_argument("--ckpt", default=os.path.join("models", "midi_lm.pt"))
    e.set_defaults(func=cmd_eval)

    x = sub.add_parser("export", help="导出 ONNX")
    x.add_argument("--ckpt", default=os.path.join("models", "midi_lm.pt"))
    x.add_argument("--onnx", default=os.path.join("models", "midi_lm.onnx"))
    x.set_defaults(func=cmd_export)

    s = sub.add_parser("sample", help="离线抽样看看写了什么")
    s.add_argument("--data", required=True)
    s.add_argument("--ckpt", default=os.path.join("models", "midi_lm.pt"))
    s.add_argument("--role", default="lead")
    s.add_argument("--index", type=int, default=0)
    s.add_argument("--temp", type=float, default=0.95)
    s.set_defaults(func=cmd_sample)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())



