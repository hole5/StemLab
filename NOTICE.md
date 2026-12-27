# Third-Party Notices · 第三方组件与许可

本仓库 **只包含原创源码**（Python 服务端 + 原生 ES Module 前端，作者：小烧 / hole5）。
下列组件体积大或涉及各自许可，**不随仓库分发**，由 `start.bat`、`tools\fetch_instruments.py`、`tools\install-demucs.bat` 在运行时下载/安装。

| 组件 | 用途 | 许可证 | 获取方式 |
| --- | --- | --- | --- |
| **FFmpeg**（BtbN Windows 构建） | 解码 MP3/M4A/FLAC/OGG；MP3 备用编码 | LGPL-2.1+ / GPL-2.0+（取决于构建，本项目使用共享库无需 `--enable-gpl` 的构建产物，仅作独立进程调用） | `start.bat` 下载到 `bin\ffmpeg.exe`，不打进仓库 |
| **Demucs v4 (htdemucs)** | 神经网络高质量分轨（可选） | MIT | `tools\install-demucs.bat` 装到独立虚拟环境 `venv-demucs\` |
| **PyTorch** | Demucs 运行时 | BSD-3-Clause | 随 Demucs 安装 |
| **NumPy** | 全部 DSP 计算 | BSD-3-Clause | `pip install numpy` |
| **soundfile / libsndfile** | 仅装采样库时读 FLAC | BSD-3-Clause / LGPL-2.1 | `pip install soundfile` |
| **lameenc** | 导出 MP3（不依赖 ffmpeg） | LGPL-2.1 | `pip install lameenc` |
| **mutagen** | 读写音频标签与封面 | **GPL-2.0-or-later** | `pip install mutagen` |
| **Virtuosity Drums** | 原声套鼓采样（10 件 / 160 采样） | **CC0-1.0** | `python tools\fetch_instruments.py drums` |
| **Splendid Grand Piano** | 钢琴采样 | CC0-1.0（源自 sfzinstruments） | 同上 |
| **swagbass / Emily Guitar** 等 SFZ 音源 | 贝斯 / 吉他采样 | 见 sfzinstruments 各库 README（CC0 或自由使用） | 同上 |
| **GregSullivan.E-Pianos** | Wurlitzer EP200 电钢采样 | **CC0-1.0** | `python tools\fetch_instruments.py epiano` |
| **jlearman.jRhodes3c** | Fender Rhodes 电钢采样（循环点） | **CC0-1.0** | `python tools\fetch_instruments.py rhodes` |
| **OrgueEglise** | 教堂管风琴采样 | **CC0-1.0** | `python tools\fetch_instruments.py organ` |
| **karoryfer-bigcat.cello** | 大提琴（弓奏 / 拨奏 / 断奏） | **CC0-1.0** | `python tools\fetch_instruments.py cello` |
| **Terkelsen.Marimba** | 马林巴采样 | **CC0-1.0** | `python tools\fetch_instruments.py marimba` |
| **Ixox.Flute** | 长笛采样 | **CC0-1.0** | `python tools\fetch_instruments.py flute` |
| **Karoryfer Bear Sax** | 萨克斯独奏（单音/双音） | **CC0-1.0** | `python tools\fetch_instruments.py sax` |
| **aliexpress-erhu** | 二胡（长音/短音/顿弓/靠指板） | **CC0-1.0**（sfzinstruments 社区） | `python tools\fetch_instruments.py erhu` |
| **Karoryfer War Tuba** | 大号（Sousaphone） | **CC0-1.0** | `python tools\fetch_instruments.py tuba` |
| **jlearman SteelDrum** | C 调中音钢鼓 | **Unlicense / CC0** | `python tools\fetch_instruments.py steeldrum` |
| **Karoryfer Cithara Barbarica** | 中世纪十弦里拉琴（金属弦） | **CC0-1.0** | `python tools\fetch_instruments.py cithara` |
| **ganjo** | 六弦班卓琴（itsclipping） | **CC0-1.0** | `python tools\fetch_instruments.py ganjo` |
| **Karoryfer Squidpipes** | 风笛（含持续低音 drone） | **CC0-1.0** | `python tools\fetch_instruments.py squidpipes` |
| **ACE-Step 1.5**（可选，未内置） | 生成式伴奏 / 补声部 | **MIT**（代码与权重均为 MIT，Copyright (c) 2026 ACEStep；旧版 ACE-Step v1 为 Apache-2.0） | 自行按 `docs/ACE-Step接入.md` 接入，模型卡明确允许商用生成 |

## GPL 说明（重要）

`mutagen` 是 GPL-2.0-or-later。为遵守其许可，**仅 `engine/tags.py` 这一个文件额外以 GPL-2.0-or-later 提供**；
你可以单独取用该文件并遵守 GPL；本项目其余部分仍按 PolyForm Noncommercial 1.0.0 授权。
如果商用授权方不需要标签功能，也可以移除 `engine/tags.py` 与「文件资料」面板后使用其余代码。

ffmpeg 以独立可执行文件、通过命令行/管道调用的方式使用，不进行静态或动态链接，因此不构成本项目的衍生作品；
如果你重新分发 ffmpeg 二进制，请自行遵守其 LGPL/GPL 条款并附上许可证文本与源码获取方式。

## 采样库与音频内容

`fetch_instruments.py` 只下载上述开源/CC0 采样，全部装完约 **2.3 GB**（按需单个装，比如只加萨克斯 + 二胡约 220 MB），位于 `samples\`（已 `.gitignore`，不进仓库）。
仓库内不含任何商业音源、商业歌曲或用户上传音频。

