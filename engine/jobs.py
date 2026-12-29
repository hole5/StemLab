"""异步任务池：Demucs 分轨、编曲这类十几分钟的任务不能堵在 HTTP 请求里。

- 线程池 2 个 worker，Demucs 额外加全局 GPU 锁（并发恒为 1）
- 进度写 jobs 表，前端轮询 /api/jobs/<id>
- 任务完成时按实际耗时/时长记账（demucs_min 配额）
"""
from __future__ import annotations

import math
import os
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

from . import db
from . import project as project_mod
from . import entitlements as ent
from . import audio_io

_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()
_gpu_lock = threading.Lock()
_cancel: set[str] = set()


class Cancelled(Exception):
    pass


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sljob")
        return _pool


def _row(job_id: str) -> dict | None:
    return db.one("SELECT * FROM jobs WHERE id=?", (job_id,))


def submit(user_id: str, ws: dict, kind: str, params: dict) -> dict:
    jid = "j_" + uuid.uuid4().hex[:12]
    now = time.time()
    db.x("INSERT INTO jobs(id,user_id,ws_id,kind,status,progress,stage,params,queued_at) "
         "VALUES(?,?,?,?,?,?,?,?,?)",
         (jid, user_id, ws.get("id"), kind, "queued", 0, "排队中",
          db.jdump(params or {}), now))
    ent.audit(user_id, "job.submit", jid, {"kind": kind})
    _get_pool().submit(_run, jid, user_id, ws.get("root") or "", kind, params or {})
    return {"job_id": jid, "status": "queued"}


def _set(jid: str, **kw) -> None:
    cols, args = [], []
    for k, v in kw.items():
        cols.append("%s=?" % k)
        args.append(v)
    args.append(jid)
    db.x("UPDATE jobs SET %s WHERE id=?" % ",".join(cols), tuple(args))


def _upd(jid: str, pct: float, stage: str) -> None:
    if jid in _cancel:
        raise Cancelled()
    _set(jid, progress=max(0.0, min(1.0, float(pct))), stage=stage)


def _run(jid: str, user_id: str, root: str, kind: str, params: dict) -> None:
    project_mod.set_root(root or None)
    started = time.time()
    _set(jid, status="running", started_at=started, progress=0.02, stage="准备中")
    try:
        if kind == "separate":
            res = _task_separate(jid, params)
        elif kind == "arrange":
            res = _task_arrange(jid, params)
        else:
            raise ValueError("未知任务类型：%s" % kind)
        elapsed = time.time() - started
        _set(jid, status="done", progress=1.0, stage="完成", result=db.jdump(res),
             ended_at=time.time())
        if kind == "separate" and (params.get("engine") == "demucs"):
            minutes = float(res.get("minutes") or 0)
            if minutes > 0:
                ent.consume(user_id, "demucs_min", minutes, {"job": jid})
                _set(jid, gpu_sec=elapsed)
    except Cancelled:
        _set(jid, status="canceled", stage="已取消", ended_at=time.time())
    except Exception as e:
        traceback.print_exc()
        _set(jid, status="failed", stage="失败", error=str(e)[:400], ended_at=time.time())
    finally:
        _cancel.discard(jid)


def _task_separate(jid: str, params: dict) -> dict:
    from . import dsp
    track_id = params.get("trackId")
    engine = params.get("engine") or "dsp"
    want = params.get("stems") or ["vocals", "drums", "bass", "other"]
    state = project_mod.load()
    tr = project_mod.find(state, track_id)
    if not tr:
        raise ValueError("轨道不存在")
    path = os.path.join(project_mod.tracks_dir(), tr["file"])
    x, sr = audio_io.read_wav_file(path)
    minutes = audio_io.duration_of(x, sr) / 60.0
    result, used, warn = None, "dsp", None
    if engine == "demucs":
        _upd(jid, 0.1, "加载 Demucs 模型（首次较慢）")
        with _gpu_lock:
            _upd(jid, 0.25, "GPU 分离中")
            out_dir = os.path.join(project_mod.data_dir(), "demucs_tmp")
            result = dsp.separate_demucs(path, out_dir, sr)
            if result:
                used = "demucs"
                shutil.rmtree(out_dir, ignore_errors=True)
            else:
                warn = "Demucs 失败（显存/模型），已改用 DSP"
        _upd(jid, 0.8, "写回音轨")
    if result is None:
        _upd(jid, 0.4, "DSP 快速分离")
        result = dsp.separate(x, sr)
    labels = {"vocals": "人声", "drums": "鼓组", "bass": "贝斯", "other": "其他"}
    colors = {"vocals": "#7C5CFF", "drums": "#F472B6", "bass": "#22D3EE", "other": "#34D399"}
    created = []
    for key in ("vocals", "drums", "bass", "other"):
        if key not in want or key not in result:
            continue
        y = result[key]
        fname = "%s_%s.wav" % (project_mod.new_id("sp"), key)
        audio_io.write_wav(os.path.join(project_mod.tracks_dir(), fname), y, sr, 24)
        created.append(project_mod.add_track(
            state, name="%s · %s" % (tr["name"], labels[key]), file=fname,
            duration=audio_io.duration_of(y, sr), kind="stem:" + key,
            color=colors[key], start=tr.get("start", 0.0)))
    project_mod.update_track(state, tr["id"], {"mute": True})
    project_mod.save(state)
    _upd(jid, 0.95, "整理工程")
    return {"tracks": created, "engine": used, "warning": warn, "minutes": minutes}


