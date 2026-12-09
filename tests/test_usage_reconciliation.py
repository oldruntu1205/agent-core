"""成本账本对账（P2 补充要求）：python tests/test_usage_reconciliation.py

要求："所有成本报表应与 Usage Ledger 对账"。这里验证：
  1. 报表汇总 == 逐行重放账本（按天/按月、按执行器、按用途）
  2. 控制台 usage 接口的数字与账本一致
  3. 账本被手工改坏 / 内存被改坏时 reconcile() 能发现，而不是"报表仍然好看"
  4. 预占（在途）不进入报表，也不进入账本
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.console import ConsoleAPI                      # noqa: E402
from core.models import Result, Task                     # noqa: E402
from core.usage import UsageTracker                      # noqa: E402

CFG_HARNESSES = {
    "a": {"type": "http_openai", "pricing": {"model": "a", "input": 1.0, "output": 2.0}},
    "b": {"type": "http_openai", "pricing": {"model": "b", "input": 0.5, "output": 0.5}},
}


def make(tmp):
    return UsageTracker({"ledger": os.path.join(tmp, "usage.jsonl"),
                         "budget": {"daily": 100, "monthly": 1000}},
                        CFG_HARNESSES)


async def record_some(tracker):
    for i in range(3):
        await tracker.record(task=Task(prompt="p", purpose="team_work"),
                             result=Result(f"t{i}", "a", True, "ok", 0.0,
                                           usage={"input": 1000, "cached": 0, "output": 500}),
                             started=tracker.now(), prompt_text="p")
    for i in range(2):
        await tracker.record(task=Task(prompt="p", purpose="plan"),
                             result=Result(f"u{i}", "b", False, "err", 0.0,
                                           usage={"input": 2000, "cached": 0, "output": 100}),
                             started=tracker.now(), prompt_text="p")


def ledger_rows(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


async def case_reconcile():
    tmp = tempfile.mkdtemp(prefix="usage_rec_")
    try:
        t = make(tmp)
        await record_some(t)
        rows = ledger_rows(t.ledger)
        assert len(rows) == 5, rows
        day = rows[0]["day"]
        month = rows[0]["month"]
        # 汇总 == 账本逐行相加
        assert abs(sum(r["cost"] for r in rows)
                   - t.totals[("*", day)]["cost"]) < 1e-9
        assert abs(sum(r["cost"] for r in rows if r["month"] == month)
                   - t.totals[("*", month)]["cost"]) < 1e-9
        assert t.totals[("*", day)]["calls"] == 5
        by_h = {h: round(sum(r["cost"] for r in rows if r["harness"] == h), 4)
                for h in ("a", "b")}
        for h, cost in by_h.items():
            assert abs(t.totals[(h, day)]["cost"] - cost) < 1e-9, (h, cost,
                                                                  t.totals[(h, day)]["cost"])
        # 按用途
        by_p = t.by_purpose(month)
        assert by_p["team_work"]["calls"] == 3 and by_p["plan"]["calls"] == 2, by_p
        rec = t.reconcile()
        assert rec["ok"], rec
        print(f"✅ 账本对账：{len(rows)} 行 / 合计 {t.totals[('*', day)]['cost']:.6f}，"
              f"汇总与按执行器/按用途一致")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_console_usage_matches():
    tmp = tempfile.mkdtemp(prefix="usage_console_")
    try:
        t = make(tmp)

        class O:
            adapters = {}
            queue = None

            def __init__(self):
                self.usage = t
                self.router = type("R", (), {"cfg": {"default": "a"}})()
                self.jobs = {}

        await record_some(t)
        api = ConsoleAPI(O(), cfg={"console": {}})
        rows = ledger_rows(t.ledger)
        day = rows[0]["day"]
        view = api.usage()
        assert abs(view["today"]["*"]["cost"] - sum(r["cost"] for r in rows)) < 1e-4, view
        assert view["today"]["*"]["calls"] == 5
        print("✅ 控制台 usage 接口与账本一致（today 费用/调用数）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_detects_tamper():
    tmp = tempfile.mkdtemp(prefix="usage_tamper_")
    try:
        t = make(tmp)
        await record_some(t)
        # 1) 内存被改坏
        day = t.now().strftime("%Y-%m-%d")
        t.totals[("*", day)]["cost"] += 1.0
        rec = t.reconcile()
        assert not rec["ok"] and rec["diffs"], rec
        assert any(d["metric"] == "cost" for d in rec["diffs"]), rec
        # 2) 账本被写坏一行
        t2 = make(tmp)
        with open(t2.ledger, "a", encoding="utf-8") as f:
            f.write("{not json}\n")
        rec2 = t2.reconcile()
        assert not rec2["ok"] and rec2["bad_lines"] == 1, rec2
        print("✅ 对账能发现内存误差与坏账本行（不是「报表仍然好看」）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_reservation_not_in_reports():
    tmp = tempfile.mkdtemp(prefix="usage_reserve_")
    try:
        t = make(tmp)
        await record_some(t)
        day = t.now().strftime("%Y-%m-%d")
        before = t.totals[("*", day)]["cost"]
        token = await t.reserve("a", est_cost=0.5)
        assert t.pending()["count"] == 1
        assert t.totals[("*", day)]["cost"] == before, "预占不得进入报表"
        assert len(ledger_rows(t.ledger)) == 5, "预占不得写账本"
        await t.release(token)
        assert t.pending()["count"] == 0
        assert t.reconcile()["ok"]
        print("✅ 在途预占不进报表/账本，释放后对账仍一致")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    await case_reconcile()
    await case_console_usage_matches()
    await case_detects_tamper()
    await case_reservation_not_in_reports()
    print("\n✅ 成本对账用例全部通过")


asyncio.run(main())
