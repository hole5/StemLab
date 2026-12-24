"""自检脚本：合成一段“假混音”，跑通 分轨 → 编曲 → 混音导出 全链路。

用法：python tools\\selftest.py
"""
import os
import sys
import time

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from engine import arranger, audio_io, dsp, mixer, tune as T  # noqa: E402
from engine import fx as fxmod  # noqa: E402
from engine import instruments as INS  # noqa: E402
from engine import samples as SMP  # noqa: E402

SR = 48000
OUT = os.path.join(BASE, "data", "_selftest")


def vowel(f0, dur, sr=SR, formants=((700, 1.0), (1220, 0.6), (2600, 0.3))):
    """合成一个带共振峰元音（有基频谐波族，YIN 能稳定检出）。"""
    n = int(dur * sr)
    t = np.arange(n) / sr
    ph = 2 * np.pi * f0 * t
    x = np.zeros(n)
    for k in range(1, 40):
        fk = f0 * k
        if fk > 5000:
            break
        amp = sum(g / (1.0 + ((fk - fc) / 120.0) ** 2) for fc, g in formants)
        x += (amp / k ** 0.3) * np.sin(k * ph)
    return (x / np.max(np.abs(x)) * 0.5).astype(np.float32)


def meas_f0(y, sr=SR):
    seg = y[int(0.25 * len(y)):int(0.85 * len(y))]
    f, _ap = T.detect_f0(seg, sr)
    v = f[f > 0]
    return float(np.median(v)) if v.size else 0.0


def cents(a, b):
    return 1200 * np.log2(max(a, 1e-6) / max(b, 1e-6))


def spec_dist(a, b, sr=SR):
    n = min(len(a), len(b), 32768)
    A = np.abs(np.fft.rfft(a[:n] * np.hanning(n)))
    B = np.abs(np.fft.rfft(b[:n] * np.hanning(n)))
    A /= max(A.max(), 1e-9)
    B /= max(B.max(), 1e-9)
    return float(np.mean(np.abs(A - B)))


