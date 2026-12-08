"""日志归一化：把本机绝对路径替换为中性标记，便于随仓库公开。

只做路径前缀替换，不改动命令输出中的其它内容。
替换规则由命令行参数给出，脚本自身不含任何本机路径。

    python scripts/sanitize_logs.py --out <目录> --replace "<绝对路径前缀>=<标记>" ...
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s`'\"<>|]+")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="证据目录")
    parser.add_argument(
        "--replace",
        action="append",
        default=[],
        metavar="前缀=标记",
        help="要被替换的绝对路径前缀及其替换标记，可重复",
    )
    args = parser.parse_args()

    out = Path(args.out)
    pairs = []
    for item in args.replace:
        if "=" not in item:
            print("bad --replace value: " + item)
            return 2
        prefix, marker = item.rsplit("=", 1)
        pairs.append((prefix, marker))

    changed = 0
    for path in sorted(out.glob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        original = text
        for prefix, marker in pairs:
            text = text.replace(prefix, marker)
        text = WIN_PATH_RE.sub("<local-path>", text)
        if text != original:
            path.write_text(text, encoding="utf-8")
            changed += 1
    print("sanitized files: " + str(changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
