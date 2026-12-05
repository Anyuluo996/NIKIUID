#!/usr/bin/env python
"""pre-commit 钩子:扫描暂存文件里的疑似手机号 / 私钥 / API 密钥。

误报豁免:在该行加 `secret-scan:allow` 注释。
"""

from __future__ import annotations

import re
import sys

PATTERNS = {
    "疑似手机号": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "疑似私钥块": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "疑似API密钥": re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
}
ALLOW_MARKER = "secret-scan:allow"

# 纯测试占位数据(文档示例手机号等)放这里,不要散落豁免注释
ALLOWED_VALUES = {"13800138000"}


def main(argv: list[str]) -> int:
    findings: list[str] = []
    for path in argv[1:]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for no, line in enumerate(lines, 1):
            if ALLOW_MARKER in line:
                continue
            for label, pattern in PATTERNS.items():
                for match in pattern.finditer(line):
                    value = match.group(0)
                    if value in ALLOWED_VALUES:
                        continue
                    findings.append(f"{path}:{no}: {label} {value[:12]}...")

    if findings:
        print("检测到疑似敏感信息,禁止提交:\n" + "\n".join(findings), file=sys.stderr)
        print(f"确属误报请在行内加 `{ALLOW_MARKER}` 注释。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
