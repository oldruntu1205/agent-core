"""用量与成本
  python usagectl.py                 今日汇总
  python usagectl.py month           本月汇总
  python usagectl.py 2026-11-20      指定某天 / 某月（2026-11）
  python usagectl.py report          生成 Vault 报表 _system/usage.md
"""
import asyncio, sys
from core.orchestrator import load_config
from core.usage import UsageTracker
from core.vault import Vault

def show(t: UsageTracker, period: str):
    rows = t.summary(period)
    if not rows:
        print(f"{period} 没有记录"); return
    print(f"{period}  （{t.currency}）")
    print(f"{'执行器':12}{'调用':>6}{'输入':>12}{'缓存':>10}{'输出':>10}{'费用':>10}  估算")
    for h, r in sorted(rows.items(), key=lambda x: (x[0] != "*", -x[1].get("cost", 0))):
        print(f"{'合计' if h == '*' else h:12}{r.get('calls',0):>6}{r.get('input',0):>12,}{r.get('cached',0):>10,}"
              f"{r.get('output',0):>10,}{r.get('cost',0):>10.4f}  {r.get('estimated_calls',0) or ''}")
    print("\n按用途:", t.by_purpose(period))

async def main(argv):
    cfg = load_config()
    t = UsageTracker(cfg.get("usage", {}), cfg["harnesses"])
    arg = argv[0] if argv else "today"
    if arg == "report":
        await Vault(cfg["vault"]).write("_system/usage.md", t.to_markdown())
        print("已写入 _system/usage.md")
    elif arg == "month":
        show(t, t.now().strftime("%Y-%m"))
    elif arg == "today":
        show(t, t.now().strftime("%Y-%m-%d"))
    else:
        show(t, arg)

asyncio.run(main(sys.argv[1:]))
