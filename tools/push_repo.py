"""用 GitHub REST API 推文件（本机 git push 到 github.com:443 被拦，只能走 api）。

用法：
  python tools/push_repo.py --repo hole5/StemLab --base main --message "..." --include-all
  python tools/push_repo.py --repo hole5/StemLab-Cloud --create-private --message "..."
参数：
  --repo           owner/name
  --base           远端已有分支（增量推送，继承它当前的树）
  --no-base        不继承（新建仓库全量推）
  --message        提交信息
  --root           本地目录，默认仓库根
  --exclude        额外排除的前缀（逗号分隔，相对路径）
  --dry            只统计不推
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import time

GH = r"C:\Program Files\GitHub CLI\gh.exe"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_EXCLUDE = [
    "data/", "venv-demucs/", "bin/", "samples/", "models/", "runtime/",
    ".git/", "node_modules/", "_tmp_saas/", "__pycache__/", ".venv/",
    "docs/_diag-", "docs/_tmp-",
]


TOKEN = ""


def token() -> str:
    global TOKEN
    if TOKEN:
        return TOKEN
    p = subprocess.run([GH, "auth", "token"], capture_output=True, text=True)
    TOKEN = (p.stdout or "").strip()
    if not TOKEN:
        raise RuntimeError("拿不到 GitHub token，先 gh auth login")
    return TOKEN


def api(path: str, method: str = "GET", payload: dict | None = None) -> dict:
    url = "https://api.github.com/" + path
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(4):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", "token " + token())
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "StemLab-push")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:500]
            if e.code in (502, 503, 504, 429) and attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            raise RuntimeError("%s %s -> %s\n%s" % (method, path, e.code, msg))
        except urllib.error.URLError as e:
            if attempt < 3:
                time.sleep(3)
                continue
            raise RuntimeError("网络失败 %s: %s" % (url, e))
    return {}


def list_files(root: str, excludes: list[str]) -> list[str]:
    out = []
    for base, dirs, names in os.walk(root):
        rel_base = os.path.relpath(base, root).replace("\\", "/")
        keep = []
        for d in dirs:
            rp = (rel_base + "/" + d).lstrip("./") if rel_base != "." else d
            if any((rp + "/").startswith(e) or (rp == e.rstrip("/")) for e in excludes):
                continue
            keep.append(d)
        dirs[:] = keep
        for n in names:
            rp = (rel_base + "/" + n).lstrip("./") if rel_base != "." else n
            if any(rp.startswith(e) for e in excludes):
                continue
            if rp.endswith(".pyc") or "/__pycache__/" in rp:
                continue
            out.append(rp)
    return sorted(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--base", default="")
    ap.add_argument("--no-base", action="store_true")
    ap.add_argument("--message", default="chore: sync")
    ap.add_argument("--root", default=HERE)
    ap.add_argument("--exclude", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--token", default="")
    ap.add_argument("--include-models", action="store_true")
    ap.add_argument("--max-mb", type=float, default=6.0)
    a = ap.parse_args()
    if a.token:
        globals()["TOKEN"] = a.token.strip()

    excludes = list(DEFAULT_EXCLUDE)
    if a.include_models:
        excludes = [x for x in excludes if x != "models/"]
    if a.exclude:
        excludes += [x.strip() for x in a.exclude.split(",") if x.strip()]
    files = list_files(a.root, excludes)
    big = [f for f in files if os.path.getsize(os.path.join(a.root, f.replace("/", os.sep))) > a.max_mb * 1048576]
    if big:
        print("跳过 %d 个超过 %.0f MB 的文件：%s" % (len(big), a.max_mb, ", ".join(big[:5])))
        files = [f for f in files if f not in big]
    total = sum(os.path.getsize(os.path.join(a.root, f)) for f in files)
    print("待推 %d 个文件，%.1f MB" % (len(files), total / 1048576))
    if a.dry:
        for f in files[:40]:
            print("  " + f)
        return 0

    base_tree = None
    parent = None
    if a.base and not a.no_base:
        ref = api("repos/%s/git/ref/heads/%s" % (a.repo, a.base))
        parent = ref["object"]["sha"]
        commit = api("repos/%s/git/commits/%s" % (a.repo, parent))
        base_tree = commit["tree"]["sha"]
        print("基线 %s (%s)" % (a.base, parent[:10]))

    entries = []
    for i, f in enumerate(files, 1):
        p = os.path.join(a.root, f.replace("/", os.sep))
        with open(p, "rb") as fh:
            raw = fh.read()
        try:
            blob = api("repos/%s/git/blobs" % a.repo, "POST",
                       {"content": base64.b64encode(raw).decode(), "encoding": "base64"})
        except RuntimeError as e:
            print("失败文件：%s（%d bytes），token 长度 %d，前缀 %s" % (
                f, len(raw), len(token()), token()[:8]))
            raise
        entries.append({"path": f, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        if i % 20 == 0 or i == len(files):
            print("  blob %d/%d" % (i, len(files)))
        time.sleep(0.05)

    tree_payload: dict = {"tree": entries}
    if base_tree:
        tree_payload["base_tree"] = base_tree
    tree = api("repos/%s/git/trees" % a.repo, "POST", tree_payload)
    print("tree " + tree["sha"][:10])

    commit_payload = {"message": a.message, "tree": tree["sha"]}
    if parent:
        commit_payload["parents"] = [parent]
    newc = api("repos/%s/git/commits" % a.repo, "POST", commit_payload)
    print("commit " + newc["sha"][:10])

    if parent:
        api("repos/%s/git/refs/heads/%s" % (a.repo, a.base), "PATCH",
            {"sha": newc["sha"], "force": False})
    else:
        api("repos/%s/git/refs" % a.repo, "POST",
            {"ref": "refs/heads/main", "sha": newc["sha"]})
    print("推送完成：https://github.com/%s/tree/main" % a.repo)

    # 回读几个关键文件大小，确认真的上去了
    for f in ("server.py", "README.md", "engine/saas.py"):
        if f in files:
            meta = api("repos/%s/contents/%s?ref=main" % (a.repo, f))
            local = os.path.getsize(os.path.join(a.root, f.replace("/", os.sep)))
            print("  校验 %s：远端 %d / 本地 %d %s" % (f, meta["size"], local,
                                                "OK" if meta["size"] == local else "不一致!"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
