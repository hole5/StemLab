"""ACE-Step 1.5 本地/远程服务客户端。

StemLab 自己不做生成式作曲，编曲是规则合成 + 采样库；想要"生成式"的一段伴奏，
可以外挂一个 ACE-Step 服务（本机 :8001，或你自己的云主机 / 按次计费的推理服务），
本模块负责与它对话，把生成好的音频拉回来变成普通音轨。

协议对齐 ACE-Step 的 REST 服务（acestep/api/http）：
    GET  /health               探活
    GET  /v1/models            可选，列出模型
    POST /release_task         提交生成任务 → {"task_id": ...}
    POST /query_result         查询任务 → 结果里给音频文件路径
    GET  /v1/audio?path=...    按路径取回音频

只依赖标准库，服务不可达时就安静地报错，不影响其它功能。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS = os.path.join(ROOT, "data", "settings.json")

DEFAULT = {
    "base": "http://127.0.0.1:8001",
    "api_key": "",
    "model": "acestep-v15-turbo",
    "inference_steps": 8,
    "audio_format": "wav",
    "timeout": 30,
}

# 任务状态：0 排队，1 运行，2 完成，-1/其它 失败
STATUS_LABEL = {0: "排队中", 1: "生成中", 2: "完成", 3: "完成"}


# ---------------------------------------------------------------- 配置

def load_config() -> dict:
    cfg = dict(DEFAULT)
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            blob = json.load(f)
        if isinstance(blob.get("ace"), dict):
            for k, v in blob["ace"].items():
                if k in DEFAULT and v is not None:
                    cfg[k] = v
    except (OSError, ValueError):
        pass
    return cfg


def save_config(patch: dict) -> dict:
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in DEFAULT:
            cfg[k] = v
    cfg["base"] = _clean_base(cfg.get("base"))
    cfg["inference_steps"] = max(1, min(60, int(cfg.get("inference_steps") or 8)))
    cfg["timeout"] = max(5, min(600, int(cfg.get("timeout") or 30)))
    try:
        os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
        blob = {}
        if os.path.isfile(SETTINGS):
            try:
                with open(SETTINGS, encoding="utf-8") as f:
                    blob = json.load(f) or {}
            except ValueError:
                blob = {}
        blob["ace"] = cfg
        tmp = SETTINGS + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(blob, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS)
    except OSError:
        pass
    return cfg


def _clean_base(base: str | None) -> str:
    b = (base or DEFAULT["base"]).strip().rstrip("/")
    if not b.startswith(("http://", "https://")):
        b = "http://" + b
    return b[:200]


# ---------------------------------------------------------------- HTTP

def _request(path: str, payload: dict | None = None, cfg: dict | None = None,
             timeout: float | None = None, raw: bool = False):
    cfg = cfg or load_config()
    url = cfg["base"] + path
    data = None
    headers = {"Accept": "application/json", "User-Agent": "StemLab/1.0"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + str(cfg["api_key"])
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout or cfg["timeout"]) as r:
        body = r.read()
    return body if raw else json.loads(body.decode("utf-8", "replace") or "{}")


def probe(cfg: dict | None = None) -> dict:
    """探活 + 尽量列出模型；任何一步失败都返回 reachable=False 而不是抛异常。"""
    cfg = cfg or load_config()
    out = {"ok": True, "base": cfg["base"], "reachable": False,
           "models": [], "error": ""}
    try:
        _request("/health", cfg=cfg, timeout=8)
        out["reachable"] = True
    except urllib.error.HTTPError as e:
        out["reachable"] = e.code < 500          # 4xx 说明服务在，只是没这个路由
        out["error"] = f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        out["error"] = _short(e)
        return out
    try:
        models = _request("/v1/models", cfg=cfg, timeout=8)
        data = models.get("data") or models.get("models") or []
        if isinstance(data, list):
            out["models"] = [m.get("id") or m.get("name") if isinstance(m, dict) else str(m)
                             for m in data][:20]
    except Exception:  # noqa: BLE001
        pass
    return out


def _short(e: Exception) -> str:
    s = str(e)
    if isinstance(e, urllib.error.URLError):
        s = str(e.reason)
    return s[:200]


# ---------------------------------------------------------------- 生成流程

def submit(prompt: str, *, lyrics: str = "", duration: float = 30.0, bpm: int | None = None,
           key_scale: str = "", time_signature: str = "",
           steps: int | None = None, model: str | None = None,
           cfg: dict | None = None) -> dict:
    """提交一个 text2music 任务，返回 {"task_id": ...}。"""
    cfg = cfg or load_config()
    payload = {
        "prompt": (prompt or "")[:1200],
        "lyrics": (lyrics or "")[:6000],
        # 纯伴奏：让模型按 instrumental 理解（多数 ACE 版本认这个写法）
        "thinking": False,
        "task_type": "text2music",
        "audio_duration": float(max(4.0, min(600.0, duration))),
        "inference_steps": int(steps or cfg["inference_steps"]),
        "audio_format": cfg.get("audio_format") or "wav",
        "model": model or cfg.get("model") or None,
        "use_random_seed": True,
    }
    if bpm:
        payload["bpm"] = int(max(40, min(220, bpm)))
    if key_scale:
        payload["key_scale"] = key_scale
    if time_signature:
        payload["time_signature"] = time_signature
    res = _request("/release_task", payload, cfg=cfg)
    data = res.get("data") if isinstance(res.get("data"), dict) else res
    task_id = (data or {}).get("task_id") or (data or {}).get("id")
    if not task_id:
        raise RuntimeError(f"服务没有返回 task_id：{json.dumps(res, ensure_ascii=False)[:200]}")
    return {"task_id": str(task_id), "queue_position": (data or {}).get("queue_position")}


def query(task_id: str, cfg: dict | None = None) -> dict:
    """查询任务状态，返回 {"status": int, "label": str, "progress": str, "files": [路径]}。"""
    cfg = cfg or load_config()
    res = _request("/query_result", {"task_id_list": json.dumps([task_id])}, cfg=cfg)
    items = res.get("data") if isinstance(res.get("data"), list) else []
    if not items:
        return {"status": 0, "label": "排队中", "progress": "", "files": []}
    item = items[0] if isinstance(items[0], dict) else {}
    status = item.get("status")
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 1 if item.get("progress_text") else 0
    raw = item.get("result")
    parsed = []
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = []
    elif isinstance(raw, list):
        parsed = raw
    files = []
    for it in parsed if isinstance(parsed, list) else []:
        if not isinstance(it, dict):
            continue
        f = it.get("file") or it.get("audio_path") or it.get("path")
        if f:
            files.append(str(f))
        for k in ("audio_paths", "files"):
            for extra in (it.get(k) or []):
                if isinstance(extra, str):
                    files.append(extra)
    if files and status in (0, 1):
        status = 2      # 有产物就算完成，不同版本状态码不完全一致
    return {"status": status, "label": STATUS_LABEL.get(status, "未知"),
            "progress": str(item.get("progress_text") or "")[:200],
            "files": files[:8]}


def fetch_audio(file_path: str, dst: str, cfg: dict | None = None) -> str:
    """把服务端生成的音频拉回本地。file_path 是服务端路径，dst 是本地目标 .wav。"""
    cfg = cfg or load_config()
    q = urllib.parse.urlencode({"path": file_path})
    body = _request(f"/v1/audio?{q}", cfg=cfg, timeout=max(60, cfg["timeout"]), raw=True)
    tmp = dst + ".part"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(tmp, "wb") as f:
        f.write(body)
    os.replace(tmp, dst)
    return dst


def info() -> dict:
    cfg = load_config()
    p = probe(cfg)
    return {"config": {k: cfg[k] for k in ("base", "model", "inference_steps", "audio_format")},
            "has_key": bool(cfg.get("api_key")),
            "reachable": p["reachable"], "models": p["models"], "error": p["error"]}
