# StemLab · 本地多轨编曲工作台（社区版）

作者：**小烧**（GitHub [@hole5](https://github.com/hole5)）· Windows / macOS / Linux · Python 3.10+

[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-6f5bd6)](LICENSE)
[![Commercial](https://img.shields.io/badge/commercial-license%20required-e8a33d)](COMMERCIAL-LICENSE.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](requirements.txt)
[![Local only](https://img.shields.io/badge/audio-stays%20on%20your%20machine-2ea44f)](#为什么强调本地)

**把一首做完的歌 —— AI 生成的也行 —— 变成能上架、还能打分轨的专业工程。**

导入 → 一键分轨 → 补鼓/贝斯/和弦 → 每轨混音 → 成品处理（先试听通过再导出）→ WAV / MP3 + 分轨。
全程在你自己的电脑上算，服务只监听 `127.0.0.1`，音频不上传。

## 免费额度

**免费 50 首**（按「解锁过的新歌首数」算，同一首歌重复操作只算一次）。

- 用完后顶部提示「输入授权码」，已完成的工程仍可打开、试听、导出
- 想继续用，向作者索取授权码即可（[开一个 Issue](https://github.com/hole5/StemLab/issues) 或邮件联系）
- 授权码是本机离线校验的，不联网、不上报、不绑定设备

## 安装

```bash
git clone https://github.com/hole5/StemLab.git
cd StemLab
pip install -r requirements.txt
python tools/fetch_samples.py     # 拉真采样音源（可选，不装就只有合成音色）
```

双击 `start.bat`（Windows）或 `python server.py`，浏览器打开 `http://127.0.0.1:8770/`。

## 核心功能

| 模块 | 做什么 |
| --- | --- |
| **导入** | WAV / MP3 / FLAC / M4A / Ogg / AIFF，标题·艺术家·封面一起进工程 |
| **分轨** | 快速分轨（DSP）与高质量分轨（Demucs，自动探测显卡） |
| **编曲** | 按 BPM / 调性 / 和弦生成鼓组、贝斯、和弦铺底、琶音，17 件真采样乐器 |
| **一键智能配乐** | 先分析原曲速度、拍位、调性、和弦、段落与节奏型，再按律动生成分轨伴奏 |
| **主旋律配器** | 从原曲提旋律，用不同乐器做重奏 / 和声层 |
| **乐谱** | 音频 → 五线谱，可导出 MusicXML / PDF / SVG |
| **音符编辑** | MIDI 逐音改音高、时值、力度、位置 |
| **混音** | 每轨音量 / 声像 / 效果器 / 智能混音 |
| **成品处理** | 响度归一、头尾裁剪、结尾淡出，先试听再导出 |

## 为什么强调本地

AI 写歌最容易卡在三个地方：成品只有一坨立体声、结尾截断 + 响度不达标、上传后文件标签全丢。
StemLab 把这三件事都放在你自己的机器上解决：音频不出本机，没有账号、没有上传、没有时长限制。

## 授权

个人 / 学习 / 研究 / 公益免费；**任何商业用途都需要书面授权**，见 [COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md)。
第三方组件与许可例外见 [NOTICE.md](NOTICE.md)。

![主界面](docs/screenshot-main.png)
