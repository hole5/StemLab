"""一次性边界探测：只发不该产生副作用的请求，检查错误是否被优雅处理。"""
import json
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8770"


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", "ignore")
            return r.status, body[:200]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")[:200]
    except Exception as e:  # 连接层错误
        return -1, repr(e)


CASES = [
    ("GET", "/api/state", None),
    ("GET", "/api/caps", None),
    ("GET", "/api/ace", None),
    ("GET", "/api/samples", None),
    ("GET", "/api/fx/ir", None),
    ("GET", "/api/analyze?trackId=nope", None),
    ("GET", "/audio?f=..%2F..%2Fserver.py", None),
    ("GET", "/exports/..%2Fproject.json", None),
    ("POST", "/api/export", {"tracks": []}),
    ("POST", "/api/export", {"tracks": "nonsense"}),
    ("POST", "/api/export_stems", {"tracks": [{"id": "x"}, "junk", None]}),
    ("POST", "/api/separate", {"trackId": "nope"}),
    ("POST", "/api/tune", {"trackId": "nope"}),
    ("POST", "/api/harmony", {"trackId": "nope"}),
    ("POST", "/api/arrange", {"parts": "string", "bpm": None}),
    ("PATCH", "/api/tracks/nope", {"volume": 2}),
    ("DELETE", "/api/tracks/nope", None),
    ("POST", "/api/open", {"dir": "C:\\"}),
    ("POST", "/api/ace/test", {}),
    ("POST", "/api/ace/run", {"prompt": ""}),
    ("POST", "/api/nonexistent", {}),
    ("GET", "/api/nonexistent", None),
]

bad = 0
for m, p, body in CASES:
    st, txt = call(m, p, body)
    flag = ""
    if st == 500 or st == -1:
        flag = "  <== 500/连接错误"
        bad += 1
    print(f"{m:6} {p:42} -> {st}{flag}  {txt[:110]}")
print("\n500/连接错误条数:", bad)
