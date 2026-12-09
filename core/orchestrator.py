import asyncio, logging, os, re, yaml
from collections import defaultdict
from datetime import datetime
from core.adapters import build, Metered
from core.usage import UsageTracker
from core.capability import CapabilityError, CapabilityPolicy
from core.router import Router
from core.vault import Vault
from core.context_policy import ContextPolicy, SensitivityBlocked, combine
from core.supervisor import ProcessSupervisor
from core.models import Task, Result

log = logging.getLogger("core")

def read_dotenv(path: str) -> dict:
    """读 .env（KEY=VALUE 每行一条）：忽略空行与 # 注释，去掉成对引号。
    返回的字典只用于补齐 ${VAR}，不会写回进程环境。"""
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                if k:
                    out[k] = v
    except FileNotFoundError:
        pass
    return out

def load_config(path: str | None = None) -> dict:
    """config.yaml 里的 ${VAR} 先查真实环境变量，再查同目录 .env。
    这样密钥可以放在 .env 里，不必重启已经跑起来的进程（如 DSH / serve）。

    配置来源优先级：显式参数 > 环境变量 `AGENT_CORE_CONFIG` > `config.yaml`。
    没有 `config.yaml`（它不入库，新克隆/CI 上不存在）时退回 `config.example.yaml`，
    否则 `archivectl` / `backup --check` / `config_guard` 在干净仓库里会直接 FileNotFoundError。
    """
    path = path or os.environ.get("AGENT_CORE_CONFIG") or "config.yaml"
    if not os.path.isfile(path) and os.path.basename(path) == "config.yaml" \
            and os.path.isfile("config.example.yaml"):
        path = "config.example.yaml"
        log.warning("没有 config.yaml（本机配置不入库），本次使用 config.example.yaml")
    raw = open(path, encoding="utf-8").read()
    base = os.path.dirname(os.path.abspath(path)) or "."
    env = read_dotenv(os.path.join(base, ".env"))
    env.update(os.environ)                     # 真实环境变量优先于 .env
    raw = re.sub(r"\$\{(\w+)\}", lambda m: env.get(m.group(1), ""), raw)
    return yaml.safe_load(raw)