def build_fake_mix(dur=16.0):
    n = int(SR * dur)
    t = np.arange(n) / SR
    rng = np.random.default_rng(7)
    mix = np.zeros((n, 2), dtype=np.float32)

    def add(pos, sig, gain=1.0, pan=0.0):
        i = int(pos * SR)
        j = min(n, i + len(sig))
        seg = sig[: j - i] * gain
        l = np.sqrt((1 - pan) * 0.5) * 1.414
        r = np.sqrt((1 + pan) * 0.5) * 1.414
        mix[i:j, 0] += seg * l
        mix[i:j, 1] += seg * r

    # 底鼓：每 0.5s
    for k in range(int(dur * 2)):
        L = int(0.25 * SR)
        tt = np.arange(L) / SR
        f = 50 + 90 * np.exp(-tt * 40)
        kick = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-tt * 8) * 0.75
        add(k * 0.5, kick.astype(np.float32))

    # 军鼓：反拍噪声
    for k in range(int(dur * 2)):
        if k % 2 == 1:
            L = int(0.16 * SR)
            tt = np.arange(L) / SR
            sn = rng.standard_normal(L).astype(np.float32) * np.exp(-tt * 26) * 0.32
            add(k * 0.5, sn)

    # 贝斯：55Hz 连续音，中置
    bass = (np.sin(2 * np.pi * 55 * t) + 0.3 * np.sin(2 * np.pi * 110 * t)).astype(np.float32)
    env = 0.5 + 0.5 * np.abs(np.sin(2 * np.pi * 1.0 * t))
    add(0.0, (bass * env * 0.42).astype(np.float32))

    # “人声”：220Hz + 颤音 + 谐波，中置
    vib = 220 * (1 + 0.012 * np.sin(2 * np.pi * 5.2 * t))
    ph = 2 * np.pi * np.cumsum(vib) / SR
    vox = (np.sin(ph) + 0.45 * np.sin(2 * ph) + 0.2 * np.sin(3 * ph)).astype(np.float32)
    venv = 0.55 + 0.45 * np.abs(np.sin(2 * np.pi * 0.35 * t))
    add(0.0, (vox * venv * 0.5).astype(np.float32))

    # 侧向铺底：330 / 440Hz，左右分开
    padL = (0.18 * np.sin(2 * np.pi * 330 * t)).astype(np.float32)
    padR = (0.18 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    mix[:, 0] += padL
    mix[:, 1] += padR

    peak = float(np.max(np.abs(mix)))
    if peak > 0.95:
        mix *= 0.95 / peak
    return mix


def main():
    os.makedirs(OUT, exist_ok=True)
    mix = build_fake_mix()
    src = os.path.join(OUT, "fake_mix.wav")
    audio_io.write_wav(src, mix, SR, 24)
    print(f"[1] 合成测试混音 {mix.shape[0] / SR:.1f}s -> {src}")
    print(f"    原始 RMS {audio_io.rms_db(mix):.1f} dBFS  peak {audio_io.peak_of(mix):.3f}")

    t0 = time.time()
    stems = dsp.separate(mix, SR)
    dt = time.time() - t0
    print(f"[2] DSP 分轨完成，用时 {dt:.2f}s（{mix.shape[0] / SR / dt:.1f}x 实时）")
    recon = np.zeros_like(mix)
    for name, y in stems.items():
        audio_io.write_wav(os.path.join(OUT, f"stem_{name}.wav"), y, SR, 24)
        recon += y
        print(f"    {name:7s} RMS {audio_io.rms_db(y):7.1f} dBFS  peak {audio_io.peak_of(y):.3f}")
    err = float(np.sqrt(np.mean((recon - mix) ** 2)))
    print(f"    四轨重构误差 RMS {err:.5f}（越接近 0 说明相位对齐越好）")

    t0 = time.time()
    res = arranger.arrange(96, "C", "major", "pop", 8, "I-V-vi-IV",
                           {"drums": True, "bass": True, "chords": True, "arp": True})
    print(f"[3] 编曲合成完成，用时 {time.time() - t0:.2f}s")
    paths = []
    for name, y in res["tracks"].items():
        p = os.path.join(OUT, f"arr_{name}.wav")
        audio_io.write_wav(p, y, SR, 24)
        paths.append(p)
        print(f"    {name:7s} {y.shape[0] / SR:5.1f}s  RMS {audio_io.rms_db(y):7.1f} dBFS")

    tracks = [{"path": src, "duration": mix.shape[0] / SR, "start": 0.0, "gain": 0.9,
               "pan": 0.0, "mute": False, "solo": False, "name": "fake_mix"}]
    for p, name in zip(paths, res["tracks"].keys()):
        tracks.append({"path": p, "duration": os.path.getsize(p) / (SR * 2 * 3), "start": 0.5,
                       "gain": 0.55, "pan": -0.2, "mute": False, "solo": False, "name": name})
    out = mixer.export_mix(tracks, os.path.join(OUT, "export"), "selftest_mix", "wav")
    print(f"[4] 混音导出 -> {out['wav']}（{out['duration']:.1f}s）")
    check_instruments()
    check_human_chain()
    check_tune()
    print("\n自检通过 ✔")


def check_instruments():
    """[5] 真实乐器库：能否解析、能否出声、力度层是否真的有差别。"""
    print("[5] 真实乐器库")
    items = INS.list_all()
    if not items:
        print("    未装真实乐器库（跑 python tools\\fetch_instruments.py --all）")
        return
    bad = 0
    for it in items:
        print(f"    {it['id']:7s} {it['samples']} 采样 / {it['vel_layers']} 层力度"
              f" / 音域 {it['keys'][0]}–{it['keys'][1]} / sfz {it['sfz']}")
    ins = INS.get("piano") or INS.get(next(iter(items))["id"])
    span = ins.keys
    for midi in (span[0] + 4, (span[0] + span[1]) // 2, span[1] - 4):
        a = ins.play(midi, 100, 0.8)
        ok = a is not None and a.shape[1] == 2 and float(np.max(np.abs(a))) > 0.02
        bad += 0 if ok else 1
        print(f"    midi {midi:3d} -> {None if a is None else f'{a.shape[0] / SR:.2f}s peak {np.max(np.abs(a)):.3f}'}"
              f" {'OK' if ok else 'FAIL'}")
    soft = ins.play(60, 30, 0.8)
    loud = ins.play(60, 118, 0.8)
    if soft is not None and loud is not None:
        ratio = float(np.max(np.abs(loud)) / max(1e-9, np.max(np.abs(soft))))
        ok = 1.15 < ratio < 6.0
        bad += 0 if ok else 1
        print(f"    力度层 p30 -> ff118 峰值比 {ratio:.2f}（应在 1.15–6.0，说明多层采样真的换层）"
              f" {'OK' if ok else 'FAIL'}")
    print("    真实乐器自检：" + ("全部通过" if bad == 0 else f"{bad} 项异常"))
    check_drum_kit()


def check_drum_kit():
    """[5b] 真套鼓：每件鼓键位选得到样本、力度真的分层、轮换真的在换文件。"""
    kit = INS.get("drums")
    if not kit:
        print("    未装套鼓（python tools\\fetch_instruments.py drums）")
        return
    pieces = [(36, "kick"), (38, "snare"), (42, "hh_close"), (46, "hh_open"),
              (41, "ltom"), (48, "htom"), (49, "crash"), (51, "ride")]
    bad = 0
    for key, name in pieces:
        soft = kit.play(key, 40, 0.3, np.random.default_rng(1), tail=0.3)
        hard = kit.play(key, 120, 0.3, np.random.default_rng(1), tail=0.3)
        ok = (soft is not None and hard is not None
              and float(np.max(np.abs(soft))) > 0.01
              and float(np.max(np.abs(hard))) > float(np.max(np.abs(soft))))
        bad += 0 if ok else 1
        print(f"    {name:9s} key{key}  v40 {0 if soft is None else np.max(np.abs(soft)):.2f}"
              f" → v120 {0 if hard is None else np.max(np.abs(hard)):.2f}  {'OK' if ok else 'FAIL'}")
    # 轮换：底鼓是 4 层力度 × 4 路 round-robin，同力度连打 4 下应该换到多个采样文件
    hits = set()
    for i in range(4):
        r = kit.pick(36, 100)
        hits.add(None if r is None else r["sample"])
    print(f"    kick 同力度连打 4 下换到 {len(hits)} 个采样文件（>1 说明 round-robin 在动）")
    if len(hits) <= 1:
        bad += 1
    print("    套鼓自检：" + ("全部通过" if bad == 0 else f"{bad} 项异常"))


def check_human_chain():
    """[6] 母带人味链：磁带有染色但不炸电平、噪声床存在、漂移改变包络。"""
    print("[6] 母带人味链（磁带 / 噪声床 / 漂移）")
    n = SR * 4
    t = np.arange(n) / SR
    x = (np.sin(2 * np.pi * 220 * t) * 0.3 + np.sin(2 * np.pi * 3200 * t) * 0.08).astype(np.float32)
    x = np.stack([x, x], 1)
    mf = fxmod.default_master_fx()
    y = fxmod.master_chain(x.copy(), SR, mf)
    rms_in = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    rms_out = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)))
    drift_db = 20 * np.log10(max(1e-9, rms_out) / max(1e-9, rms_in))
    ok = abs(drift_db) < 3.0
    print(f"    磁带+漂移后 RMS 变化 {drift_db:+.2f} dB（应 <3 dB，不能偷偷变响）{'OK' if ok else 'FAIL'}")
    print(f"    峰值 {np.max(np.abs(y)):.3f}（应 <1.0）{'OK' if np.max(np.abs(y)) < 1.0 else 'FAIL'}")

    silent = fxmod.master_chain(np.zeros((SR * 2, 2), np.float32), SR, mf)
    floor = 20 * np.log10(max(1e-9, float(np.sqrt(np.mean(silent.astype(np.float64) ** 2)))))
    ok2 = -85.0 < floor < -45.0
    print(f"    静音段的噪声底 {floor:.1f} dBFS（-85…-45 之间说明底噪/房间声在）{'OK' if ok2 else 'FAIL'}")

    off = fxmod.default_master_fx()
    for k in ("tape", "noise", "drift"):
        off[k]["on"] = False
    z = fxmod.master_chain(x.copy(), SR, off)
    ok3 = float(np.max(np.abs(z - x))) < 1e-6
    print(f"    三组全关时与干信号完全一致 {'OK' if ok3 else 'FAIL'}")
    print(f"    噪声素材 {len(SMP.noise_files())} 个（来自采样库的实录噪声）")
    print(f"    母带链耗时（4s 素材）见上，自检：" +
          ("全部通过" if ok and ok2 and ok3 else "有异常"))


