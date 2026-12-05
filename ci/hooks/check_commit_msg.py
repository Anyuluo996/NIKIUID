#!/usr/bin/env python
"""commit-msg 钩子:强制 `<类型>: <描述>` 格式。

类型清单改这里即可,不用改 .pre-commit-config.yaml。
"""

from __future__ import annotations

import re
import sys

ALLOWED_TYPES = (
    "feat",
    "fix",
    "refactor",
    "docs",
    "test",
    "chore",
    "perf",
    "style",
    "build",
    "ci",
    "revert",
)

# 允许 revert 复用 merge 提交的默认格式,以及 fixup!/squash! 中间提交
PASSTHROUGH_PREFIXES = ("fixup!", "squash!", "Merge ")

PATTERN = re.compile(
    rf"^({ '|'.join(ALLOWED_TYPES) })(\([^)]+\))?: .+",
)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: check_commit_msg.py <commit-msg-file>", file=sys.stderr)
        return 2

    message = ""
    with open(argv[1], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("#"):  # git 注释脚注
                continue
            message += line

    first_line = message.lstrip().splitlines()[0] if message.strip() else ""
    if first_line.startswith(PASSTHROUGH_PREFIXES):
        return 0

    if not PATTERN.match(first_line):
        print(
            "commit 消息不符合 `<类型>: <描述>` 格式(第一行): "
            f"{first_line!r}\n允许的类型: {', '.join(ALLOWED_TYPES)}\n"
            "示例: `fix: 修复抽卡页头抽数重复累计`",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
