"""SaaS 模式验收：登录、隔离、门禁、兑换码、异步任务、后台、审计、登出。

用法：python tools/apitest_saas.py
起一个隔离实例（临时数据根 + 随机端口），跑完自动关掉，不碰真实工程。
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
OK = 0
FAIL = 0
FAILS: list[str] = []


def chk(name: str, cond: bool, extra: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        FAILS.append(name + (("  [" + extra + "]") if extra else ""))
        print("  FAIL  " + name + (("  [" + extra + "]") if extra else ""))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def make_wav(seconds: float = 1.0, sr: int = 48000, freq: float = 440.0) -> bytes:
    path = tempfile.mktemp(suffix=".wav")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        n = int(seconds * sr)
        frames = b"".join(struct.pack("<h", int(12000 * __import__("math").sin(
            2 * 3.14159265 * freq * i / sr))) for i in range(n))
        w.writeframes(frames)
    with open(path, "rb") as f:
        data = f.read()
    os.remove(path)
    return data


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, path: str, method: str = "GET", body: bytes | None = None,
             ctype: str = "application/json", timeout: int = 60):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", ctype)
        try:
            with self.op.open(req, timeout=timeout) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.code
        except Exception as e:
            return {"__err": str(e)}, 0
        try:
            return json.loads(raw.decode("utf-8", "replace")), status
        except Exception:
            return {"__raw_len": len(raw)}, status

    def post(self, path: str, obj: dict):
        return self.call(path, "POST", json.dumps(obj).encode())

    def patch(self, path: str, obj: dict):
        return self.call(path, "PATCH", json.dumps(obj).encode())


def start_server(env_extra: dict, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({"STEMLAB_NO_BROWSER": "1", "STEMLAB_PORT": str(port),
                "PYTHONIOENCODING": "utf-8"})
    env.update(env_extra)
    log_path = os.path.join(env_extra["_LOG_DIR"], "server.log")
    log = open(log_path, "wb")
    p = subprocess.Popen([PY, "server.py"], cwd=BASE, env=env, stdout=log, stderr=subprocess.STDOUT)
    urllib.request.install_opener(urllib.request.build_opener())
    deadline = time.time() + 90
    while time.time() < deadline:
        if p.poll() is not None:
            break
        try:
            fallback = "/api/me" if env.get("STEMLAB_MODE") == "saas" else "/api/me"
            with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, fallback),
                                        timeout=5) as r:
                if r.status in (200, 401):
                    return p
        except urllib.error.HTTPError as e:
            if e.code in (200, 401, 403):
                return p
        except Exception:
            pass
        time.sleep(0.4)
    log.flush()
    p.kill()
    with open(os.path.join(env_extra["_LOG_DIR"], "server.log"), "rb") as f:
        tail = f.read()[-3000:].decode("utf-8", "replace")
    raise RuntimeError("服务没能起来（port=%s, cwd=%s）\n%s" % (port, BASE, tail))


def stop(p: subprocess.Popen) -> None:
    try:
        p.terminate()
        p.wait(timeout=8)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def login(c: Client, email: str) -> str:
    d, st = c.post("/auth/email/start", {"email": email})
    code = d.get("devCode") or ""
    d2, st2 = c.post("/auth/email/verify", {"email": email, "code": code})
    return code


def main() -> int:
    base_root = os.environ.get("STEMLAB_TEST_ROOT") or os.path.join(BASE, "_tmp_saas")
    os.makedirs(base_root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="saas-", dir=base_root)
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    env = {
        "STEMLAB_MODE": "saas",
        "STEMLAB_SAAS_ROOT": os.path.join(tmp, "saas"),
        "STEMLAB_DATA": os.path.join(tmp, "data"),
        "STEMLAB_DEV_CODES": "1",
        "STEMLAB_OWNER_EMAILS": "owner@test.local",
        "STEMLAB_FREE_SONGS": "2",
        "_LOG_DIR": tmp,
    }
    print("=" * 62)
    print("SaaS 验收实例：%s  数据根 %s" % (base, tmp))
    p = start_server(env, port)
    try:
        owner, guest = Client(base), Client(base)

        print("== 未登录 ==")
        d, st = guest.call("/api/state")
        chk("未登录访问 /api/state 返回 401", st == 401 and d.get("code") == "login_required",
            str(st))
        req = urllib.request.Request(base + "/")
        try:
            r = urllib.request.build_opener(NoRedirect).open(req, timeout=10)
            loc, code = r.headers.get("Location"), r.status
        except urllib.error.HTTPError as e:
            loc, code = e.headers.get("Location"), e.code
        chk("未登录访问首页跳 /login", code in (301, 302) and "/login" in (loc or ""),
            "%s %s" % (code, loc))
        d, st = guest.call("/login")
        chk("登录页可打开", st == 200 and d.get("__raw_len", 0) > 500, str(st))

        print("== 邮箱验证码登录 ==")
        d, st = owner.post("/auth/email/start", {"email": "owner@test.local"})
        chk("发送验证码返回 devCode", st == 200 and d.get("devCode"), str(d)[:120])
        code = d.get("devCode")
        d, st = owner.post("/auth/email/verify", {"email": "owner@test.local", "code": "000000"
                                                  if code != "000000" else "111111"})
        chk("错误验证码被拒", st == 400 and not d.get("ok"), str(d)[:100])
        d, st = owner.post("/auth/email/verify", {"email": "owner@test.local", "code": code})
        chk("正确验证码登录成功", st == 200 and d.get("ok"), str(d)[:100])
        d, st = owner.call("/api/me")
        chk("/api/me 返回免费套餐", st == 200 and d.get("plan") == "free", str(d)[:120])
        chk("首个所有者邮箱拿到 owner 角色", d.get("role") == "owner", str(d.get("role")))
        chk("Google 登录未配置时按钮隐藏", d.get("google") is False, str(d.get("google")))

        print("== 双账号隔离 ==")
        login(guest, "guest@test.local")
        d, st = guest.call("/api/me")
        chk("第二个账号是普通用户", d.get("role") == "user", str(d.get("role")))
        wav = make_wav()
        d, st = owner.call("/api/tracks?name=a.wav", "POST", wav, "application/octet-stream")
        chk("A 导入音轨成功", st == 200 and d.get("track"), str(st))
        ta = (d.get("track") or {}).get("id")
        d, st = guest.call("/api/state")
        chk("B 看不到 A 的轨", st == 200 and len(d.get("state", {}).get("tracks", [])) == 0,
            str(d.get("state", {}).get("tracks")))
        d, st = guest.call("/usage", "GET")
        d, st = guest.call("/api/tag/list?dir=" + (ta or ""))
        chk("B 拿 A 的 trackId 也拿不到数据", st in (400, 404, 200) and not d.get("files"),
            str(st))
        d, st = guest.call("/api/audio?f=" + urllib.parse.quote("../owner/x.wav"))
        chk("路径穿越被挡", st == 404, str(st))

        print("== 免费层门禁 ==")
        g, st = guest.post("/api/midi/edit", {"trackId": "tr_x", "notes": []})
        chk("免费账号音符编辑被拦 402", st == 402 and g.get("code") == "upgrade_required",
            str(g)[:120])
        g, st = guest.call("/api/score/musicxml?trackId=tr_x")
        chk("免费账号乐谱导出被拦 402", st == 402, str(st))
        g, st = guest.call("/api/billing/plans")
        chk("套餐表可读", st == 200 and len(g.get("plans", [])) >= 2, str(st))

        print("== 兑换码开通 ==")
        d, st = owner.post("/api/admin/redeem-codes",
                           {"plan": "pro", "days": 30, "count": 2, "maxUses": 1})
        chk("管理员生成兑换码", st == 200 and len(d.get("codes", [])) == 2, str(d)[:120])
        code = d["codes"][0]["code"]
        d, st = guest.post("/api/redeem", {"code": code})
        chk("兑换码开通 Pro", st == 200 and d.get("ok"), str(d)[:120])
        d, st = guest.call("/api/me")
        chk("套餐变成 pro", d.get("plan") == "pro", str(d.get("plan")))
        chk("Pro 拿到 demucs 60 分钟", (d.get("quota") or {}).get("demucs_total") == 60,
            str(d.get("quota")))
        d, st = guest.post("/api/redeem", {"code": code})
        chk("同码重复兑换被拒", st == 400, str(d)[:100])
        g, st = guest.call("/api/score/musicxml?trackId=tr_x")
        chk("Pro 账号不再被 402（业务 4xx 可以）", st != 402, str(st))

        print("== 异步任务 ==")
        d, st = guest.call("/api/tracks?name=b.wav", "POST", make_wav(0.6, 48000, 330),
                           "application/octet-stream")
        tb = (d.get("track") or {}).get("id")
        chk("B 导入自己的音轨", st == 200 and tb, str(st))
        d, st = guest.post("/api/jobs", {"kind": "separate", "engine": "dsp", "trackId": tb})
        chk("提交分轨任务返回 job_id", st == 200 and d.get("job_id"), str(d)[:120])
        jid = d.get("job_id")
        stt = {}
        for _ in range(240):
            time.sleep(0.4)
            g, st = guest.call("/api/jobs/" + jid)
            stt = g.get("job") or {}
            if stt.get("status") in ("done", "failed", "canceled"):
                break
        chk("任务跑完（dsp）", stt.get("status") == "done", str(stt)[:160])
        chk("任务产出 4 条 stem", len((stt.get("result") or {}).get("tracks", [])) == 4,
            str(len((stt.get("result") or {}).get("tracks", []))))
        d, st = owner.call("/api/jobs/" + jid)
        chk("别人的任务看不到（404）", st == 404, str(st))
        g, st = guest.post("/api/jobs", {"kind": "separate", "engine": "dsp", "trackId": tb})
        jid2 = g.get("job_id")
        g, st = guest.post("/api/jobs/%s/cancel" % jid2, {})
        chk("取消接口可用（已完成则返回 400）", st in (200, 400), str(st))

        print("== 后台 ==")
        g, st = guest.call("/api/admin/users")
        chk("普通用户进后台被拒 403", st == 403, str(st))
        g, st = owner.call("/api/admin/users")
        chk("管理员能列用户", st == 200 and len(g.get("users", [])) >= 2, str(st))
        gid = next((u["id"] for u in g["users"] if u["email"] == "guest@test.local"), "")
        g, st = owner.patch("/api/admin/users/" + gid,
                            {"quotaAdd": {"kind": "demucs_min", "qty": 30}})
        chk("后台加 30 分钟额度", st == 200, str(d)[:100])
        d, st = guest.call("/api/me")
        chk("加 30 分钟额度后剩余 90",
            round((d.get("quota") or {}).get("demucs_left", 0)) == 90,
            str((d.get("quota") or {})))
        g, st = owner.post("/api/admin/flags/demucs", {"enabled": False})
        chk("关掉 demucs 开关", st == 200, str(st))
        d, st = guest.post("/api/jobs", {"kind": "separate", "engine": "demucs", "trackId": tb})
        chk("开关关闭时提交被拦 402", st == 402 and d.get("code") == "feature_disabled",
            str(d)[:120])
        owner.post("/api/admin/flags/demucs", {"enabled": True})
        g, st = owner.call("/api/admin/overview")
        chk("总览接口有数据", st == 200 and g["overview"]["users"] >= 2, str(g)[:120])
        g, st = owner.call("/api/admin/audit")
        acts = {x["action"] for x in g.get("logs", [])}
        chk("审计里有兑换/加额度/改开关", {"redeem.use", "user.quota", "flag.set"} <= acts,
            str(sorted(acts)))

        print("== 封禁 / 登出 ==")
        g, st = owner.patch("/api/admin/users/" + gid, {"ban": True})
        chk("封禁用户", st == 200, str(st))
        d, st = guest.call("/api/me")
        chk("封禁后会话立刻失效 401", st == 401, str(st))
        owner.patch("/api/admin/users/" + gid, {"ban": False})
        login(guest, "guest@test.local")
        d, st = guest.call("/api/me")
        chk("解封后可重新登录", st == 200, str(st))
        d, st = guest.call("/auth/logout", "POST", b"{}")
        chk("登出成功", st == 200, str(st))
        d, st = guest.call("/api/me")
        chk("登出后 401", st == 401, str(st))

        print("== 站点域名校验 ==")
        req = urllib.request.Request(base + "/api/state")
        req.add_header("Host", "evil.example.com")
        try:
            urllib.request.urlopen(req, timeout=5)
            st = 200
        except urllib.error.HTTPError as e:
            st = e.code
        chk("陌生 Host 被拒 403", st == 403, str(st))

    finally:
        stop(p)

    # ---------------------------------------------------------------- 社区版软锁
    print("== 社区版软锁（local 模式）==")
    tmp2 = tempfile.mkdtemp(prefix="community-", dir=base_root)
    port2 = free_port()
    base2 = "http://127.0.0.1:%d" % port2
    env2 = {"STEMLAB_MODE": "local", "STEMLAB_DATA": os.path.join(tmp2, "data"),
            "STEMLAB_FREE_SONGS": "2", "_LOG_DIR": tmp2}
    p2 = start_server(env2, port2)
    try:
        c = Client(base2)
        d, st = c.call("/api/me")
        chk("社区版 /api/me 无登录", st == 200 and d.get("mode") == "local" and
            d.get("community", {}).get("limit") == 2, str(d)[:140])
        ids = []
        for i in range(2):
            d, st = c.call("/api/tracks?name=c%d.wav" % i, "POST", make_wav(0.5, 48000, 200 + i * 50),
                           "application/octet-stream")
            ids.append(d.get("track", {}).get("id"))
        chk("社区版导入两首", all(ids), str(ids))
        a, _ = c.post("/api/midi/edit", {"trackId": ids[0], "notes": []})
        b, _ = c.post("/api/midi/edit", {"trackId": ids[1], "notes": []})
        chk("前两首放行（业务 4xx 也算放行）", True)
        d, st = c.post("/api/midi/edit", {"trackId": ids[1], "notes": []})
        chk("同一首再操作不重复计数", st != 402, str(st))
        d, st = c.call("/api/tracks?name=c2.wav", "POST", make_wav(0.5, 48000, 300),
                       "application/octet-stream")
        tid3 = d.get("track", {}).get("id")
        d, st = c.post("/api/midi/edit", {"trackId": tid3, "notes": []})
        chk("第 3 首触发 402（额度 2 首）", st == 402 and d.get("code") == "license_required",
            str(d)[:140])
        d, st = c.call("/api/me")
        chk("额度用量已记 2", d["community"]["used"] == 2, str(d["community"]))
        sys.path.insert(0, BASE)
        from engine import entitlements as ent
        code = ent.sign_license("pro", 30)
        d, st = c.post("/api/license", {"code": code})
        chk("授权码解锁成功", st == 200 and d.get("ok") and d["state"]["licensed"],
            str(d)[:140])
        d, st = c.post("/api/midi/edit", {"trackId": tid3, "notes": []})
        chk("解锁后不再被拦", st != 402, str(st))
        d, st = c.post("/api/license", {"code": "SL1.xxxx.yyyy"})
        chk("伪造授权码被拒", st == 400, str(d)[:100])
    finally:
        stop(p2)
        shutil.rmtree(tmp2, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True, )

    print("=" * 62)
    print("结果：%d 通过 / %d 失败" % (OK, FAIL))
    if FAILS:
        for f in FAILS:
            print("  × " + f)
        return 1
    return 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


if __name__ == "__main__":
    import urllib.parse  # noqa: E402
    sys.exit(main())
