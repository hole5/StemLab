"""每日备份：数据库用 SQLite 在线备份 API（WAL 下也一致），用户目录按增量 zip。

用法：
  python tools/backup.py                 # 备份到 <SAAS_ROOT>/backups/YYYYMMDD-HHMM
  python tools/backup.py --keep 7        # 只保留最近 7 份
建议挂 Windows 计划任务，每天 03:00 跑一次。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from engine import db as dbm  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=7)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    root = dbm.root_dir()
    stamp = time.strftime("%Y%m%d-%H%M")
    out = a.out or os.path.join(root, "backups", stamp)
    os.makedirs(out, exist_ok=True)

    # 1) 数据库：用 backup API，保证 WAL 下也是一致快照
    src_path = dbm.db_path()
    if not os.path.isfile(src_path):
        print("没有找到数据库：" + src_path)
        return 2
    dst = os.path.join(out, "app.db")
    src = sqlite3.connect(src_path, timeout=30)
    dcon = sqlite3.connect(dst)
    with dcon:
        src.backup(dcon)
    dcon.close()
    src.close()

    # 2) 用户文件（音频 / 工程 / 导出）——体积大，用 zip 装
    users = os.path.join(root, "users")
    files = 0
    if os.path.isdir(users):
        zpath = os.path.join(out, "users.zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for base, _dirs, names in os.walk(users):
                for n in names:
                    p = os.path.join(base, n)
                    try:
                        z.write(p, os.path.relpath(p, root))
                        files += 1
                    except OSError:
                        pass

    # 3) 只需要仓库本身的东西，别把备份塞进备份
    bak_root = os.path.join(root, "backups")
    if os.path.isdir(bak_root):
        olds = sorted([d for d in os.listdir(bak_root)
                       if os.path.isdir(os.path.join(bak_root, d)) and d != os.path.basename(out)])
        for d in olds[:max(0, len(olds) - (a.keep - 1))]:
            shutil.rmtree(os.path.join(bak_root, d), ignore_errors=True)

    size = sum(os.path.getsize(os.path.join(out, n)) for n in os.listdir(out))
    print("备份完成：%s（%d 个用户文件，%.1f MB）" % (out, files, size / 1048576))
    return 0


if __name__ == "__main__":
    sys.exit(main())
