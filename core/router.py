import json, re, logging
from core.capability import CapabilityError, CapabilityPolicy
from core.context_policy import ContextPolicy, SensitivityBlocked, combine
from core.models import Task

log = logging.getLogger("router")


class Router:
    """先规则（tag 关键词），再 LLM 兜底，最后 default。

    三条纪律（V0.2.2 收口）：

    1. **约束先行**（R2-P1-01）：路由候选必须先过 `Task.constraints`——缺能力、带禁止能力、
       不在允许列表、信任域不符的执行器一律不参与竞争；连 default 都不满足就抛
       `CAPABILITY_UNAVAILABLE`，不"先派出去再说"。
    2. **不泄露 prompt**（R2-P0-01）：LLM 兜底会把 `task.prompt` 发给 judge 执行器，
       所以发之前必须按 judge 的信任域检查内容等级；不允许就跳过 LLM 兜底
       （宁可退回规则/default，也不把私有内容送给受限模型）。
    3. **并发受控**（P2-09）：LLM 兜底走编排层注入的 `call`，不直调 adapter。
    """

    def __init__(self, adapters: dict, cfg: dict, call=None,
                 caps: CapabilityPolicy | None = None, policy: ContextPolicy | None = None):
        self.adapters, self.cfg = adapters, cfg
        self._call = call
        self.caps = caps or CapabilityPolicy(adapters)
        self.policy = policy or ContextPolicy()

    def _ok(self, name: str, task: Task) -> bool:
        try:
            self.caps.check(name, getattr(task, "constraints", None),
                            trust=self.policy.trust(name))
        except CapabilityError:
            return False
        return True

    def _rule(self, task: Task, names) -> str | None:
        p = task.prompt.lower()
        best, score = None, 0
        for name in names:
            a = self.adapters[name]
            s = sum(1 for t in a.tags if t in p)
            if s > score:
                best, score = name, s
        return best

    async def _llm(self, task: Task, names) -> str | None:
        default = self.cfg["default"]
        if default not in self.adapters or default not in names:
            return None
        level = combine(task.sensitivity or "public")
        try:
            self.policy.check_egress(default, level, f"{task.id}:route-prompt")
        except SensitivityBlocked as e:
            log.warning("[%s] 跳过 LLM 路由：prompt 等级高于 %s 的信任域（%s）",
                        task.id, default, e)
            return None
        menu = {n: self.adapters[n].tags for n in names}
        q = Task(purpose="route", sensitivity=level,
                 prompt=f"可选执行器及擅长: {json.dumps(menu, ensure_ascii=False)}\n"
                        f"任务: {task.prompt}\n只输出 JSON: {{\"harness\": \"名字\", \"reason\": \"...\"}}")
        if self._call is not None:
            r = await self._call(default, q, "")
        else:
            r = await self.adapters[default].run(q)
        m = re.search(r"\{.*\}", r.output, re.S)
        try:
            name = json.loads(m.group(0))["harness"] if m else None
        except Exception:
            name = None
        return name if name in names else None

    async def pick(self, task: Task) -> str:
        names = [n for n in self.adapters if self._ok(n, task)]
        if not names:
            raise CapabilityError(
                f"任务 {task.id} 没有满足约束的执行器（候选 {sorted(self.adapters)}，"
                f"约束 {getattr(task, 'constraints', None)}）",
                detail={"candidates": sorted(self.adapters)})
        if task.harness in names:
            return task.harness
        return (self._rule(task, names)
                or (self.cfg.get("llm_fallback") and await self._llm(task, names))
                or (self.cfg["default"] if self.cfg["default"] in names else names[0]))