class Orchestrator:
    def __init__(self, cfg: dict, workers: int = 3, retries: int = 1, max_jobs: int = 500):
        self.cfg = cfg
        harness_cfgs = cfg["harnesses"]
        self.usage = UsageTracker(cfg.get("usage", {}), harness_cfgs)
        # 统一数据分级/信任域（P0-01）：Vault / Planner / Team 共用这一份
        self.policy = ContextPolicy(cfg.get("context_policy"),
                                   legacy_inject=(cfg.get("vault") or {}).get("inject") or {},
                                   harness_types={n: c.get("type") for n, c in harness_cfgs.items()})
        self.supervisor = ProcessSupervisor()      # 进程树回收（P1-07），adapter/team 共用
        self.adapters = {n: Metered(build(n, c), self.usage)
                         for n, c in harness_cfgs.items() if c.get("enabled")}
        for a in self.adapters.values():           # 让 CLI/ACP 适配器用同一个监督者
            if hasattr(a.inner, "supervisor"):
                a.inner.supervisor = self.supervisor
        # 能力判定与敏感度判定各一份，贯穿路由/重试/回退（R2-P1-01 / R2-P0-01）
        self.caps = CapabilityPolicy(self.adapters)
        self.router = Router(self.adapters, cfg["router"], call=self._call,
                             caps=self.caps, policy=self.policy)
        self.vault = Vault(cfg["vault"], policy=self.policy)
        self.queue: asyncio.Queue[Task] = asyncio.Queue()
        self.workers, self.retries = workers, retries
        self.results: dict[str, Result] = {}
        self.jobs: dict[str, dict] = {}          # 任务状态，供控制台展示
        self.max_jobs = max_jobs
        self.running = defaultdict(int)          # 每个 harness 正在运行的数量
        self.health: dict[str, bool] = {}
        # 每个 harness 的并发上限（如 codex 同时只跑 1 个，避免改同一仓库冲突）
        self.limits = {n: asyncio.Semaphore(c.get("max_concurrency", 2))
                       for n, c in harness_cfgs.items() if c.get("enabled")}
        self._bg: set = set()                    # 后台 worker task，close 时要收

    async def _call(self, name: str, task: Task, ctx: str) -> Result:
        """所有"调模型"的路径都必须经过这里：受 harness 并发上限约束（P2-09）。"""
        async with self.limits[name]:
            self.running[name] += 1
            try:
                return await self.adapters[name].run(task, ctx)
            finally:
                self.running[name] -= 1

    async def call_direct(self, name: str, task: Task, ctx: str = "") -> Result:
        """给 Router/Planner 用的公开入口（不再直接绕过并发限制去跑 adapter）。"""
        return await self._call(name, task, ctx)

    def _job(self, task: Task, source: str) -> dict:
        j = self.jobs.get(task.id)
        if j is None:
            j = {"id": task.id, "prompt": task.prompt, "requested": task.harness, "project": task.project,
                 "status": "queued", "harness": None, "created": task.created, "finished": None,
                 "source": source, "result": None, "error": None}
            self.jobs[task.id] = j
            if len(self.jobs) > self.max_jobs:          # 只保留最近的，优先丢弃已结束的
                for k in [k for k, v in self.jobs.items() if v["status"] in ("done", "failed")][:len(self.jobs) - self.max_jobs]:
                    self.jobs.pop(k, None)
        return j

    async def submit(self, task: Task) -> str:
        self._job(task, "api")
        await self.queue.put(task)
        return task.id

    async def _run_one(self, task: Task) -> Result:
        j = self._job(task, "plan")               # 不经 submit 进来的是拆解计划的子任务
        j["status"] = "running"
        try:
            r = await self._execute(task, j)
        except Exception as e:
            j.update(status="failed", error=f"{type(e).__name__}: {e}",
                     finished=datetime.now().isoformat(timespec="seconds"))
            raise
        j.update(status="done" if r.ok else "failed", harness=r.harness, result=r,
                 finished=datetime.now().isoformat(timespec="seconds"))
        return r

    # ---------------- 统一安全出口（R2-P0-01 A3） ----------------
    async def _dispatch(self, name: str, task: Task, ctx: str, level: str) -> Result:
        """Task → 约束 → 敏感度 →（Metered 内预算预占）→ Harness。

        所有真正把内容发给执行器的路径都必须走这里：正常执行、自动路由、重试、回退、
        Planner 拆解、DAG 依赖传递、团队审计/打回/交付汇总。
        任何一关不通过 → 抛异常由调用方转成明确的失败结果，**绝不降级放行**。
        """
        self.caps.check(name, getattr(task, "constraints", None),
                        trust=self.policy.trust(name))
        self.policy.check_egress(name, level, label=f"{task.id}:{task.purpose}")
        return await self._call(name, task, ctx)

    def _blocked_result(self, task: Task, name: str, exc: Exception, level: str) -> Result:
        code = getattr(exc, "code", type(exc).__name__)
        r = Result(task.id, name, False, "", 0.0, f"{code}: {exc}")
        r.context_level = level
        r.sensitivity = level
        log.warning("[%s] 拒绝发送 → %s：%s", task.id, name, exc)
        return r

    async def _execute(self, task: Task, j: dict) -> Result:
        name = await self.router.pick(task)
        j["harness"] = name
        # 上下文按"消费者"构建一次；**切换执行器时必须重建**（P0-01：Fallback 复用原上下文
        # 曾经把用户画像/私有记忆整份送给受限执行器）
        ctx, ctx_level = await self.vault.build_context_with_meta(task, harness=name)
        # prompt 本身也可能已包含派生敏感内容（依赖结果/打回意见…）→ 与 ctx 取较高者
        level = combine(ctx_level, task.sensitivity or "public")
        r, blocked, blocked_harness = None, None, name
        for attempt in range(self.retries + 1):
            log.info(f"[{task.id}] → {name} (try {attempt+1})")
            try:
                r = await self._dispatch(name, task, ctx, level)
            except (CapabilityError, SensitivityBlocked) as e:
                blocked, r = e, None
                break
            if r.ok or (r.error or "").startswith("budget_exceeded"):
                break
        default = self.router.cfg["default"]
        constraints = getattr(task, "constraints", None)
        can_fallback = (blocked is None and r is not None and not r.ok
                        and name != default
                        and (constraints is None or constraints.allow_fallback))
        if can_fallback:
            fb = default
            log.warning(f"[{task.id}] {name} 失败，回退 {fb}（上下文/约束/敏感度重新校验）")
            ctx_fb, ctx_level_fb = await self.vault.build_context_with_meta(task, harness=fb)
            level_fb = combine(ctx_level_fb, task.sensitivity or "public")
            try:
                r = await self._dispatch(fb, task, ctx_fb, level_fb)
                j["harness"] = fb                                # 实际执行器身份（P1-01）
                level = level_fb
            except (CapabilityError, SensitivityBlocked) as e:
                blocked, r, blocked_harness = e, None, fb
                log.warning(f"[{task.id}] 回退被拒绝（{e}）：不得扩大授权范围")
        if blocked is not None:
            r = self._blocked_result(task, blocked_harness, blocked, level)
        r.context_level = level                                  # 供下游派生载荷定级
        r.sensitivity = level
        r.derived_from = list(task.derived_from)
        j["harness"] = r.harness or j.get("harness")
        await self.vault.save_result(task, r)
        self.results[task.id] = r
        self._trim_results()
        return r

    def _trim_results(self, keep: int | None = None):
        """results 只保留最近 N 条（P2-07）：修掉"内存只增不减"，但不碰从未完成的记录。"""
        keep = keep or self.max_jobs
        if len(self.results) <= keep:
            return
        alive = {j["id"] for j in self.jobs.values() if j.get("status") in ("queued", "running")}
        for tid in list(self.results):
            if len(self.results) <= keep:
                break
            if tid not in alive:
                self.results.pop(tid, None)

    async def _worker(self):
        while True:
            t = await self.queue.get()
            try:
                await self._run_one(t)
            except Exception as e:
                log.exception(f"[{t.id}] crashed: {e}")
            finally:
                self.queue.task_done()

    async def start(self):
        for n, a in self.adapters.items():
            self.health[n] = await a.health()
            log.info(f"{n}: {'OK' if self.health[n] else 'NOT FOUND'}")
        for _ in range(self.workers):
            t = asyncio.create_task(self._worker())
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)

    async def close(self):
        try:
            await self.vault.write("_system/usage.md", self.usage.to_markdown())
        except Exception as e:
            log.warning(f"用量报表写入失败: {e}")
        for t in list(self._bg):                 # 先取消 worker（P1-07：别留下悬挂任务）
            t.cancel()
        for t in list(self._bg):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._bg.clear()
        await self.supervisor.shutdown()         # 再回收可能残留的进程树
        for a in self.adapters.values():
            await a.close()
