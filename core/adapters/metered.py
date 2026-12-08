import time
from datetime import datetime
from .base import Adapter
from core.models import Task, Result
from core.usage import UsageTracker, BudgetExceeded


class Metered(Adapter):
    """包在任意 adapter 外面：调用前查预算，调用后记账。路由、规划、汇总的调用也都会经过这里"""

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
        try:
            self.tracker.check(self.name)
        except BudgetExceeded as e:
            return Result(task.id, self.name, False, "", 0.0, f"budget_exceeded: {e}")
        started = self.tracker.now()
        r = await self.inner.run(task, context)
        await self.tracker.record(task=task, result=r, started=started,
                                  prompt_text=(context or "") + task.prompt)
        return r
