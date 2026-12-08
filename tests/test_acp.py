"""python tests/test_acp.py —— 用模拟 agent 验证 ACP 适配器"""
import asyncio, logging, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.adapters.acp import ACPAdapter
from core.models import Task

logging.basicConfig(level=logging.INFO, format="%(message)s")
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)

async def main():
    a = ACPAdapter("fake", {"cmd": [sys.executable, os.path.join(HERE, "fake_acp_agent.py")],
                            "workdir": ROOT, "timeout": 20,
                            "permission": {"allow_kinds": ["read"], "allow_roots": [ROOT]}})
    r = await a.run(Task(prompt=os.path.join(ROOT, "README.md")))
    await a.close()
    print("\nRESULT:", r.ok, r.output, r.error or "")
    assert r.ok and "读权限=y" in r.output and "执行权限=n" in r.output and "被拒" in r.output
    print("✅ ACP adapter OK")

asyncio.run(main())
