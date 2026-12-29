"""生成社区版授权码（解锁 50 首软锁）。作者本机用，别发给别人。

用法：
  python tools/make_license.py                  # 默认 pro / 365 天
  python tools/make_license.py --days 30
  python tools/make_license.py --plan studio --days 3650
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from engine import entitlements as ent  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default="pro", choices=["pro", "studio"])
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    code = ent.sign_license(a.plan, a.days)
    print(code)
    print("（%s / %d 天，到期日约 %s）" % (a.plan, a.days,
          __import__("time").strftime("%Y-%m-%d", __import__("time").localtime(
              __import__("time").time() + a.days * 86400))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
