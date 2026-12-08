"""探测 WorkBuddy(codebuddy) 的 ACP 模式是否可用。
用法: python tools/probe_codebuddy_acp.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.adapters.acp import ACPConnection     # noqa: E402

MJS = os.path.expandvars(
    r"%LOCALAPPDATA%\Programs\WorkBuddy\versions\5.12.3\resources\app.asar.unpacked"
    r"\cli\dist\codebuddy-lite-wb.mjs")

CANDIDATES = [
    ["node", MJS, "--acp"],
    ["node", MJS, "acp"],
]


async def main():
    for args in CANDIDATES:
        label = " ".join(a if not a.endswith(".mjs") else "<mjs>" for a in args)
        conn = ACPConnection(args, os.path.expanduser("~/projects"), {},
                             lambda m, p: {"outcome": {"outcome": "cancelled"}},
                             lambda m, p: None)
        try:
            await conn.start()
            res = await conn.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True},
                                       "terminal": False}}, timeout=45)
            caps = list((res.get("agentCapabilities") or {}).keys())
            print(f"[OK]   {label} → caps={caps}")
        except Exception as e:
            print(f"[FAIL] {label} → {type(e).__name__}: {str(e)[:180]}")
        finally:
            try:
                await conn.close()
            except Exception:
                pass


asyncio.run(main())
