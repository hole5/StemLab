"""来源校验回归：本机页面 / 脚本放行，异站来源与伪造 Host 一律 403。"""
import json
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8770"


def raw(method, path, headers=None, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "ignore")[:90]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")[:90]


CASES = [
    ("本机脚本 PATCH（无 Origin）", "PATCH", "/api/project", {}, {"name": "未命名工程"}, 200),
    ("本机页面 PATCH（Origin=127.0.0.1）", "PATCH", "/api/project",
     {"Origin": "http://127.0.0.1:8770"}, {"name": "未命名工程"}, 200),
    ("异站页面 PATCH（evil.com）", "PATCH", "/api/project",
     {"Origin": "https://evil.example"}, {"name": "HACKED"}, 403),
    ("异站页面 DELETE", "DELETE", "/api/tracks/nope",
     {"Origin": "https://evil.example"}, None, 403),
    ("异站页面 POST /api/open", "POST", "/api/open",
     {"Origin": "https://evil.example"}, {"dir": "C:\\Windows"}, 403),
    ("异站页面 POST /api/reset", "POST", "/api/reset",
     {"Origin": "https://evil.example"}, {}, 403),
    ("伪造 Host（DNS rebinding）", "GET", "/api/state",
     {"Host": "evil.example:8770"}, None, 403),
    ("正常 GET", "GET", "/api/state", {}, None, 200),
]

ok = 0
for label, m, p, h, body, want in CASES:
    st, txt = raw(m, p, h, body)
    passed = st == want
    ok += passed
    print(f"{'PASS' if passed else 'FAIL'}  {label:38} -> {st} (期望 {want})  {txt[:60]}")
print(f"\n{ok}/{len(CASES)} 通过")
