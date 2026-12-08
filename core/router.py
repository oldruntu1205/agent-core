import json, re
from core.models import Task

class Router:
    """先规则（tag 关键词），再 LLM 兜底，最后 default"""
    def __init__(self, adapters: dict, cfg: dict):
        self.adapters, self.cfg = adapters, cfg

    def _rule(self, task: Task) -> str | None:
        p = task.prompt.lower()
        best, score = None, 0
        for name, a in self.adapters.items():
            s = sum(1 for t in a.tags if t in p)
            if s > score:
                best, score = name, s
        return best

    async def _llm(self, task: Task) -> str | None:
        judge = self.adapters.get(self.cfg["default"])
        if not judge:
            return None
        menu = {n: a.tags for n, a in self.adapters.items()}
        q = Task(purpose="route", prompt=f"可选执行器及擅长: {json.dumps(menu, ensure_ascii=False)}\n"
                        f"任务: {task.prompt}\n只输出 JSON: {{\"harness\": \"名字\", \"reason\": \"...\"}}")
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