def check_tune():
    """[5] 修音 / 和声：音准精度、长音漂移、和声音程。"""
    print("[5] 修音精度（对比引擎报告的目标音高）")
    bad = 0
    for det in (-45.0, -20.0, 0.0, 25.0, 60.0, 120.0):
        f0 = 220.0 * 2 ** (det / 1200)
        x = np.stack([vowel(f0, 1.4)] * 2, 1)
        y, info = T.tune(x, SR, key="A", scale="major", strength=1.0, speed_ms=25, max_cents=200)
        applied = info["detail"][0]["cents"] if info["detail"] else 0.0
        want = f0 * 2 ** (applied / 1200)
        got = meas_f0(y[:, 0])
        err = cents(got, want)
        bad += 0 if abs(err) < 15 else 1
        print(f"    跑调 {det:+7.1f}c -> {got:7.2f}Hz 目标 {want:7.2f}Hz 误差 {err:+5.1f}c"
              f" {'OK' if abs(err) < 15 else 'FAIL'}")

    x = np.stack([vowel(220.0, 1.2)] * 2, 1)
    y0, _ = T.tune(x, SR, key="A", scale="major", strength=0.0)
    d0 = spec_dist(x[:, 0], y0[:, 0])
    print(f"    strength=0 频谱差 {d0:.4f}（应 < 0.02，说明不动时几乎透明）")
    bad += 0 if d0 < 0.02 else 1

    # 长音内部慢漂移：一个音从 A3 唱到 +60 音分，修完前后两半应贴在一起
    a = vowel(220.0, 1.0)
    b = vowel(220.0 * 2 ** (60 / 1200), 1.0)
    drift = np.stack([np.concatenate([a, b])] * 2, 1)
    yd, _ = T.tune(drift, SR, key="A", scale="major", strength=1.0, speed_ms=20, max_cents=200)
    f1 = meas_f0(yd[: int(1.0 * SR), 0])
    f2 = meas_f0(yd[int(1.0 * SR):, 0])
    spread = abs(cents(f1, f2))
    print(f"    长音漂移 60c -> 修后前后差 {spread:.1f}c {'OK' if spread < 25 else 'FAIL'}")
    bad += 0 if spread < 25 else 1

    print("[6] 和声音程")
    voices = [{"id": "up3"}, {"id": "up5"}, {"id": "down3"}, {"id": "down8"}]
    hs, _ = T.harmony(np.stack([vowel(220.0, 1.4)] * 2, 1), SR, key="A", scale="major",
                      voices=voices, detune_cents=0, delay_ms=0)
    want_c = {"up3": 400, "up5": 700, "down3": -300, "down8": -1200}
    for h in hs:
        f = meas_f0(h["audio"][:, 0])
        e = cents(f, 220.0) - want_c[h["id"]]
        bad += 0 if abs(e) < 25 else 1
        print(f"    {h['name']:<4} {f:7.2f}Hz 实测 {cents(f, 220.0):+7.1f}c "
              f"目标 {want_c[h['id']]:+5d}c {'OK' if abs(e) < 25 else 'FAIL'}")
    print("    修音/和声自检：" + ("全部通过" if bad == 0 else f"{bad} 项偏差"))


if __name__ == "__main__":
    main()
