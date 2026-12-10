"""R2-P1-04 确定性交付闸门收口：python tests/test_delivery_gate_r2.py

L1 指出的残留：
  - 闸门跳过 `status != done` 的任务（失败/被跳过的必要任务不阻断）；
  - 零测试但退出码 0 被当成有效复核证据；
  - 重做后是否按**当前轮次**证据重算，历史证据是否保留。

验收（D5 八条）：
  1. 必要子任务失败 + Auditor PASS → 仍被阻断
  2. 必要子任务跳过 → 不能完整交付
  3. 零测试执行 → 不能冒充测试通过
  4. 实际执行的必要测试失败 → 阻断
  5. 测试超时 → 阻断
  6. Rework 后按当前轮次证据重算（通过 → 交付；失败 → 阻断）
  7. 历史证据不丢失
  8. 控制台状态与后端验收状态一致
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.console import ConsoleAPI                        # noqa: E402
from core.models import Result, Task                       # noqa: E402
from core.team import (V_FAILED, V_NO_TESTS, V_PASSED,     # noqa: E402
                       V_TIMEOUT, TeamRunner)

DELIV = tempfile.mkdtemp(prefix="r2d_deliv_")


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class FakeAdapter:
    def __init__(self, name, cfg=None):
        self.name, self.cfg = name, cfg or {"type": "cli"}


class FakeOrch:
    def __init__(self, plan, audit_fn, workdir, on_work=None):
        self.vault = FakeVault()
        self.adapters = {
            "cmd": FakeAdapter("cmd"),
            "slow": FakeAdapter("slow", {"type": "cli", "workdir": workdir}),
            "aud": FakeAdapter("aud", {"type": "acp", "permission": {"allow_kinds": ["read"]}}),
        }
        self.plan, self.audit_fn, self.on_work = plan, audit_fn, on_work
        self.seen = []
        self.work_rounds = 0
        self.router = type("R", (), {"cfg": {"default": "cmd"}})()

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.purpose))
        if task.harness == "cmd":
            out = json.dumps(self.plan, ensure_ascii=False)
        elif task.harness == "aud":
            out = self.audit_fn(self)
        else:
            self.work_rounds += 1
            if self.on_work:
                self.on_work(self, self.work_rounds)
            out = "写好了（模型自述）"
        return Result(task.id, task.harness, True, out, 0.0, cost=0.001)


TEAM = {"commander": "cmd", "auditor": "aud",
        "workers": {"code": ["slow"]},
        "deliverables_dir": DELIV, "max_subtasks": 3, "audit": {"max_rework": 1}}


def pass_audit(_orch):
    return json.dumps({"verdict": "pass",
                       "checklist": [{"item": "测试通过", "status": "pass", "evidence": "ok"}],
                       "findings": []}, ensure_ascii=False)


def plan_needs_exec(dep=False):
    if dep:
        return {"subtasks": [
            {"id": "t1", "role": "code", "prompt": "先写代码", "deps": [], "needs_exec": True},
            {"id": "t2", "role": "code", "prompt": "依赖 t1 再验证", "deps": ["t1"],
             "needs_exec": True}],
            "acceptance": ["测试通过"], "deliverable": "代码"}
    return {"subtasks": [{"id": "t1", "role": "code", "prompt": "写代码", "deps": [],
                          "needs_exec": True}],
            "acceptance": ["测试通过"], "deliverable": "代码"}


def write_test(workdir, body):
    with open(os.path.join(workdir, "test_calc.py"), "w", encoding="utf-8") as f:
        f.write(body)


def failing_body():
    return ("import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_x(self):\n        self.assertEqual(1, 2)\n")


def passing_body():
    return ("import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_x(self):\n        self.assertEqual(1, 1)\n")


def empty_body():
    return "import unittest\n\n# 没有任何 TestCase\n"


def slow_body():
    return ("import time, unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_slow(self):\n        time.sleep(5)\n")


def make_workdir(body):
    d = tempfile.mkdtemp(prefix="r2d_work_")
    write_test(d, body)
    return d


async def case_failed_task_blocks():
    work = make_workdir(failing_body())
    try:
        orch = FakeOrch(plan_needs_exec(), pass_audit, work)

        def fail_worker(_o, _n):
            raise AssertionError("unreachable")
        orch.on_work = None
        # 让 worker 执行失败：结果 ok=False
        async def run_one(task):
            if task.harness == "slow":
                return Result(task.id, "slow", False, "", 0.0, "worker crashed", cost=0.001)
            return await FakeOrch._run_one(orch, task)
        orch._run_one = run_one
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-failed")
        assert run.quality_state == "reject", run.quality_state
        assert run.state == "review_required", run.state
        assert any("未完成" in b for b in run.all_blockers()), run.all_blockers()
        print("✅ D5-1 必要子任务失败 + Auditor PASS → 仍被阻断")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_skipped_task_blocks():
    work = make_workdir(passing_body())
    try:
        orch = FakeOrch(plan_needs_exec(dep=True), pass_audit, work)

        async def run_one(task):
            if task.harness == "slow":
                # t1 失败 → t2 会被跳过（依赖未成功）
                return Result(task.id, "slow", False, "", 0.0, "t1 failed", cost=0.001)
            return await FakeOrch._run_one(orch, task)
        orch._run_one = run_one
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-skip")
        skipped = [t.id for t in run.tasks.values() if t.status == "skipped"]
        assert skipped, "前置失败应导致下游被跳过"
        assert any("未完成" in b for b in run.all_blockers()), run.all_blockers()
        assert run.state == "review_required", run.state
        print(f"✅ D5-2 必要子任务被跳过（{skipped}）→ 不能完整交付")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_zero_tests():
    work = make_workdir(empty_body())
    try:
        orch = FakeOrch(plan_needs_exec(), pass_audit, work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-zero")
        t = list(run.tasks.values())[0]
        assert t.verify and t.verify[0]["state"] == V_NO_TESTS, t.verify
        assert t.verify_state() == V_NO_TESTS
        assert any("0 条测试" in b for b in run.all_blockers()), run.all_blockers()
        assert run.state == "review_required"
        print("✅ D5-3 零测试（exit=0）→ NO_TESTS，不能冒充测试通过")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_real_test_failure():
    work = make_workdir(failing_body())
    try:
        orch = FakeOrch(plan_needs_exec(), pass_audit, work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-real-fail")
        t = list(run.tasks.values())[0]
        assert t.verify[0]["state"] == V_FAILED and t.verify[0]["ok"] is False
        assert run.quality_state == "reject"
        print("✅ D5-4 实际执行的必要测试失败 → FAILED 并阻断验收")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_timeout():
    work = make_workdir(slow_body())
    try:
        cfg = dict(TEAM, audit={"max_rework": 0, "verify_timeout": 0.6})
        orch = FakeOrch(plan_needs_exec(), pass_audit, work)
        run = await TeamRunner(orch, cfg).run("写代码", run_id="r2d-timeout")
        t = list(run.tasks.values())[0]
        assert t.verify and t.verify[0]["state"] == V_TIMEOUT, t.verify
        assert any("超时" in b for b in run.all_blockers()), run.all_blockers()
        assert run.state == "review_required"
        print("✅ D5-5 测试超时 → TIMEOUT 并阻断对应验收")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_rework_rounds():
    """D4/D5-6/7：第一轮失败、第二轮通过 → 当前轮次重算；历史失败记录保留但不阻断。"""
    work = make_workdir(failing_body())
    try:
        def on_work(_o, n):
            if n >= 2:                      # 第二轮把测试改成通过
                write_test(work, passing_body())
        orch = FakeOrch(plan_needs_exec(), pass_audit, work, on_work=on_work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-rework")
        t = list(run.tasks.values())[0]
        states = [(v.get("round"), v.get("state")) for v in t.verify]
        assert any(r == 0 and s == V_FAILED for r, s in states), states
        assert any(r == 1 and s == V_PASSED for r, s in states), states
        assert t.verify_state() == V_PASSED, t.verify_state()
        assert len(t.verify) >= 2, "历史失败证据不能被丢弃"
        assert not any("复核失败" in b for b in run.all_blockers()), run.all_blockers()
        print(f"✅ D5-6/7 Rework 按当前轮次重算（历史保留 {states}），旧失败不再阻断")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_rework_current_failure_blocks():
    """反向：第一轮通过、第二轮失败 → 不得沿用旧 PASS。"""
    work = make_workdir(passing_body())
    try:
        def on_work(_o, n):
            if n >= 2:
                write_test(work, failing_body())
        orch = FakeOrch(plan_needs_exec(), pass_audit, work, on_work=on_work)
        # 第一轮审计 reject 触发重做
        def audit_reject_first(o):
            if o.work_rounds <= 1:
                return json.dumps({"verdict": "reject",
                                   "checklist": [{"item": "测试通过", "status": "fail",
                                                  "evidence": "首轮"}],
                                   "findings": [{"severity": "major", "problem": "重做",
                                                 "fix": "再跑"}],
                                   }, ensure_ascii=False)
            return pass_audit(o)
        orch.audit_fn = audit_reject_first
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-rework-fail")
        t = list(run.tasks.values())[0]
        assert t.verify_state() == V_FAILED, t.verify_state()
        assert run.state == "review_required", run.state
        print("✅ D5-6 反向：新轮次失败不得沿用上一轮 PASS")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_console_consistent():
    work = make_workdir(failing_body())
    try:
        orch = FakeOrch(plan_needs_exec(), pass_audit, work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="r2d-console")
        api = ConsoleAPI(orch, cfg=TEAM)
        api.teams["r2d-console"] = {"id": "r2d-console", "goal": "g", "state": run.state,
                                    "run": run, "error": None, "created": "now"}
        view = api.get_team("r2d-console")
        backend = list(run.tasks.values())[0]
        vtask = view["tasks"][0]
        assert vtask["verify_state"] == backend.verify_state(), (vtask, backend.verify_state())
        assert vtask["verify"][0]["state"] == V_FAILED
        assert view["delivery_state"] == run.delivery_state()
        print("✅ D5-8 控制台 verify_state / delivery_state 与后端一致")
    finally:
        shutil.rmtree(work, ignore_errors=True)



async def case_global_exec_requirement_not_required():
    """L1 反例：验收要求实证，但任务未标 needs_exec 且执行器无执行能力。

    旧闸门只看 (needs_exec or can_exec)，会返回 NOT_REQUIRED 而不阻断：
    必须按"验收要求"判定为需要证据，并给出明确阻断原因。
    """
    work = tempfile.mkdtemp(prefix="r2d_global_")
    try:
        class TextOnly:
            name = "text"
            cfg = {"type": "http_openai"}
            tags = []

        orch = FakeOrch(plan_needs_exec(), pass_audit, work)
        orch.adapters["text"] = FakeAdapter("text", {"type": "http_openai"})
        plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写一段说明（不跑命令）",
                              "deps": [], "needs_exec": False}],
                "acceptance": ["测试通过"], "deliverable": "说明"}
        orch.plan = plan

        runner = TeamRunner(orch, {"commander": "cmd", "auditor": "aud",
                                   "workers": {"text": ["text"]},
                                   "deliverables_dir": DELIV, "max_subtasks": 3,
                                   "audit": {"max_rework": 0}})
        run = await runner.run("写说明", run_id="r2d-global-exec")
        t = list(run.tasks.values())[0]
        assert t.can_exec is False, "前置：执行器应无执行能力"
        assert t.verify_state(required=True) in ("not_run", "not_required"), t.verify
        assert any("无执行能力" in b or "没有任何复核证据" in b
                   for b in run.all_blockers()), run.all_blockers()
        assert run.state == "review_required", run.state
        print("✅ L1 反例：验收要求实证但任务无执行能力/无证据 → 阻断（NOT_REQUIRED 不再漏过）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def case_verify_classification():
    """L1 反例：退出码/报告签名不明确时不得判 PASSED。"""
    from types import SimpleNamespace
    from core import team as T
    ok = SimpleNamespace(exit=0, timed_out=False)
    missing = SimpleNamespace(exit=None, timed_out=False)
    assert T.TeamRunner._classify_verify(ok, "all good, nothing to see", None, None) == T.V_NO_TESTS
    assert T.TeamRunner._classify_verify(missing, "Ran 1 test", 1, 0) == T.V_ERROR
    assert T.TeamRunner._classify_verify(ok, "Ran 1 test in 0.01s\n\nOK", 1, 0) == T.V_PASSED
    assert T.TeamRunner._classify_verify(ok, "3 passed in 0.4s", None, None) == T.V_PASSED
    assert T.TeamRunner._classify_verify(ok, "Tests: 5 passed, 5 total", None, None) == T.V_PASSED
    # L1 第三轮反例
    assert T.TeamRunner._classify_verify(ok, "0 passing (1ms)", None, None) == T.V_NO_TESTS
    assert T.TeamRunner._classify_verify(ok, "Tests: 0 total", None, None) == T.V_NO_TESTS
    assert T.TeamRunner._classify_verify(ok, "Ran 1 test\nFAILED (failures=1)", 1, 1) == T.V_FAILED
    assert T.TeamRunner._classify_verify(ok, "3 passed, 1 failed", None, None) == T.V_FAILED
    # L1 第四轮反例：调用方传入 failed=0 不能掩盖文本里的失败证据
    assert T.TeamRunner._classify_verify(ok, "1 passed, 1 failed", 1, 0) == T.V_FAILED
    # 多段 cargo 报告：第一段 ok、第二段 FAILED
    multi = ("test result: ok. 1 passed; 0 failed; 0 ignored\n"
             "test result: FAILED. 0 passed; 1 failed; 0 ignored")
    assert T.TeamRunner._classify_verify(ok, multi, None, None) == T.V_FAILED
    # 前段报错、后段通过（pytest 的 error 计数）
    assert T.TeamRunner._classify_verify(
        ok, "1 error in 0.10s\n1 passed in 0.10s", None, None) == T.V_FAILED
    assert T.TeamRunner._classify_verify(ok, "", 0, 0) == T.V_NO_TESTS
    assert T.TeamRunner._classify_verify(SimpleNamespace(exit=0, timed_out=False),
                                         "Ran 0 tests", 0, 0) == T.V_NO_TESTS
    assert T.TeamRunner._classify_verify(SimpleNamespace(exit=1, timed_out=False),
                                         "FAILED (failures=1)", 1, 1) == T.V_FAILED
    print("✅ L1 反例：普通输出/退出码缺失 → 不通过；仅可信测试报告签名才算 PASSED")

async def main():
    await case_failed_task_blocks()
    await case_skipped_task_blocks()
    await case_zero_tests()
    await case_real_test_failure()
    await case_timeout()
    await case_rework_rounds()
    await case_rework_current_failure_blocks()
    await case_console_consistent()
    await case_global_exec_requirement_not_required()
    case_verify_classification()
    shutil.rmtree(DELIV, ignore_errors=True)
    print("\n✅ R2-P1-04 交付闸门用例全部通过")


asyncio.run(main())
