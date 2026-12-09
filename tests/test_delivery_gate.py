"""确定性交付闸门与状态拆分（P1-04 / P1-05）：python tests/test_delivery_gate.py

覆盖：
  1. Worker 成功 + 测试失败 + 审计员返回 PASS → 系统必须拒绝（AI 不能覆盖退出码）
  2. 需要实证但没有测试证据 → 不得标记为已验证
  3. 审计 reject → 状态 review_required（允许带缺陷交付，但不算通过验收）
  4. 产物落盘失败 → artifact_state=failed + review_required
  5. 复核记录区分"退出码 / 实际用例数 / 报告尾部"
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.console import ConsoleAPI                     # noqa: E402
from core.models import Result, Task                    # noqa: E402
from core.team import TeamRunner                        # noqa: E402

DELIV = tempfile.mkdtemp(prefix="gate_deliv_")


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class FakeAdapter:
    def __init__(self, name, cfg=None):
        self.name, self.cfg = name, cfg or {"type": "cli"}


class FakeOrch:
    def __init__(self, plan, audit_fn, work=None):
        self.vault = FakeVault()
        self.adapters = {
            "cmd": FakeAdapter("cmd"),
            "slow": FakeAdapter("slow", {"type": "cli", "workdir": work or tempfile.gettempdir()}),
            "aud": FakeAdapter("aud", {"type": "acp", "permission": {"allow_kinds": ["read"]}}),
            "text": FakeAdapter("text", {"type": "http_openai"}),
        }
        self.plan, self.audit_fn = plan, audit_fn
        self.seen = []
        self.router = type("R", (), {"cfg": {"default": "cmd"}})()

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.purpose))
        if task.harness == "cmd":
            out = json.dumps(self.plan, ensure_ascii=False)
        elif task.harness == "aud":
            out = self.audit_fn()
        else:
            out = "我写好了，测试都通过（模型自述）"
        return Result(task.id, task.harness, True, out, 0.0, cost=0.001)


TEAM = {"commander": "cmd", "auditor": "aud",
        "workers": {"code": ["slow"], "text": ["text"]},
        "deliverables_dir": DELIV, "max_subtasks": 3, "audit": {"max_rework": 0}}


def pass_audit():
    return json.dumps({"verdict": "pass",
                       "checklist": [{"item": "测试通过", "status": "pass",
                                      "evidence": "模型说通过了"}],
                       "findings": []}, ensure_ascii=False)


def reject_audit():
    return json.dumps({"verdict": "reject",
                       "checklist": [{"item": "测试通过", "status": "fail",
                                      "evidence": "工人自述"}] ,
                       "findings": [{"severity": "major", "problem": "没有运行证据",
                                     "fix": "补测试"}],
                       }, ensure_ascii=False)


def plan_exec(acceptance="测试通过"):
    return {"subtasks": [{"id": "t1", "role": "code", "prompt": "写 calc.py 并跑测试",
                          "deps": [], "needs_exec": True}],
            "acceptance": [acceptance], "deliverable": "calc.py"}


def make_workdir(failing=True):
    d = tempfile.mkdtemp(prefix="gate_work_")
    body = ("import unittest\n\nclass T(unittest.TestCase):\n"
            f"    def test_x(self):\n        self.assertEqual(1, {2 if failing else 1})\n")
    with open(os.path.join(d, "test_calc.py"), "w", encoding="utf-8") as f:
        f.write(body)
    return d


async def case_test_failure_overrides_auditor_pass():
    work = make_workdir(failing=True)
    try:
        orch = FakeOrch(plan_exec(), pass_audit, work=work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="gate-fail")
        t = list(run.tasks.values())[0]
        assert t.verify, "系统没有执行外部复核"
        v = t.verify[0]
        assert v["exit"] not in (0, None) and v["ok"] is False, v
        assert v["tests_run"] == 1 and v["tests_failed"] == 1, v
        assert v.get("tail"), "缺少测试报告尾部"
        a = run.audit or {}
        assert a.get("verdict") == "reject", f"审计 PASS 不能覆盖测试失败: {a}"
        assert a.get("deterministic_blockers"), a
        assert run.quality_state == "reject", run.quality_state
        assert run.state == "review_required", run.state
        assert any("外部复核失败" in b for b in run.delivery_blockers), run.delivery_blockers
        print(f"✅ Worker 成功 + 测试失败 + 审计 PASS → 系统拒绝"
              f"（exit={v['exit']} tests={v['tests_run']}/{v['tests_failed']}）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_no_evidence_not_verified():
    work = tempfile.mkdtemp(prefix="gate_nowork_")     # 没有测试文件
    try:
        orch = FakeOrch(plan_exec(), pass_audit, work=work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="gate-noev")
        t = list(run.tasks.values())[0]
        assert not t.verify, "不该有复核记录"
        assert (run.audit or {}).get("verdict") == "reject", run.audit
        assert run.state == "review_required", run.state
        assert any("没有产生任何测试证据" in b for b in run.delivery_blockers), run.delivery_blockers
        print("✅ 需要实证但无测试证据 → 不标记已验证（review_required）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_audit_reject_review_required():
    work = make_workdir(failing=False)
    try:
        orch = FakeOrch(plan_exec(), reject_audit, work=work)
        run = await TeamRunner(orch, dict(TEAM)).run("写代码", run_id="gate-reject")
        assert run.quality_state == "reject", run.quality_state
        assert run.artifact_state == "ok", run.artifact_state
        assert run.state == "review_required", run.state
        md = open(os.path.join(run.deliverable_path, "deliverable.md"), encoding="utf-8").read()
        assert "未达标项" in md and "不计为通过验收" in md, md[:400]
        assert "质量验收未通过" in md, "交付报告必须写明未通过原因"
        for b in run.delivery_blockers:
            assert b in md, f"阻断原因没写进交付报告: {b}"
        # 控制台视图也要暴露三个状态
        api = ConsoleAPI(orch, cfg=TEAM)
        api.teams["gate-reject"] = {"id": "gate-reject", "goal": "g", "state": run.state,
                                    "run": run, "error": None, "created": "now"}
        view = api.get_team("gate-reject")
        assert view["quality_state"] == "reject"
        assert view["delivery_state"] == "review_required"
        assert view["delivery_blockers"]
        print("✅ 审计 reject：delivered 不成立 → review_required，交付物明确标注未达标项")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def case_artifact_failure():
    work = make_workdir(failing=False)
    base = tempfile.mkdtemp(prefix="gate_art_")
    try:
        orch = FakeOrch(plan_exec(), pass_audit, work=work)
        runner = TeamRunner(orch, dict(TEAM, deliverables_dir=base))
        blocked = os.path.join(base, "gate-art")
        with open(blocked, "w", encoding="utf-8") as f:   # 同名文件占了目录位置
            f.write("not a dir")
        run = await runner.run("写代码", run_id="gate-art")
        assert run.artifact_state == "failed", run.artifact_state
        assert run.state == "review_required", run.state
        assert any("产物持久化失败" in b for b in run.delivery_blockers), run.delivery_blockers
        print("✅ 产物落盘失败 → artifact_state=failed + review_required（不呈现为成功交付）")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(base, ignore_errors=True)


async def main():
    await case_test_failure_overrides_auditor_pass()
    await case_no_evidence_not_verified()
    await case_audit_reject_review_required()
    await case_artifact_failure()
    shutil.rmtree(DELIV, ignore_errors=True)
    print("\n✅ 交付闸门用例全部通过（测试失败后仍判通过 = 0）")


asyncio.run(main())
