"""Runtime 稳定性整改（P2-01/04/06/07/08/09）：python tests/test_runtime_stability.py

覆盖：
  P2-01 单子任务 Planner 重复计费
  P2-04 自动备份繁忙时排队而不是丢弃
  P2-06 归档后交付物路径解析（记录里的旧路径失效也能找到；越界路径被忽略）
  P2-07 results/jobs/plans/teams 生命周期与清理（保护在跑、未落盘）
  P2-08 CLI 失败后的二次 KeyError / AttributeError
  P2-09 路由、规划、汇总统一进入 Harness 并发控制
"""
import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main as main_mod                                      # noqa: E402
from core.console import ConsoleAPI                          # noqa: E402
from core.models import Result, Task                         # noqa: E402
from core.planner import Plan, Planner, SubTask              # noqa: E402
from core.router import Router                               # noqa: E402


# ---------------- P2-01 ----------------
def case_single_subtask_billing():
    r = Result("t1", "a", True, "ok", 0.0, cost=0.5)
    s = SubTask("t1", "p", harness="a")
    s.result = r
    plan = Plan("g", {"t1": s})
    plan.final = r                       # 单子任务：final 就是同一个对象
    api = ConsoleAPI(type("O", (), {"adapters": {}, "jobs": {}, "queue": None})(),
                     cfg={"console": {}})
    import core.console as console_mod
    orig = console_mod.Planner
    try:
        console_mod.Planner = lambda *_a, **_k: None
        e = {"id": "p1", "goal": "g", "state": "done", "plan": plan, "error": None,
             "created": "2026-12-09T00:00:00"}
        view = api._plan_view(e)
        assert abs(view["cost"] - 0.5) < 1e-9, f"单子任务被重复计费: {view['cost']}"
        # 多子任务时 final 是独立对象 → 必须相加
        r2 = Result("t2", "a", True, "ok", 0.0, cost=0.3)
        s2 = SubTask("t2", "q", harness="a")
        s2.result = r2
        plan2 = Plan("g", {"t1": s, "t2": s2})
        plan2.final = Result("m", "a", True, "merge", 0.0, cost=0.2)
        e2 = dict(e, plan=plan2)
        assert abs(api._plan_view(e2)["cost"] - 1.0) < 1e-9
        print("✅ P2-01 单子任务不重复计费（0.5），多子任务仍正确相加（1.0）")
    finally:
        console_mod.Planner = orig


# ---------------- P2-04 ----------------
async def case_backup_queue():
    api = ConsoleAPI(type("O", (), {"adapters": {}, "jobs": {}, "queue": None})(),
                     cfg={"console": {}, "team": {"backup": {"enabled": True}}})
    calls = []

    async def fake_run_backup():
        calls.append(time.time())
        await asyncio.sleep(0.15)
        return 0

    api.run_backup = fake_run_backup
    api.schedule_backup()
    await asyncio.sleep(0.01)
    api.schedule_backup()          # 繁忙期间再次请求 → 必须排队而不是丢弃
    api.schedule_backup()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if len(calls) >= 2 and not getattr(api, "_backup_running", False):
            break
    assert len(calls) >= 2, f"繁忙时的备份请求被丢弃：只跑了 {len(calls)} 次"
    assert not getattr(api, "_backup_running", False), "备份状态未复位"
    print(f"✅ P2-04 备份繁忙时排队：共执行 {len(calls)} 次（合并重复请求，未丢弃变更）")


