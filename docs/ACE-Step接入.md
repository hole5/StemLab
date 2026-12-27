# 把 ACE-Step 1.5 接进 StemLab

> **许可结论（已核对，2026-12）**：`ACE-Music/ACE-Step-1.5` 的代码与权重都是 **MIT**
> （`LICENSE`：Copyright (c) 2026 ACEStep），模型卡明确写"生成结果可用于商业用途"；
> 只有旧的 `ace-step/ACE-Step` v1 是 Apache-2.0。两者商用都没问题，**本仓库引用 1.5 系**。

StemLab 自己不做"生成式作曲"——编曲是规则合成 + 采样库，确定、离线、免费。
想要大模型那种音色，就外挂一个 **ACE-Step 1.5** 服务。StemLab 的「AI 生成」面板
只负责：发提示词 → 轮询任务 → 把音频拉回来变成普通音轨。剩下的分轨、音量、混音、
导出全都照旧。

---

## 一、先搞清楚它能给你什么

| 能力 | 说明 | 对你的用处 |
|---|---|---|
| Text2Music | 一句话生成 10 秒–10 分钟伴奏/歌曲 | 直接替换规则化的伴奏 |
| Extract / Lego | 从整首歌里抠出人声/鼓/贝斯，或给已有歌补一个声部 | 补编曲音色 |
| Repaint | 指定区间重绘 | 换掉某段不满意的伴奏 |
| LoRA 微调 | 官方数字：8 首歌、3090 12GB、约 1 小时 | 训练自己的风格（需要 12GB 卡） |

**它的 decoder（VAE，约 320 MB）不能拿来做别的事**：那是把"它自己的 latent"还原成
音频的，只服务它自己的生成管线，接不到 StemLab 的加性合成上。所以别指望用它救音色，
要用就用整条生成链路。

---

## 二、显存档位（官方 README 的硬数据）

| 显存 | 能跑 | 语言模型 | 备注 |
|---|---|---|---|
| ≤6 GB | 2B turbo DiT | 关闭 | INT8 量化 + 全部 CPU offload，最慢、质量最低 |
| 6–8 GB | 2B turbo | 0.6B | 轻量 LM |
| 8–16 GB | 2B turbo/sft | 0.6B / 1.7B | 推荐甜点区 |
| 16–20 GB | 2B sft 或 XL turbo | 1.7B | XL 要 offload |
| ≥24 GB | XL sft | 4B | 最佳质量 |

模型体积（HF 上 `ACE-Step/Ace-Step1.5` 的实际文件）：`acestep-v15-turbo` 4.6 GB、
`vae` 0.32 GB、`acestep-5Hz-lm-1.7B` 3.5 GB、`Qwen3-Embedding-0.6B` 1.1 GB。
4 GB 卡只需要前两个 + Embedding，约 6 GB 磁盘。

**本机实话**：GTX 1050 Ti 是 Pascal（sm_61），不支持 bf16，只能 int8 + CPU offload，
生成 30 秒伴奏大概要几十分钟到小时级，音质还是最低档。**这台机器上不建议本地跑**，
接云端或换卡更实际。

---

## 三、本机安装（换卡后照这个来）

代码已经下好在 `D:\ACE-Step-1.5`（GitHub `ACE-Music/ACE-Step-1.5`，MIT）。

```bat
:: 1) 建独立环境（官方要求 Python 3.11–3.12）
py -3.12 -m venv D:\ACE-Step-1.5\.venv

:: 2) 装依赖（Windows 走 cu128 轮子，约 2.5 GB torch）
D:\ACE-Step-1.5\.venv\Scripts\python.exe -m pip install -U pip
D:\ACE-Step-1.5\.venv\Scripts\python.exe -m pip install -r D:\ACE-Step-1.5\requirements.txt

:: 3) 装本体
D:\ACE-Step-1.5\.venv\Scripts\python.exe -m pip install -e D:\ACE-Step-1.5

:: 4) 启动 API 服务（默认 :8001）
cd /d D:\ACE-Step-1.5
start_api_server.bat
```

模型会在首次运行时自动下载（`HF_ENDPOINT=https://hf-mirror.com` 已设成用户环境变量）。
也可以手动只下 4 GB 档需要的三个：

```python
from huggingface_hub import snapshot_download
for repo in ("ACE-Step/Ace-Step1.5",):
    snapshot_download(repo, allow_patterns=["acestep-v15-turbo/*", "vae/*",
                                            "Qwen3-Embedding-0.6B/*"])
```

> 依赖里有两个坑：`torchao` 必须 `>=0.16,<0.17`（否则和 torch 2.7.1 冲突，
> 报 `cannot import name 'ScalingType'`）；`flash-attn` 是 cp311 限定，
> Python 3.12 上会自动跳过，不影响推理。

---

## 四、在 StemLab 里用

1. 打开 `http://127.0.0.1:8770/`，点顶栏「**AI 生成**」。
2. 服务地址填 `http://127.0.0.1:8001`（本机）或你的云主机地址；需要鉴权就填 API Key。
3. 点「**测试连接**」——成功会显示模型列表。
4. 写提示词（英文效果更稳），填时长、步数、BPM，点「**开始生成**」。
5. 面板会每 2.5 秒轮询，完成后自动把音频导入成一条新音轨（青色标 `AI`）。

没有 GPU / 没装 ACE 也能先验收整条链路：仓库自带一个假服务

```bat
python tools\mock_ace.py
```

然后把服务地址改成 `http://127.0.0.1:8101`，点「测试连接」→「开始生成」，
两三次轮询后会得到一段真音频（用 StemLab 自己的编曲器合成，只为验证接口）。

**已实测走通（2026-12-27）**：`POST /api/ace/config {base:8101}` → `reachable=True`、
`models=[acestep-v15-turbo, mock]` → `/api/ace/generate` 返回 `mock-...` 任务号 →
第一次轮询 `生成中` → 第二次轮询 `done=true`，工程里自动多出一条 `AI 生成` 轨。
注意假服务要现场合成 30 秒音频，**默认 `timeout=30` 会等超时**，联调时把设置里
超时改成 180 秒即可（真服务是异步排队，不受这个影响）。

---

## 五、StemLab 用的协议（自己写服务也照这个实现）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/health` | 探活 |
| GET | `/v1/models` | 列出模型（可选） |
| POST | `/release_task` | 提交任务，返回 `{"data":{"task_id":...}}` |
| POST | `/query_result` | 传 `{"task_id_list": "[\"id\"]"}`，返回 `{"data":[{"task_id","status","result","progress_text"}]}`，`result` 是 JSON 字符串，元素里带 `file` |
| GET | `/v1/audio?path=<服务端路径>` | 按路径取回音频 |

状态码：`0` 排队、`1` 生成中、`2` 完成。StemLab 侧的实现见 `engine/ace.py`。

---

## 六、不想本机跑：云端按次计费

把 `ACE_BASE` 指到任何实现了上面协议的网关即可（自己用 FastAPI 包一层 fal.ai /
Replicate / 自己的 GPU 服务器都行）。StemLab 不绑定具体厂商，只认这套 HTTP 契约，
所以换供应商不用改前端。
