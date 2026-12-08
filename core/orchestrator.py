import asyncio, logging, os, re, yaml
from collections import defaultdict
from datetime import datetime
from core.adapters import build, Metered
from core.usage import UsageTracker
from core.router import Router
from core.vault import Vault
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

def load_config(path="config.yaml") -> dict:
    """config.yaml 里的 ${VAR} 先查真实环境变量，再查同目录 .env。
    这样密钥可以放在 .env 里，不必重启已经跑起来的进程（如 DSH / serve）。"""
    raw = open(path, encoding="utf-8").read()
    base = os.path.dirname(os.path.abspath(path)) or "."
    env = read_dotenv(os.path.join(base, ".env"))
    env.update(os.environ)                     # 真实环境变量优先于 .env
    raw = re.sub(r"\$\{(\w+)\}", lambda m: env.get(m.group(1), ""), raw)
    return yaml.safe_load(raw)

class Orchestrator:
    def __init__(self, cfg: dict, workers: int = 3, retries: int = 1, max_jobs: int = 500):
        self.usage = UsageTracker(cfg.get("usage", {}), cfg["harnesses"])
        self.adapters = {n: Metered(build(n, c), self.usage)
                         for n, c in cfg["harnesses"].items() if c.get("enabled")}
        self.router = Router(self.adapters, cfg["router"])
        self.vault = Vault(cfg["vault"])
        self.queue: asyncio.Queue[Task] = asyncio.Queue()
        self.workers, self.retries = workers, retries
        self.results: dict[str, Result] = {}
        self.jobs: dict[str, dict] = {}          # 任务状态，供控制台展示
        self.max_jobs = max_jobs
        self.running = defaultdict(int)          # 每个 harness 正在运行的数量
        self.health: dict[str, bool] = {}
        # 每个 harness 的并发上限（如 codex 同时只跑 1 个，避免改同一仓库冲突）
        self.limits = {n: asyncio.Semaphore(c.get("max_concurrency", 2))
                       for n, c in cfg["harnesses"].items() if c.get("enabled")}

    async def _call(self, name: str, task: Task, ctx: str) -> Result:
        async with self.limits[name]:
            self.running[name] += 1
            try:
                return await self.adapters[name].run(task, ctx)
            finally:
                self.running[name] -= 1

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

    async def _execute(self, task: Task, j: dict) -> Result:
        name = await self.router.pick(task)
        j["harness"] = name
        ctx = await self.vault.build_context(task, harness=name)
        r = None
        for attempt in range(self.retries + 1):
            log.info(f"[{task.id}] → {name} (try {attempt+1})")
            r = await self._call(name, task, ctx)
            if r.ok or (r.error or "").startswith("budget_exceeded"):
                break
        if not r.ok and name != self.router.cfg["default"]:      # 失败兜底
            log.warning(f"[{task.id}] {name} 失败，回退 default")
            r = await self._call(self.router.cfg["default"], task, ctx)
        await self.vault.save_result(task, r)
        self.results[task.id] = r
        return r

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
            asyncio.create_task(self._worker())

    async def close(self):
        try:
            await self.vault.write("_system/usage.md", self.usage.to_markdown())
        except Exception as e:
            log.warning(f"用量报表写入失败: {e}")
        for a in self.adapters.values():
            await a.close()
