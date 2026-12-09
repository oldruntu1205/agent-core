"""任务拆解：大任务 → 子任务 DAG → 按依赖并行执行 → 汇总

Plan JSON 格式（由 planner LLM 生成）:
{
  "subtasks": [
    {"id": "t1", "prompt": "...", "harness": "codex" | null, "deps": []},
    {"id": "t2", "prompt": "...", "harness": null, "deps": ["t1"]}
  ],
  "merge": "如何把子任务结果汇总成最终答案"
}
"""
import asyncio, json, logging, re
from dataclasses import dataclass, field
from datetime import datetime
from core.context_policy import ContextPolicy
from core.models import Task, Result
from core.plan_validator import PlanValidationError, validate_plan

log = logging.getLogger("planner")

PLANNER_PROMPT = """你是任务规划器。把用户任务拆成 2~{max_n} 个可独立执行的子任务。
可用执行器及擅长领域: {menu}
规则:
- 每个子任务要自包含、可单独交给一个执行器完成
- 有先后依赖的用 deps 标出（填前置子任务 id）；没有依赖的会并行执行
- harness 填最合适的执行器名，不确定就填 null（交给路由器决定）
- 任务本身很简单、不需要拆时，只输出 1 个子任务
只输出 JSON，不要解释:
{"subtasks":[{"id":"t1","prompt":"...","harness":null,"deps":[]}],"merge":"汇总要求"}

用户任务: {task}"""

MERGE_PROMPT = """原始任务: {task}
汇总要求: {merge}

以下是各子任务的结果:
{parts}

请据此给出最终的完整结果。失败或跳过的子任务要在结尾说明影响。"""


def fill(tpl: str, **kw) -> str:
    """简单占位符替换，避免 str.format 与 JSON 花括号冲突"""
    for k, v in kw.items():
        tpl = tpl.replace("{" + k + "}", str(v))
    return tpl


class PlanError(Exception):
    pass


@dataclass
class SubTask:
    id: str
    prompt: str
    harness: str | None = None
    deps: list[str] = field(default_factory=list)
    status: str = "pending"          # pending / running / done / failed / skipped
    result: Result | None = None


@dataclass
class Plan:
    goal: str
    subtasks: dict[str, SubTask]
    merge: str = "整合所有子任务结果"
    id: str = field(default_factory=lambda: Task(prompt="").id)
    final: Result | None = None

    def to_markdown(self) -> str:
        icon = {"pending": "⏳", "running": "🔄", "done": "✅", "failed": "❌", "skipped": "⏭️"}
        lines = ["```mermaid", "graph LR"]
        for s in self.subtasks.values():
            lines.append(f'  {s.id}["{s.id}: {s.harness or "auto"}"]')
            lines += [f"  {d} --> {s.id}" for d in s.deps]
        lines.append("```")
        rows = [f"| {icon[s.status]} | {s.id} | {s.harness or 'auto'} | {', '.join(s.deps) or '-'} | "
                f"{s.prompt[:50].replace('|', '/')} | "
                f"{f'[[agents/{s.result.harness}/runs/{datetime.now():%Y-%m-%d}-{s.result.task_id}]]' if s.result else ''} |"
                for s in self.subtasks.values()]
        return (f"---\ntype: plan\nplan_id: {self.id}\nstatus: {'done' if self.final and self.final.ok else 'running'}\n"
                f"updated: {datetime.now().isoformat(timespec='seconds')}\n---\n"
                f"# 计划：{self.goal[:60]}\n\n" + "\n".join(lines) +
                "\n\n| 状态 | ID | 执行器 | 依赖 | 子任务 | 产出 |\n|---|---|---|---|---|---|\n" +
                "\n".join(rows) +
                (f"\n\n## 最终结果\n{self.final.output}" if self.final and self.final.ok else ""))


def parse_plan(goal: str, text: str, known: set[str], max_n: int) -> Plan:
    """解析并校验 planner 输出：统一走 PlanValidator（Schema/数量/ID/依赖/环）。"""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise PlanError("planner 没有输出 JSON")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise PlanError(f"planner JSON 无法解析: {e}") from e
    if not isinstance(data, dict):
        raise PlanError("planner 输出不是对象")
    try:
        norm = validate_plan(data, max_n=max_n, source="planner")
    except PlanValidationError as e:
        raise PlanError(str(e)) from e
    subs: dict[str, SubTask] = {}
    for s in norm["subtasks"]:
        h = s.get("harness")
        subs[s["id"]] = SubTask(s["id"], s["prompt"], h if h in known else None, s["deps"])
    return Plan(goal, subs, str(data.get("merge") or "整合所有子任务结果"))


