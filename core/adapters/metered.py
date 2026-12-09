import asyncio
from .base import Adapter
from core.models import Task, Result
from core.usage import UsageTracker, BudgetExceeded


class Metered(Adapter):
    """包在任意 adapter 外面：**原子预占**预算 → 调用 → 结算 / 失败释放。

    顺序（P1-02）：
        RESERVE  在 tracker 的锁内检查"已用 + 在途预占"，通过则占住上界额度
        EXECUTE  真正调用内层执行器
        SETTLE   成功/失败都按**实际**用量记账（失败也可能已经产生 token 费用）
        RELEASE  调用抛异常 / 被取消时释放预占（没有发生费用，不能占着额度）

    路由、规划、汇总的调用也都经过这里，所以一次任务的每一次模型调用都受同一份预算约束。
    """

    def __init__(self, inner: Adapter, tracker: UsageTracker):
        super().__init__(inner.name, inner.cfg)
        self.inner, self.tracker = inner, tracker

    def __getattr__(self, item):              # on_event 等属性透传给内层
        return getattr(self.inner, item)

    async def health(self) -> bool:
        return await self.inner.health()

    async def close(self):
        await self.inner.close()

    async def run(self, task: Task, context: str = "") -> Result:
        started = self.tracker.now()
        try:
            token = await self.tracker.reserve(self.name, purpose=task.purpose)
        except BudgetExceeded as e:
            return Result(task.id, self.name, False, "", 0.0, f"budget_exceeded: {e}")
        try:
            r = await self.inner.run(task, context)
        except asyncio.CancelledError:
            # 已经发出去过请求：取消 ≠ 供应商没计费 → 记 SETTLEMENT_UNKNOWN 并保留风险额度
            await self.tracker.settle_unknown(token, task=task,
                                              reason="cancelled after dispatch",
                                              started=started)
            raise
        except BaseException as e:
            # 同理：无法证明"从未发出请求"，不得直接按 0 释放（R2-P1-02 C4）
            await self.tracker.settle_unknown(token, task=task,
                                              reason=f"{type(e).__name__}: {e}",
                                              started=started)
            raise
        await self.tracker.settle(token, task=task, result=r, started=started,
                                  prompt_text=(context or "") + task.prompt)
        return r
