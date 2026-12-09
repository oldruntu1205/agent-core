"""跨平台 UTF-8 输出（工具/CLI 入口用）。

Windows 上 Python 的 stdout 编码默认跟随控制台代码页（GBK / cp1252），打印中文或 ✅/⛔ 会
`UnicodeEncodeError` —— 在 CI 的 Windows runner 上实测把 `archivectl --verify` 打成 exit=1
（门禁"红"却不是用例失败）。所有命令行入口在打印前调用一次 `utf8_stdio()`。
"""
from __future__ import annotations

import sys


def utf8_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8，替换不了的字符不抛异常。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
