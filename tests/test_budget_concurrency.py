"""并发预算预占（P1-02）：python tests/test_budget_concurrency.py

覆盖 RESERVE → EXECUTE → SETTLE → RELEASE：
  1. 10 / 50 / 100 并发下的准入不超支（旧实现 check→record 之间必然超支）
  2. 失败 / 取消时释放预占（不能占着额度）
  3. 重启恢复：重放账本得到同等汇总，在途预占清零，不重复扣费
  4. 硬预算 vs 软预算：无单次上界时不得宣称硬限额
  5. 账本对账 reconcile()
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.adapters.base import Adapter                       # noqa: E402
from core.adapters.metered import Metered                    # noqa: E402
from core.models import Result, Task                         # noqa: E402
from core.usage import BudgetExceeded, UsageTracker          # noqa: E402


def harness_cfg(price=1.0):
    return {"type": "http_openai", "pricing": {"model": "fake", "input": price, "output": price}}


def make_tracker(tmp, *, daily=None, per_call=None, calls=None):
    budget = {"on_exceed": "block", "warn_ratio": 0.99}
    if daily is not None:
        budget["daily"] = daily
    hb = {}
    if per_call is not None:
        hb["max_cost_per_call"] = per_call
    if calls is not None:
        hb["daily_calls"] = calls
    if hb:
        budget["per_harness"] = {"fake": hb}
    return UsageTracker({"ledger": os.path.join(tmp, "usage.jsonl"), "budget": budget},
                        {"fake": harness_cfg()})


class Inner(Adapter):
    """可控假执行器：每次调用固定产出 token（成本可算），可配置失败/阻塞。"""

    def __init__(self, name, cfg, *, fail=False, delay=0.0, sleep_forever=False):
        super().__init__(name, cfg)
        self.fail, self.delay, self.sleep_forever = fail, delay, sleep_forever
        self.started = 0
        self.finished = 0

    async def run(self, task, context=""):
        self.started += 1
        if self.sleep_forever:
            await asyncio.sleep(3600)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("inner failed")
        self.finished += 1
        usage = {"input": 1000, "cached": 0, "output": 1000, "estimated": False}
        return Result(task.id, self.name, True, "ok", 0.0, usage=usage)


async def stress(n, tmp_label):
    """n 个并发调用；预算恰好只够上界的一小部分。返回 (准入数, 实际花费, 违规数)。"""
    tmp = tempfile.mkdtemp(prefix=f"budget_{n}_")
    try:
        per_call = 0.002                      # 每次上界 = (1000+1000) token * 1e-6 = 0.002
        daily = 0.010                         # 只够 5 次
        tracker = make_tracker(tmp, daily=daily, per_call=per_call)
        inner = Inner("fake", harness_cfg(), delay=0.01)
        m = Metered(inner, tracker)
        results = await asyncio.gather(*[m.run(Task(prompt="hi")) for _ in range(n)])
        admitted = sum(1 for r in results if r.ok)
        rejected = [r for r in results if not r.ok]
        assert all((r.error or "").startswith("budget_exceeded") for r in rejected), \
            [r.error for r in rejected[:3]]
        used = tracker.totals[("*", tracker.now().strftime("%Y-%m-%d"))]["cost"]
        violations = max(0, round(used - daily, 9))
        assert used <= daily + 1e-9, f"并发突破预算：用掉 {used} > {daily}"
        assert tracker.pending()["count"] == 0, "结算后不该残留预占"
        rec = tracker.reconcile()
        assert rec["ok"], rec
        print(f"✅ {n:>3} 并发：准入 {admitted} 次 / 拒绝 {len(rejected)} 次，"
              f"实际花费 {used:.4f} ≤ 上限 {daily:.4f}（违规 {violations:.0e}）")
        return admitted, used, violations
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_concurrency():
    for n in (10, 50, 100):
        await stress(n, n)


async def case_failure_settlement_unknown():
    """R2-P1-02 C4：异常后不得宣称"没产生费用"——记 SETTLEMENT_UNKNOWN + 风险额度。"""
    tmp = tempfile.mkdtemp(prefix="budget_fail_")
    try:
        tracker = make_tracker(tmp, daily=1.0, per_call=0.01)
        m = Metered(Inner("fake", harness_cfg(), fail=True), tracker)
        for _ in range(3):
            try:
                await m.run(Task(prompt="x"))
            except RuntimeError:
                pass
        assert tracker.pending()["count"] == 0, tracker.pending()
        unknown = [r for r in tracker.records if r.get("status") == "SETTLEMENT_UNKNOWN"]
        assert len(unknown) == 3, tracker.records
        assert unknown[0]["cost"] == 0.0 and unknown[0]["risk_cost"] == 0.01, unknown[0]
        risk = tracker.pending_settlement()
        assert risk["count"] == 3 and abs(risk["risk_cost"] - 0.03) < 1e-9, risk
        # 风险额度计入准入：预算只够 100 次，再预留 3 次仍应通过；但风险会占额度
        assert tracker.totals[("*", tracker.now().strftime("%Y-%m-%d"))]["calls"] == 3
        print(f"✅ 异常结算：3 次 SETTLEMENT_UNKNOWN + 风险额度 {risk['risk_cost']:.2f}（不静默记 0）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_cancel_settlement_unknown():
    tmp = tempfile.mkdtemp(prefix="budget_cancel_")
    try:
        tracker = make_tracker(tmp, daily=1.0, per_call=0.01)
        m = Metered(Inner("fake", harness_cfg(), sleep_forever=True), tracker)
        task = asyncio.create_task(m.run(Task(prompt="x")))
        await asyncio.sleep(0.05)
        assert tracker.pending()["count"] == 1, tracker.pending()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert tracker.pending()["count"] == 0
        unknown = [r for r in tracker.records if r.get("status") == "SETTLEMENT_UNKNOWN"]
        assert len(unknown) == 1 and unknown[0]["risk_cost"] == 0.01, tracker.records
        print("✅ 取消结算：预占转为 SETTLEMENT_UNKNOWN + 风险额度（不假定费用为 0）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_budget_modes():
    tmp = tempfile.mkdtemp(prefix="budget_mode2_")
    try:
        caps = {"model": "fake", "input": 1.0, "output": 2.0,
                "max_input_tokens": 1000, "max_output_tokens": 500}
        hard = UsageTracker({"ledger": os.path.join(tmp, "a.jsonl")}, {"fake": {"pricing": caps}})
        assert hard.budget_mode("fake") == "hard", hard.budget_mode("fake")
        bound = hard._upper_bound("fake")
        assert abs(bound - (1000 * 1.0 + 500 * 2.0) / 1_000_000) < 1e-9, bound
        # 峰值倍率必须计入上界（高峰价 = 闲时价 × 2）
        caps_peak = dict(caps, peak={"multiplier": 2})
        hp = UsageTracker({"ledger": os.path.join(tmp, "b.jsonl")}, {"fake": {"pricing": caps_peak}})
        assert abs(hp._upper_bound("fake") - bound * 2) < 1e-9
        # 无上限 → SOFT
        soft = UsageTracker({"ledger": os.path.join(tmp, "c.jsonl")},
                            {"fake": {"pricing": {"model": "f", "input": 1.0, "output": 2.0}}})
        assert soft.budget_mode("fake") == "soft"
        # 订阅制 → UNMETERED
        sub = UsageTracker({"ledger": os.path.join(tmp, "d.jsonl")},
                           {"fake": {"pricing": {"billing": "subscription"}}})
        assert sub.budget_mode("fake") == "unmetered"
        print("✅ C2 预算模式：caps 齐全=HARD（含峰值倍率）/ 缺 caps=SOFT / 订阅=UNMETERED")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_overrun():
    tmp = tempfile.mkdtemp(prefix="budget_overrun_")
    try:
        tracker = make_tracker(tmp, daily=10.0, per_call=0.001)
        token = await tracker.reserve("fake")
        # 实际费用 = 0.002 > 预占 0.001 → 超额
        result = Result("t", "fake", True, "ok", 0.0,
                        usage={"input": 1000, "cached": 0, "output": 1000})
        rec = await tracker.settle(token, task=Task(prompt="x"), result=result,
                                   started=tracker.now(), prompt_text="x")
        assert rec.get("overrun") is True, rec
        assert tracker.overrun_harnesses() == ["fake"]
        with open(tracker.ledger, encoding="utf-8") as f:
            assert any(json.loads(l).get("overrun") for l in f if l.strip())
        # 熔断：后续预占被拒绝
        try:
            await tracker.reserve("fake")
        except BudgetExceeded as e:
            assert "budget_overrun" in str(e), e
        else:
            raise AssertionError("超额后必须熔断")
        tracker.clear_overrun()
        await tracker.reserve("fake")
        print("✅ C3 实际费用超出预占：账本记 overrun、熔断后续调用、clear 后恢复")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



async def case_http_caps():
    """C3：HTTP 适配器必须把"输出上限"真正下发，并在输入超限时不发请求。"""
    from core.adapters import http_openai as H
    adapter = H.OpenAIHTTPAdapter("deepseek", {
        "type": "http_openai", "base_url": "http://x", "model": "m", "api_key": "k",
        "pricing": {"model": "m", "input": 1.0, "output": 2.0,
                    "max_input_tokens": 100, "max_output_tokens": 50}})
    task = Task(prompt="hi")
    body = adapter.build_payload(task)
    assert body.get("max_tokens") == 50, body
    long_task = Task(prompt="字" * 500)
    assert adapter.input_over_cap(long_task), "输入超上限应被识别"

    seen = {}

    class Resp:
        def raise_for_status(self): pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 50}}

    class Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None):
            seen["url"], seen["json"] = url, json
            return Resp()

    orig = H.httpx.AsyncClient
    H.httpx.AsyncClient = Client
    try:
        r = await adapter.run(task)
        blocked = await adapter.run(long_task)
    finally:
        H.httpx.AsyncClient = orig
    assert seen["json"]["max_tokens"] == 50, seen
    assert r.ok and r.truncated is True, r
    assert blocked.ok is False and "input_tokens_over_cap" in (blocked.error or ""), blocked
    print("✅ C3 HTTP：max_tokens 真实下发；finish_reason=length 标记 truncated；输入超限不发请求")

async def case_restart_recovery():
    tmp = tempfile.mkdtemp(prefix="budget_restart_")
    try:
        tracker = make_tracker(tmp, daily=1.0, per_call=0.01)
        m = Metered(Inner("fake", harness_cfg()), tracker)
        for _ in range(3):
            await m.run(Task(prompt="x"))
        day = tracker.now().strftime("%Y-%m-%d")
        before = dict(tracker.totals[("*", day)])
        # "重启"：新实例只从账本恢复
        tracker2 = make_tracker(tmp, daily=1.0, per_call=0.01)
        after = dict(tracker2.totals[("*", day)])
        assert before == after, (before, after)
        assert tracker2.pending()["count"] == 0
        assert tracker2.reconcile()["ok"]
        print(f"✅ 重启恢复：账本重放一致（{after['calls']} 次 / {after['cost']:.4f}），预占清零")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_hard_vs_soft():
    tmp = tempfile.mkdtemp(prefix="budget_mode_")
    try:
        # 只有"人工写的 max_cost_per_call"不算 HARD：缺可执行输出上限 → SOFT
        soft_explicit = make_tracker(tmp, daily=1.0, per_call=0.01)
        assert soft_explicit.budget_mode("fake") == "soft", \
            "仅配置 max_cost_per_call 不得标记为 HARD（R2-P1-02 C2）"
        # 补上输入/输出上限 → HARD
        caps_cfg = {"type": "http_openai",
                    "pricing": {"model": "fake", "input": 1.0, "output": 1.0,
                                "max_input_tokens": 1000, "max_output_tokens": 1000}}
        hard = UsageTracker({"ledger": os.path.join(tmp, "hard.jsonl"),
                             "budget": {"daily": 1.0, "on_exceed": "block",
                                        "per_harness": {"fake": {"max_cost_per_call": 0.01}}}},
                            {"fake": caps_cfg})
        assert hard.budget_mode("fake") == "hard", hard.budget_mode("fake")
        hard_rec = hard._make_record(Task(prompt="x"),
                                     Result("t", "fake", True, "ok", 0.0,
                                            usage={"input": 1, "cached": 0, "output": 1}),
                                     hard.now(), "x")
        assert hard_rec["budget_mode"] == "hard"
        soft = make_tracker(tmp, daily=1.0)          # 无单次上界
        assert soft.budget_mode("fake") == "soft"
        soft_rec = soft._make_record(Task(prompt="x"),
                                     Result("t", "fake", True, "ok", 0.0,
                                            usage={"input": 1, "cached": 0, "output": 1}),
                                     soft.now(), "x")
        assert soft_rec["budget_mode"] == "soft"
        print("✅ 预算模式：有单次上界 → hard；无上界 → soft（不谎称硬限额）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_calls_limit():
    tmp = tempfile.mkdtemp(prefix="budget_calls_")
    try:
        tracker = make_tracker(tmp, calls=3)
        m = Metered(Inner("fake", harness_cfg()), tracker)
        done = 0
        for _ in range(6):
            r = await m.run(Task(prompt="x"))
            done += 1 if r.ok else 0
        assert done == 3, f"每日调用次数上限 3，实际放行 {done}"
        print("✅ 每日调用次数上限同样走预占（放行 3 次后拒绝）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    await case_concurrency()
    await case_failure_settlement_unknown()
    await case_cancel_settlement_unknown()
    case_budget_modes()
    await case_overrun()
    await case_http_caps()
    await case_restart_recovery()
    await case_hard_vs_soft()
    await case_calls_limit()
    print("\n✅ 并发预算用例全部通过（预占违规 0）")


asyncio.run(main())
