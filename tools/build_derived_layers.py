"""给"真单层"乐器库补力度层：用库里已有的**另一套真实录音**当第二层。

背景：erhu 的 sus 采样是单一力度（CC1 控音量，SFZ 里 amp_veltrack=0），
squidpipes 的 long_clean 只有一层。这类库在我们引擎里力度只改音量，
听上去"电子"。这两个库里都录了同一件乐器的另一种奏法/音色：

  * erhu：`Samples/st/*`（sul tasto 泛音奏法，轻、柔、少高频）↔ `Samples/sus/*`（常规弓法）
  * squidpipes：`Samples/long_clean/*`（干净哨音）↔ `Samples/long_dirty/*`（带气声、糙）

用它们做 lovel 0-63 / 64-127 两层，是**真录音、真音色差异**，
但不是原库原生的力度分层（原生就没录），文档里如实标注。

用法：python tools\\build_derived_layers.py
"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")


def read(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read().replace("\r\n", "\n")


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"写出 {os.path.relpath(path, ROOT)}  {len(text)} 字节")


def region_blocks(text: str) -> list[str]:
    """按 `<region>` 切块，返回每块的原文（含头）。"""
    idx = [m.start() for m in re.finditer(r"<region>", text)]
    out = []
    for i, s in enumerate(idx):
        e = idx[i + 1] if i + 1 < len(idx) else len(text)
        out.append(text[s:e].strip())
    return out


def with_vel(block: str, lo: int, hi: int, gain_db: float = 0.0) -> str:
    """在原 region 块里塞 lovel/hivel/volume（已有的同名 opcode 先删掉）。"""
    block = re.sub(r"^\s*(lovel|hivel|volume)=.*$", "", block, flags=re.M)
    lines = [ln for ln in block.split("\n") if ln.strip()]
    lines.insert(1, f"lovel={lo}")
    lines.insert(2, f"hivel={hi}")
    if abs(gain_db) > 0.01:
        lines.insert(3, f"volume={gain_db:g}")
    return "\n".join(lines)


def build(header: str, layers: list[tuple[str, int, int, str, float]]) -> str:
    """layers: [(map_file, lovel, hivel, label, gain_db)]"""
    body = [header.rstrip()]
    for src, lo, hi, label, g in layers:
        blocks = region_blocks(read(os.path.join(SAMPLES, src)))
        body.append(f"\n// ---- 力度层 {lo}-{hi}：{label}（{len(blocks)} 个 region，volume {g:+g} dB）")
        for b in blocks:
            body.append(with_vel(b, lo, hi, g))
    return "\n\n".join(body) + "\n"


def main() -> None:
    # 1) 二胡：sul tasto（轻）→ sus（常规弓法，重）
    out = build(
        """// 二胡 · 双层力度（由 tools/build_derived_layers.py 生成，勿手改）
// 说明：本库原生只有单层 sus 采样（力度靠 CC1）。这里用库内**另一种真实奏法**
// 当轻奏层：Samples/st（sul tasto 泛音位奏法）↔ Samples/sus（常规弓法）。
// 两层都是真录音，音色差异真实，但不是原库原生力度分层。
// 音域 50-69（D5-A6），每键保留原库的 2 次 round-robin。""",
        [("erhu/Programs/modules/maps/erhu_st_map.sfz", 1, 63, "sul tasto 轻奏", 7.0),
         ("erhu/Programs/modules/maps/erhu_sus_map.sfz", 64, 127, "常规弓法", 0.0)],
    )
    write(os.path.join(SAMPLES, "erhu", "Programs", "00-erhu_dynamic.sfz"), out)

    # 2) squidpipes：long_clean（干净）→ long_dirty（气声/糙）
    out = build(
        """// Squidpipes · 双层力度（由 tools/build_derived_layers.py 生成，勿手改）
// 说明：本库原生 long_clean / long_dirty 各自单层。这里把两种真实音色叠成两层：
// 轻奏走 clean（干净哨音），重奏走 dirty（带气声、更糙、高频更多）。
// 真实录音，非原生力度分层。""",
        [("squidpipes/Programs/mappings/long_clean.sfz", 1, 63, "clean 干净", 0.0),
         ("squidpipes/Programs/mappings/long_dirty.sfz", 64, 127, "dirty 气声", 8.0)],
    )
    write(os.path.join(SAMPLES, "squidpipes", "Programs", "00-squidpipes_dynamic.sfz"), out)


if __name__ == "__main__":
    main()
