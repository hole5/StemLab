# StemLab · 本地多轨编曲工作台

作者：**小烧**（GitHub [@hole5](https://github.com/hole5)）· Windows / macOS / Linux · Python 3.10+

[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-6f5bd6)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](requirements.txt)
[![Local only](https://img.shields.io/badge/audio-stays%20on%20your%20machine-2ea44f)](#数据不出本机)
[![No account](https://img.shields.io/badge/no%20signup-no%20upload-2ea44f)](#数据不出本机)
[![Live demo](https://img.shields.io/badge/demo-stemlab.aifk.uk-7c5cff)](https://stemlab.aifk.uk)

**把一首做完的歌 —— AI 生成的也行 —— 变成能上架、还能打分轨的专业工程。**

导入 → 一键分轨 → 补鼓 / 贝斯 / 和弦 → 每轨混音 → 成品处理（先试听通过再导出）→ WAV / MP3 + 分轨。
全程在你自己的电脑上算，服务只监听 `127.0.0.1`，不注册账号、不上传音频。

> **想先看效果**：在线演示站 <https://stemlab.aifk.uk> —— 浏览器打开就能用，邮箱验证码或 Google 账号登录，
> 不用装 Python、不用自己的显卡。演示站与本仓库同一份引擎，功能一致；想完全离线、音频不出本机，按下面三步在本地跑。

![主界面](docs/screenshot-main.png)

---

## 一眼看到的能力

### 分轨：一条成品变 4~5 条可编辑轨

快速分轨（DSP，秒级）与高质量分轨（Demucs，自动探测显卡）两档，人声、鼓、贝斯、其他分开落轨，轨道直接进时间线可编辑。

![分轨与时间线](docs/screenshot-timeline-fit.png)

### 混音台：每轨独立音量、声像、效果器

多轨波形 + 混音台头部，逐轨推子、独奏、静音、效果链，所见即所听。

| 混音台（多轨 + 智能混音入口） | 效果器面板 |
| --- | --- |
| ![混音台](docs/screenshot-mixer-head.png) | ![效果器](docs/screenshot-fx.png) |

### 智能混音：按曲子本身给每轨定位置

先分析原曲的速度、拍位、调性、和弦与段落，再逐轨给出增益 / 声像 / 压缩建议，金色上限标提示是否会碰到削波。

![智能混音](docs/screenshot-mixpanel.png)

### 编曲：真采样乐器，不是合成音色拼凑

17 件真采样乐器（含套鼓），按 BPM / 调性 / 和弦生成鼓组、贝斯、和弦垫、琶音与副鼓 fill，带力度弧线与微演奏细节。

| 编曲面板 | 17 件乐器库 |
| --- | --- |
| ![编曲](docs/screenshot-arrange.png) | ![乐器库](docs/screenshot-instruments-17.png) |

### 一键智能配乐 / 主旋律配器

按原曲真实拍点逐小节对齐，生成跟随律动的分轨伴奏；还能从原曲提旋律，用不同乐器做重奏与和声层。

![主旋律对位](docs/screenshot-melody-counter.png)

### 乐谱：音频 → 五线谱，可导出

识别音高与时值，生成五线谱 / 简谱视图，导出 MusicXML、PDF、SVG，直接进打谱软件。

![乐谱](docs/screenshot-score.png)

### 音符编辑：MIDI 级逐音改

每个音都能单独调音高、时值、力度、位置，带撤销重做——改完立刻听，不用重跑整首。

| 音符编辑 | 撤销 / 重做 |
| --- | --- |
| ![音符编辑](docs/screenshot-midi-editor.png) | ![撤销](docs/screenshot-midi-undo.png) |

### 成品处理：先试听通过，再导出

响度归一、头尾裁剪、结尾淡出、发布前自检，全部在工程内可试听对比，满意了再出 WAV / MP3 与分轨。
导出文件会写入一条 `TXXX:StemLab` 元数据（形如 `StemLab 1.0 · 导出于 2026-12-30 01:33`），在 Mp3tag / foobar 里能看到来源；它不碰音频数据、听不出来，也可以在导出前关掉。

| 导出 | 发布自检 |
| --- | --- |
| ![导出](docs/screenshot-export.png) | ![发布自检](docs/screenshot-release-check.png) |

---

## 安装（3 步）

```bash
git clone https://github.com/hole5/StemLab.git
cd StemLab
pip install -r requirements.txt
python tools/fetch_samples.py     # 拉真采样音源（可选；不装就只有合成音色）
```

双击 `start.bat`（Windows），或 `python server.py`，浏览器打开 `http://127.0.0.1:8770/`。
想让高质量分轨走显卡，再跑一次 `tools\install-demucs.bat`。

## 第一次用它，就这样走

1. 拖一首 WAV / MP3 进去（自动读标题、艺术家、封面）
2. 点「分轨」，等几秒到几十秒
3. 点「智能配乐」补鼓 / 贝斯 / 和弦，或用「编曲」手动挑乐器
4. 混音台调推子，试听满意
5. 「成品处理」勾淡出 / 归一，导出 WAV + 分轨

## 功能对照

| 模块 | 能做什么 |
| --- | --- |
| **导入** | WAV / MP3 / FLAC / M4A / Ogg / AIFF；标签与封面一起进工程 |
| **分轨** | 快速分轨（DSP）、高质量分轨（Demucs / GPU 可选） |
| **编曲** | 鼓组、贝斯、和弦铺底、琶音、副鼓 fill；17 件真采样乐器、多层力度轮换 |
| **智能配乐** | 分析速度 / 拍位 / 调性 / 和弦 / 段落 / 节奏型后按律动生成，逐小节对齐 |
| **配器** | 从原曲提旋律做重奏、加和声层，按音域分配乐器 |
| **乐谱** | 五线谱 / 简谱显示，导出 MusicXML / PDF / SVG |
| **音符编辑** | MIDI 逐音改音高、时值、力度、位置，撤销重做 |
| **混音** | 每轨音量 / 声像 / 效果器 / 智能混音建议 |
| **成品处理** | 响度归一、头尾裁剪、结尾淡出、发布自检、WAV / MP3 / 分轨导出 |
| **批量** | 整文件夹批量补淡出、裁静音、写标签 |

## 数据不出本机

- 服务只绑定 `127.0.0.1`，音频、波形、工程都在你自己的磁盘（`data/`）
- 没有账号、没有上传、没有时长限制、没有水印
- 需要外部模型的只有两处：Demucs 分轨模型与 ffmpeg，首次运行时下载，之后离线可用

## 授权

个人、学习、研究、公益 / 教育免费使用；**任何商业用途需要书面授权**（对外提供服务收费、嵌入产品、公司内生产使用等），
详见 [COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md)。第三方组件与许可例外见 [NOTICE.md](NOTICE.md)。

想聊功能、报 bug、要授权，直接开 [Issue](https://github.com/hole5/StemLab/issues) 或找作者。
