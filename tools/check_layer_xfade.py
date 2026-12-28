import sys, time
import numpy as np
sys.path.insert(0, r"D:\StemLab")
from engine import instruments as I

I._SCAN_CACHE["ts"] = 0.0
I._INSTS.clear()

def feat(y):
    m = y.mean(axis=1)
    f = np.abs(np.fft.rfft(m))
    fr = np.fft.rfftfreq(len(m), 1 / 48000.0)
    return float((f * fr).sum() / max(f.sum(), 1e-9)), float(np.sqrt((m ** 2).mean()))

for iid, midi in (("erhu", 62), ("squidpipes", 60), ("flute", 72), ("piano", 60)):
    inst = I.get(iid)
    if not inst:
        print(iid, "missing")
        continue
    print(f"\n{iid}  layers={inst.info()['vel_layers']}")
    prev = None
    for vel in (40, 50, 55, 60, 63, 64, 68, 72, 80, 90, 110):
        y = inst.play(midi, vel, 0.9, tail=0.15)
        c, r = feat(y)
        pair = inst._layer_pair(midi, vel)
        tag = "xfade w=%.2f" % pair[2] if pair else "-"
        jump = "" if prev is None else " dC=%+5.0f" % (c - prev)
        print(f"  vel{vel:3d} centroid={c:7.0f} rms={r:.4f} {tag}{jump}")
        prev = c

# 性能：200 个音的长度
for iid in ("erhu", "piano"):
    inst = I.get(iid)
    I.clear_play_cache()
    t0 = time.time()
    for i in range(200):
        inst.play(60 + i % 12, 50 + (i * 7) % 60, 0.5, tail=0.1)
    print(f"\n{iid}: 200 notes {time.time()-t0:.2f}s (含首次读样本)")