class Planner:
    def __init__(self, orch, max_subtasks: int = 6, max_parallel: int = 4, dep_chars: int = 4000):
        self.o = orch
        self.max_n, self.dep_chars = max_subtasks, dep_chars
        self.sem = asyncio.Semaphore(max_parallel)
        self.policy = getattr(orch, "policy", None) or ContextPolicy()

    async def _judge_call(self, name: str, task: Task) -> Result:
        """规划/汇总的模型调用必须走编排层的并发限制（P2-09：原先直接 judge.run 绕过）。"""
        call = getattr(self.o, "call_direct", None)
        if call is not None:
            return await call(name, task)
        return await self.o.adapters[name].run(task)

    async def make_plan(self, goal: str) -> Plan:
        default = self.o.router.cfg["default"]
        menu = json.dumps({n: a.tags for n, a in self.o.adapters.items()}, ensure_ascii=False)
        q = Task(purpose="plan", prompt=fill(PLANNER_PROMPT, max_n=self.max_n, menu=menu, task=goal))
        for attempt in range(2):
            r = await self._judge_call(default, q)
            try:
                return parse_plan(goal, r.output, set(self.o.adapters), self.max_n)
            except (PlanError, json.JSONDecodeError, KeyError) as e:
                log.warning(f"计划无效（第 {attempt+1} 次）: {e}")
                q = Task(purpose="plan", prompt=q.prompt + f"\n\n上次输出无效（{e}），请严格按 JSON 格式重新输出。")
        log.warning("拆解失败，退化为单任务")
        return Plan(goal, {"t1": SubTask("t1", goal)}, "直接输出结果")

    async def _resolve_harness(self, s: SubTask) -> str:
        """执行前把执行器定下来：既避免"同一任务路由两次"（重复计费），
        也让依赖结果的跨信任域过滤知道**消费者是谁**（P0-01）。"""
        if s.harness in self.o.adapters:
            return s.harness
        picked = await self.o.router.pick(Task(prompt=s.prompt))
        return picked

    def _with_deps(self, s: SubTask, plan: Plan, harness: str) -> tuple[str, str]:
        """拼依赖上下文，返回 (prompt, prompt 自身的最高敏感级)。

        R2-P0-01：过滤**之后**再定级 —— 被替换成 REDACTED 的依赖内容不再抬高等级；
        定级结果会写进 Task.sensitivity，若之后发生 Fallback，编排层会按新执行器的
        信任域**重新校验**（不依赖"当初是按谁过滤的"）。
        """
        if not s.deps:
            return s.prompt, "public"
        pol = self.policy
        parts, chunks = [], []
        for d in s.deps:
            dep = plan.subtasks[d].result
            text = (dep.output or "")[:self.dep_chars] if dep else ""
            lvl = pol.classify_result(dep) if dep else "internal"
            text = pol.filter_text(text, lvl, harness, f"前置任务 {d} 的结果", derived=True)
            parts.append(f"## 前置任务 {d} 的结果\n{text}")
            chunks.append((text, lvl))
        prompt = "\n\n".join(parts) + f"\n\n## 你的任务\n{s.prompt}"
        return prompt, pol.effective_level(chunks, harness)

    async def _run_sub(self, s: SubTask, plan: Plan, done: dict[str, asyncio.Event]):
        for d in s.deps:
            await done[d].wait()
        try:
            if any(plan.subtasks[d].status != "done" for d in s.deps):
                s.status = "skipped"
                log.info(f"[{plan.id}/{s.id}] ⏭️ 前置失败，跳过")
                return
            async with self.sem:
                s.status = "running"
                await self._save(plan)
                harness = await self._resolve_harness(s)
                s.harness = harness
                log.info(f"[{plan.id}/{s.id}] ▶ {harness}: {s.prompt[:40]}")
                prompt, sensitivity = self._with_deps(s, plan, harness)
                s.result = await self.o._run_one(
                    Task(prompt=prompt, harness=harness, sensitivity=sensitivity,
                         derived_from=[f"deps:{','.join(s.deps)}"] if s.deps else []))
                s.harness = s.result.harness or harness
                s.status = "done" if s.result.ok else "failed"
                log.info(f"[{plan.id}/{s.id}] {'✅' if s.result.ok else '❌'} {s.result.seconds:.1f}s")
        finally:
            done[s.id].set()
            await self._save(plan)

    async def _save(self, plan: Plan):
        await self.o.vault.write(f"plans/{plan.id}.md", plan.to_markdown())

    async def run(self, goal: str, plan: Plan | None = None) -> Plan:
        plan = plan or await self.make_plan(goal)
        log.info(f"[{plan.id}] 拆成 {len(plan.subtasks)} 个子任务")
        await self._save(plan)
        done = {k: asyncio.Event() for k in plan.subtasks}
        await asyncio.gather(*(self._run_sub(s, plan, done) for s in plan.subtasks.values()))

        subs = list(plan.subtasks.values())
        if len(subs) == 1 and subs[0].result:
            plan.final = subs[0].result
        else:
            consumer = self.o.router.cfg["default"]
            chunks, rendered = [], []
            for s in subs:
                lvl = self.policy.classify_result(s.result) if s.result else "internal"
                body = self.policy.filter_text(
                    (s.result.output if s.result and s.result.ok
                     else (s.result.error if s.result else "未执行"))[:self.dep_chars],
                    lvl, consumer, f"子任务 {s.id} 产出", derived=True)
                chunks.append((body, lvl))
                rendered.append(f"### {s.id}（{s.harness or '-'}，{s.status}）\n{s.prompt}\n\n{body}")
            parts = "\n\n".join(rendered)
            plan.final = await self._judge_call(
                consumer, Task(purpose="merge", prompt=fill(MERGE_PROMPT, task=goal,
                                                             merge=plan.merge, parts=parts),
                               sensitivity=self.policy.effective_level(chunks, consumer),
                               derived_from=["merge"]))
        await self._save(plan)
        return plan