def _task_arrange(jid: str, params: dict) -> dict:
    from . import arranger
    _upd(jid, 0.15, "生成编曲")
    bpm = float(params.get("bpm") or 96)
    key = str(params.get("key") or "C")
    scale = str(params.get("scale") or "major")
    genre = str(params.get("genre") or "pop")
    bars = int(params.get("bars") or 8)
    prog = str(params.get("progression") or "I-V-vi-IV")
    parts = params.get("parts") or {"drums": True, "bass": True, "chords": True, "arp": True}
    res = arranger.arrange(bpm, key, scale, genre, bars, prog, parts,
                           use_samples=True, humanize=float(params.get("humanize") or 0.35),
                           use_instruments=bool(params.get("useInstruments", True)),
                           chords_inst=str(params.get("chordsInst") or "auto"),
                           lead_inst=str(params.get("leadInst") or "auto"),
                           pad_inst=str(params.get("padInst") or "auto"),
                           bass_inst=str(params.get("bassInst") or "auto"))
    state = project_mod.load()
    names = {"drums": "鼓组", "bass": "贝斯", "chords": "和弦铺底", "arp": "琶音",
             "pad": "弦乐铺底", "lead": "旋律线"}
    created = []
    for name, y in res["tracks"].items():
        fname = "%s_%s.wav" % (project_mod.new_id("ar"), name)
        audio_io.write_wav(os.path.join(project_mod.tracks_dir(), fname), y,
                           audio_io.PROJECT_SR, 24)
        created.append(project_mod.add_track(
            state, name="编曲 · " + names.get(name, name), file=fname,
            duration=audio_io.duration_of(y, audio_io.PROJECT_SR),
            kind="arrange:" + name, start=float(params.get("start") or 0)))
    project_mod.save(state)
    _upd(jid, 0.95, "整理工程")
    return {"tracks": created}


def get(job_id: str, user_id: str | None = None) -> dict | None:
    row = _row(job_id)
    if not row:
        return None
    if user_id and row["user_id"] != user_id:
        return None
    row["params"] = db.jload(row.get("params"), {})
    row["result"] = db.jload(row.get("result"), {})
    return row


def list_jobs(user_id: str, limit: int = 30, all_users: bool = False) -> list[dict]:
    if all_users:
        rows = db.q("SELECT * FROM jobs ORDER BY queued_at DESC LIMIT ?", (limit,))
    else:
        rows = db.q("SELECT * FROM jobs WHERE user_id=? ORDER BY queued_at DESC LIMIT ?",
                    (user_id, limit))
    for r in rows:
        r["params"] = db.jload(r.get("params"), {})
    return rows


def cancel(job_id: str, user_id: str | None = None) -> bool:
    row = _row(job_id)
    if not row or (user_id and row["user_id"] != user_id):
        return False
    if row["status"] in ("done", "failed", "canceled"):
        return False
    _cancel.add(job_id)
    _set(job_id, stage="取消中")
    return True


def reap() -> int:
    """把进程重启后残留的 running/queued 任务标为失败，避免永远转圈。"""
    n = db.x("UPDATE jobs SET status='failed', stage='中断', error='服务重启' "
             "WHERE status IN ('running','queued')", ())
    return n
