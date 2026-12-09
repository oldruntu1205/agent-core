"""统一 PlanValidator（P1-03）：python tests/test_plan_validator.py

覆盖：Schema / 数量上限 / ID 唯一与格式 / 依赖存在 / 自依赖 / 环 / needs_exec·needs_write /
角色约束；以及"非法 DAG 必须在任何 Worker 启动前被拒绝，不进入 900 秒空等"。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.models import Result, Task                                 # noqa: E402
from core.plan_validator import PlanValidationError, validate_plan    # noqa: E402
from core.planner import PlanError, parse_plan                        # noqa: E402
from core.team import TeamError, TeamRunner                           # noqa: E402


def expect_invalid(data, contains="", **kw):
    try:
        validate_plan(data, **kw)
    except PlanValidationError as e:
        assert contains in str(e), f"错误信息应包含 {contains!r}，实际 {e}"
        return
    raise AssertionError(f"应拒绝该计划: {data}")


def case_schema_and_limits():
    expect_invalid(None, "必须是对象")
    expect_invalid({}, "subtasks 为空")
    expect_invalid({"subtasks": []}, "subtasks 为空")
    expect_invalid({"subtasks": "x"}, "subtasks 为空")
    expect_invalid({"subtasks": [1]}, "不是对象")
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "  "}]}, "prompt 为空")
    expect_invalid({"subtasks": [{"id": f"t{i+1}", "prompt": "p"} for i in range(5)]},
                   "子任务过多", max_n=3)
    expect_invalid({"subtasks": [{"id": f"t{i+1}", "prompt": "p"} for i in range(40)]},
                   "子任务过多", max_n=100)          # 硬上限 32
    print("✅ Schema / 数量上限：非对象、空任务、坏 prompt、超 max_n 均被拒（含硬上限 32）")


def case_ids_and_deps():
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "p"}, {"id": "t1", "prompt": "q"}]},
                   "重复 id")
    expect_invalid({"subtasks": [{"id": "../x", "prompt": "p"}]}, "路径分隔符")
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "p", "deps": ["t9"]}]},
                   "依赖不存在的")
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "p", "deps": ["t1"]}]}, "依赖自身")
    expect_invalid({"subtasks": [{"id": "a", "prompt": "p", "deps": ["b"]},
                                 {"id": "b", "prompt": "q", "deps": ["a"]}]}, "环")
    expect_invalid({"subtasks": [{"id": "a", "prompt": "p", "deps": ["../../x"]}]},
                   "路径分隔符")
    print("✅ ID / 依赖：重复、越界 ID、缺失依赖、自依赖、环 全部拒绝")


def case_fields_and_roles():
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "p", "needs_exec": "maybe"}]},
                   "无法解释为布尔值")
    expect_invalid({"subtasks": [{"id": "t1", "role": "hacker", "prompt": "p"}]},
                   "不在可用角色里", known_roles={"code", "text"})
    expect_invalid({"subtasks": [{"id": "t1", "prompt": "p"}], "acceptance": []},
                   "缺少验收项", require_acceptance=True)
    norm = validate_plan({"subtasks": [{"id": "t1", "role": "text", "prompt": "写",
                                        "deps": [], "needs_exec": "yes",
                                        "needs_write": "no"},
                                       {"id": "t2", "prompt": "续写", "deps": ["t1"]}],
                          "acceptance": ["a", " ", "b"], "deliverable": "x"},
                         known_roles={"text"})
    assert norm["subtasks"][0]["needs_exec"] is True
    assert norm["subtasks"][0]["needs_write"] is False
    assert norm["subtasks"][1]["id"] == "t2" and norm["subtasks"][1]["deps"] == ["t1"]
    assert norm["acceptance"] == ["a", "b"], norm["acceptance"]
    # 缺 id 由系统生成
    norm2 = validate_plan({"subtasks": [{"prompt": "p1"}, {"prompt": "p2"}]})
    assert [s["id"] for s in norm2["subtasks"]] == ["t1", "t2"], norm2
    print("✅ 字段与角色：布尔值/验收项/角色校验；缺 id 由系统生成；acceptance 去空")


def case_planner_uses_validator():
    cyc = json.dumps({"subtasks": [{"id": "a", "prompt": "p", "deps": ["b"]},
                                   {"id": "b", "prompt": "q", "deps": ["a"]}]})
    try:
        parse_plan("目标", cyc, {"cmd"}, 6)
    except PlanError as e:
        assert "环" in str(e), e
    else:
        raise AssertionError("planner 也必须走统一校验（环应被拒）")
    ok = json.dumps({"subtasks": [{"id": "t1", "prompt": "p", "harness": "cmd"}]})
    plan = parse_plan("目标", ok, {"cmd"}, 6)
    assert list(plan.subtasks) == ["t1"] and plan.subtasks["t1"].harness == "cmd"
    print("✅ planner 与 team 共用 PlanValidator")


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class FakeAdapter:
    def __init__(self, name, cfg=None):
        self.name, self.cfg = name, cfg or {"type": "cli"}


class Orch:
    def __init__(self, plan):
        self.vault = FakeVault()
        self.adapters = {"cmd": FakeAdapter("cmd"), "work": FakeAdapter("work")}
        self.plan, self.seen = plan, []
        self.router = type("R", (), {"cfg": {"default": "cmd"}})()

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.prompt))
        out = self.plan if isinstance(self.plan, str) else json.dumps(self.plan, ensure_ascii=False)
        return Result(task.id, task.harness, True, out if task.harness == "cmd" else "ok",
                      0.0, cost=0.001)


async def case_team_rejects_before_worker():
    base = tempfile.mkdtemp(prefix="pv_")
    try:
        plan = {"subtasks": [{"id": "a", "role": "text", "prompt": "先做", "deps": ["b"]},
                             {"id": "b", "role": "text", "prompt": "后做", "deps": ["a"]}],
                "acceptance": ["x"], "deliverable": "d"}
        orch = Orch(plan)
        runner = TeamRunner(orch, {"commander": "cmd", "auditor": "cmd",
                                   "workers": {"text": ["work"]},
                                   "deliverables_dir": base, "max_subtasks": 3})
        t0 = time.time()
        try:
            await runner.run("环依赖目标", run_id="cycle-case")
        except TeamError as e:
            assert "可用计划" in str(e) or "环" in str(e), e
        else:
            raise AssertionError("环依赖计划必须被拒绝")
        cost_s = time.time() - t0
        assert cost_s < 5, f"非法 DAG 不该进入长等待，实际 {cost_s:.1f}s"
        # 只有规划调用（两次重试），没有 worker
        assert all(h == "cmd" for h, _ in orch.seen), orch.seen
        assert len(orch.seen) == 2, f"应重试规划一次后放弃，实际 {len(orch.seen)} 次调用"
        assert not os.path.isdir(os.path.join(base, "cycle-case")), "非法计划不该落盘"
        print(f"✅ 非法 DAG：{cost_s:.2f}s 内拒绝，Worker 启动次数 0，未落盘")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def main():
    case_schema_and_limits()
    case_ids_and_deps()
    case_fields_and_roles()
    case_planner_uses_validator()
    await case_team_rejects_before_worker()
    print("\n✅ PlanValidator 用例全部通过")


asyncio.run(main())