# ---------------- P2-06 ----------------
def case_deliverable_path_resolution():
    base = tempfile.mkdtemp(prefix="stab_path_")
    try:
        os.makedirs(os.path.join(base, "run-x", "tasks"))
        with open(os.path.join(base, "run-x", "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("正文")
        api = ConsoleAPI(type("O", (), {"adapters": {}, "jobs": {}, "queue": None})(),
                         cfg={"team": {"deliverables_dir": base}})
        # 记录里的路径已失效（旧机器/被移动）→ 仍能按 id 解析到当前目录
        api.teams["run-x"] = {"id": "run-x", "goal": "g", "state": "delivered",
                              "created": "2026-01-01T00:00:00", "run": None,
                              "persisted": {"id": "run-x", "deliverable_path": "/old/machine/run-x"}}
        got = api.get_team_deliverable("run-x")
        assert got["state"] in ("active", "live") and "deliverable.md" in got["texts"], got
        assert "files" in got and "deliverable.md" in got["files"], got
        # 未知 id 仍必须是 404（新增的 200 元数据响应只针对"已知任务"）
        try:
            api.get_team_deliverable("no-such-run")
        except Exception as e:
            assert getattr(e, "status", None) == 404, e
        else:
            raise AssertionError("未知 id 必须 404")
        # 越出 deliverables 根的路径必须被忽略（不能借持久化字段读任意目录）
        api.teams["run-evil"] = {"id": "run-evil", "goal": "g", "state": "delivered",
                                 "created": "2026-01-01T00:00:00", "run": None,
                                 "persisted": {"id": "run-evil",
                                               "deliverable_path": os.path.dirname(base)}}
        try:
            api.get_team_deliverable("run-evil")
        except Exception as e:
            assert getattr(e, "status", None) == 404, e
        else:
            raise AssertionError("越界路径必须被忽略（最终 404）")
        print("✅ P2-06 归档/移动后的交付物路径可解析；越界持久化路径被忽略")
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------------- P2-07 ----------------
def case_memory_lifecycle():
    api = ConsoleAPI(type("O", (), {"adapters": {}, "jobs": {}, "queue": None})(),
                     cfg={"console": {"max_plans": 2, "max_teams": 2}})
    for i in range(6):
        api.plans[f"old{i}"] = {"id": f"old{i}", "goal": "g", "state": "done",
                                "plan": None, "error": None,
                                "created": f"2026-12-0{i+1}T00:00:00"}
    api.plans["live"] = {"id": "live", "goal": "g", "state": "running", "plan": None,
                         "error": None, "created": "2026-01-01T00:00:00"}
    api.teams["live-team"] = {"id": "live-team", "goal": "g", "state": "auditing",
                              "run": None, "error": None, "created": "2026-01-01T00:00:00"}
    api.teams["unpersisted"] = {"id": "unpersisted", "goal": "g", "state": "delivered",
                                "run": type("R", (), {"state": "delivered"})(),
                                "error": None, "created": "2026-02-01T00:00:00"}
    for i in range(5):
        api.teams[f"done{i}"] = {"id": f"done{i}", "goal": "g", "state": "delivered",
                                 "run": type("R", (), {"state": "delivered"})(),
                                 "error": None, "created": f"2026-03-0{i+1}T00:00:00",
                                 "_persisted": True}
    api._trim_memory()
    assert len(api.plans) <= 2 or "live" in api.plans, api.plans.keys()
    assert "live" in api.plans, "在跑的计划不能被清理"
    assert "live-team" in api.teams, "在跑的团队任务不能被清理"
    assert "unpersisted" in api.teams, "尚未落盘的记录不能被清理"
    assert len(api.teams) <= 2, f"已落盘的旧记录应被收敛: {list(api.teams)}"
    print(f"✅ P2-07 生命周期：在跑/未落盘保留，已落盘旧记录收敛（plans={len(api.plans)} teams={len(api.teams)}）")


# ---------------- P2-08 ----------------
class FakeQueue:
    async def join(self):
        return None


class FakeOrchCli:
    def __init__(self, cfg):
        self.results = {}
        self.jobs = {}
        self.queue = FakeQueue()

    async def start(self):
        return None

    async def submit(self, task: Task):
        self.jobs[task.id] = {"id": task.id, "status": "failed",
                              "error": "worker crashed before result"}
        return task.id

    async def close(self):
        return None


class FakePlan:
    subtasks = {}
    final = None
    id = "p1"


class FakePlanner:
    def __init__(self, *a, **k):
        pass

    async def run(self, prompt):
        return FakePlan()


async def case_main_no_secondary_error():
    old_orch, old_cfg, old_planner = main_mod.Orchestrator, main_mod.load_config, main_mod.Planner
    try:
        main_mod.Orchestrator = FakeOrchCli
        main_mod.load_config = lambda *a, **k: {}
        main_mod.Planner = FakePlanner
        buf = io.StringIO()
        with redirect_stdout(buf):
            await main_mod.once("任务", None, [], False)          # 旧版：o.results[tid] → KeyError
            await main_mod.once("任务", None, [], True)           # 旧版：p.final.output → AttributeError
        out = buf.getvalue()
        assert "worker crashed before result" in out, out
        assert "没有生成最终结果" in out, out
        print("✅ P2-08 CLI 失败路径不再二次报错（KeyError / AttributeError 已修）")
    finally:
        main_mod.Orchestrator, main_mod.load_config, main_mod.Planner = old_orch, old_cfg, old_planner


# ---------------- P2-09 ----------------
class CountingPlannerOrch:
    def __init__(self):
        self.calls = 0
        self.adapters = {"d": type("A", (), {"tags": []})()}
        self.router = type("R", (), {"cfg": {"default": "d"}})()

    async def call_direct(self, name, task, ctx=""):
        self.calls += 1
        return Result(task.id, name, True, '{"subtasks":[{"id":"t1","prompt":"p"}]}', 0.0)


async def case_router_planner_use_gate():
    orch = CountingPlannerOrch()
    planner = Planner(orch)
    plan = await planner.make_plan("目标")
    assert orch.calls == 1, f"规划必须走 call_direct，实际 {orch.calls}"
    assert list(plan.subtasks) == ["t1"]

    class A:
        name = "d"
        tags = []

        def __init__(self):
            self.cfg = {"type": "http_openai"}

        async def run(self, task, context=""):
            raise AssertionError("Router 不应绕过并发控制直调 adapter")

    async def call(name, task, ctx=""):
        orch.calls += 1
        return Result(task.id, name, True, '{"harness": "d"}', 0.0)

    r = Router({"d": A()}, {"default": "d", "llm_fallback": True}, call=call)
    picked = await r.pick(Task(prompt="随便"))
    assert picked == "d" and orch.calls == 2, (picked, orch.calls)
    print("✅ P2-09 路由/规划统一走编排层入口（不再直调 adapter 绕过并发上限）")


async def case_call_direct_limits():
    from core.orchestrator import Orchestrator
    tmp = tempfile.mkdtemp(prefix="stab_conc_")
    try:
        cfg = {"vault": {"mode": "fs", "path": tmp, "context_budget": 1000},
               "harnesses": {"h": {"type": "http_openai", "enabled": True,
                                   "max_concurrency": 1, "base_url": "http://x", "api_key": "k",
                                   "model": "m"}},
               "router": {"default": "h"}, "usage": {"ledger": os.path.join(tmp, "u.jsonl")}}
        o = Orchestrator(cfg)
        state = {"cur": 0, "max": 0}

        class Slow:
            name = "h"
            cfg = None
            tags = []

            def __init__(self):
                self.cfg = cfg["harnesses"]["h"]

            async def run(self, task, context=""):
                state["cur"] += 1
                state["max"] = max(state["max"], state["cur"])
                await asyncio.sleep(0.05)
                state["cur"] -= 1
                return Result(task.id, "h", True, "ok", 0.0)

        o.adapters = {"h": Slow()}
        o.limits = {"h": asyncio.Semaphore(1)}
        await asyncio.gather(*[o.call_direct("h", Task(prompt=str(i))) for i in range(5)])
        assert state["max"] == 1, f"并发上限 1 被突破：峰值 {state['max']}"
        print("✅ P2-09 call_direct 受 harness 并发上限约束（峰值并发 = 1）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_config_source():
    """配置来源：显式参数 > AGENT_CORE_CONFIG > config.yaml；干净仓库退回 example。

    这条很重要：`config.yaml` 不入库，CI/新克隆里不存在。没有回退时，
    `archivectl --verify` / `backup --check` / `config_guard` 在干净仓库会直接
    FileNotFoundError，门禁"红"却不是用例失败。
    """
    from core.orchestrator import load_config
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tmp = tempfile.mkdtemp(prefix="stab_cfg_")
    cwd0 = os.getcwd()
    env0 = os.environ.pop("AGENT_CORE_CONFIG", None)
    try:
        import shutil as _sh
        _sh.copy(os.path.join(root, "config.example.yaml"), os.path.join(tmp, "config.example.yaml"))
        os.chdir(tmp)
        cfg = load_config()                      # 没有 config.yaml → example
        assert cfg.get("harnesses"), "回退 example 失败"
        custom = os.path.join(tmp, "custom.yaml")
        with open(custom, "w", encoding="utf-8") as f:
            f.write("marker: custom\nharnesses: {}\n")
        os.environ["AGENT_CORE_CONFIG"] = custom
        assert load_config()["marker"] == "custom", "环境变量覆盖失败"
        assert load_config(custom)["marker"] == "custom"
        print("✅ 配置来源：AGENT_CORE_CONFIG 覆盖生效；无 config.yaml 时回退 example")
    finally:
        os.chdir(cwd0)
        os.environ.pop("AGENT_CORE_CONFIG", None)
        if env0 is not None:
            os.environ["AGENT_CORE_CONFIG"] = env0
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    case_single_subtask_billing()
    case_config_source()
    await case_backup_queue()
    case_deliverable_path_resolution()
    case_memory_lifecycle()
    await case_main_no_secondary_error()
    await case_router_planner_use_gate()
    await case_call_direct_limits()
    print("\n✅ Runtime 稳定性用例全部通过")


asyncio.run(main())
