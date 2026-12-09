import json, re, logging
from core.models import Task

log = logging.getLogger("router")


class Router:
    """先规则（tag 关键词），再 LLM 兜底，最后 default

    P2-09：LLM 兜底是一次真实的模型调用，必须和普通任务一样受 harness 并发上限约束
    （历史实现直接 `judge.run()`，绕过了 `Orchestrator.limits`，在并发提交时会打爆
    单 harness 的并发配额）。`call` 由编排层注入；没注入时退回直调（测试/单机脚本）。
    """

    def __init__(self, adapters: dict, cfg: dict, call=None):
        self.adapters, self.cfg = adapters, cfg
        self._call = call

    def _rule(self, task: Task) -> str | None:
        p = task.prompt.lower()
        best, score = None, 0
        for name, a in self.adapters.items():
            s = sum(1 for t in a.tags if t in p)
            if s > score:
                best, score = name, s
        return best

    async def _llm(self, task: Task) -> str | None:
        default = self.cfg["default"]
        judge = self.adapters.get(default)
        if not judge:
            return None
        menu = {n: a.tags for n, a in self.adapters.items()}
        q = Task(purpose="route", prompt=f"可选执行器及擅长: {json.dumps(menu, ensure_ascii=False)}\n"
                        f"任务: {task.prompt}\n只输出 JSON: {{\"harness\": \"名字\", \"reason\": \"...\"}}")
        if self._call is not None:
            r = await self._call(default, q, "")
        else:
            r = await judge.run(q)
        m = re.search(r"\{.*\}", r.output, re.S)
        try:
            name = json.loads(m.group(0))["harness"] if m else None
        except Exception:
            name = None
        return name if name in self.adapters else None

    async def pick(self, task: Task) -> str:
        if task.harness in self.adapters:
            return task.harness
        return (self._rule(task)
                or (self.cfg.get("llm_fallback") and await self._llm(task))
                or self.cfg["default"])
