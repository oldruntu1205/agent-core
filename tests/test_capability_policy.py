"""统一能力与权限策略（P1-01）：python tests/test_capability_policy.py

覆盖：
  1. 能力推导：cli / acp / http_openai / 未知类型（空集 = fail-closed）
  2. 负向约束（只读角色）是一等公民
  3. 选不出胜任执行器 → CAPABILITY_UNAVAILABLE，**不硬派**、不启动 Worker
  4. 实际执行器身份写入 Result、审计报告与成本账本
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.capability import (CapabilityError, CapabilityPolicy,   # noqa: E402
                             adapter_caps)
from core.models import Result, Task                              # noqa: E402
from core.team import TeamRunner                                  # noqa: E402


class A:
    def __init__(self, name, cfg):
        self.name, self.cfg = name, cfg


def case_adapter_caps():
    assert adapter_caps(A("cli", {"type": "cli"})) == {"read", "write", "exec"}
    acp = adapter_caps(A("acp", {"type": "acp",
                                 "permission": {"allow_kinds": ["read", "search"]}}))
    assert acp == {"read", "search"}, acp
    # R2-P1-01 B3：有 edit 但 write_roots 为空 → **不算**写能力
    acp_write = adapter_caps(A("acp", {"type": "acp",
                                       "permission": {"allow_kinds": ["read", "edit"]}}))
    assert "write" not in acp_write and "exec" not in acp_write, acp_write
    acp_write2 = adapter_caps(A("acp", {"type": "acp",
                                        "permission": {"allow_kinds": ["read", "edit"],
                                                       "write_roots": ["/tmp/ok"]}}))
    assert "write" in acp_write2 and "exec" not in acp_write2
    assert adapter_caps(A("http", {"type": "http_openai"})) == {"text"}
    assert adapter_caps(A("mystery", {"type": "weird"})) == set(), "未知类型必须无能力"
    print("✅ 能力推导：cli/acp/http/未知类型 与真实权限一致（未知 = 空集）")


def case_meets_negative():
    adapters = {"cli": A("cli", {"type": "cli"}),
                "ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}}),
                "http": A("http", {"type": "http_openai"})}
    caps = CapabilityPolicy(adapters, workers={"audit": ["ro"], "text": ["http"]})
    assert caps.meets("cli", {"exec": False, "write": False}) is False
    assert caps.meets("ro", {"exec": False, "write": False}) is True
    assert caps.meets("http", {"exec": False, "write": False}) is True
    assert caps.meets("http", {"write": True}) is False
    assert caps.meets("nope", {}) is False, "不在职的执行器一律不满足"
    print("✅ 负向约束：只读角色不会落到能写/能跑的执行器上")


def case_select_unavailable():
    adapters = {"http": A("http", {"type": "http_openai"})}
    caps = CapabilityPolicy(adapters, workers={"code": ["http"]})
    try:
        caps.select("code", needs_write=True)
    except CapabilityError as e:
        assert e.code == "CAPABILITY_UNAVAILABLE", e
        assert "write" in str(e), e
    else:
        raise AssertionError("需要写文件但只有纯文本执行器时必须拒绝")
    # 不需要写时可以选它
    assert caps.select("code")[0] == "http"
    print("✅ 选不出胜任执行器 → CAPABILITY_UNAVAILABLE（不再硬派给不具备能力的执行器）")


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class Orch:
    def __init__(self, plan, adapters):
        self.vault = FakeVault()
        self.adapters = adapters
        self.plan = plan
        self.seen = []
        self.router = type("R", (), {"cfg": {"default": "http"}})()

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.prompt))
        if task.harness == "http" and task.purpose == "team_plan":
            return Result(task.id, "http", True, json.dumps(self.plan, ensure_ascii=False), 0.0,
                          cost=0.001)
        if task.purpose == "team_audit":
            return Result(task.id, task.harness, True,
                          json.dumps({"verdict": "pass",
                                      "checklist": [{"item": "x", "status": "pass",
                                                     "evidence": "ok"}],
                                      "findings": []}, ensure_ascii=False), 0.0, cost=0.001)
        return Result(task.id, task.harness, True, "产出", 0.0, cost=0.001)


async def case_dispatch_blocks_before_worker():
    base = tempfile.mkdtemp(prefix="cap_")
    try:
        plan = {"subtasks": [{"id": "t1", "role": "office",
                              "prompt": "把周报保存为 weekly.md", "deps": []}],
                "acceptance": ["weekly.md 文件存在"], "deliverable": "周报"}
        adapters = {"http": A("http", {"type": "http_openai"}),
                    "ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}})}
        orch = Orch(plan, adapters)
        runner = TeamRunner(orch, {"commander": "http", "auditor": "ro",
                                   "workers": {"office": ["http"]},
                                   "deliverables_dir": base})
        try:
            await runner.run("写周报", run_id="cap-block")
        except CapabilityError as e:
            assert e.code == "CAPABILITY_UNAVAILABLE", e
        else:
            raise AssertionError("需要写文件但没有可写执行器时必须失败")
        # 只发生了规划调用（1 次），没有任何 worker 产出调用，也没有交付物目录
        assert len(orch.seen) == 1, f"不该有额外模型调用: {orch.seen}"
        assert not os.path.isdir(os.path.join(base, "cap-block")), "失败时不该落盘交付物"
        assert all(h == "http" for h, _ in orch.seen), f"不该派给只读执行器: {orch.seen}"
        print("✅ 能力不足：CAPABILITY_UNAVAILABLE，在启动 Worker 前失败、不落盘")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_executor_identity_recorded():
    base = tempfile.mkdtemp(prefix="cap_id_")
    try:
        plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写文案", "deps": []}],
                "acceptance": ["x"], "deliverable": "文案"}
        adapters = {"http": A("http", {"type": "http_openai"}),
                    "ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}}),
                    "cli": A("cli", {"type": "cli"})}
        orch = Orch(plan, adapters)
        runner = TeamRunner(orch, {"commander": "http", "auditor": "ro",
                                   "workers": {"text": ["cli"]},
                                   "deliverables_dir": base})
        run = await runner.run("写文案", run_id="cap-identity")
        t = list(run.tasks.values())[0]
        assert t.harness == "cli" and t.result.harness == "cli", (t.harness, t.result.harness)
        a = run.audit or {}
        assert a.get("harness") == "ro", a.get("harness")
        by = run.cost_by_harness()
        assert "cli" in by and "ro" in by and "http" in by, by
        report = run.to_markdown()
        assert "cli" in report and "ro" in report
        print(f"✅ 执行器身份：Result/审计/成本账本/报告 一致（{by}）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_omitted_flags_dont_bypass():
    """Q1（L1 第二轮）：needs_exec/needs_write **缺省或漏标**不能绕过能力约束。

    规划模型漏标时，系统用确定性兜底补上（文本线索 → 需要写文件/需要执行），
    再按能力选人；选不出来仍然 CAPABILITY_UNAVAILABLE。
    """
    from core.team import acceptance_needs_exec, text_needs_write
    assert text_needs_write("把周报保存为 weekly.md", "") is True
    assert text_needs_write("写一段说明", "") is False
    assert acceptance_needs_exec(["测试通过"]) is True
    assert acceptance_needs_exec(["正文不超过 40 字"]) is False

    base = tempfile.mkdtemp(prefix="cap_omit_")
    try:
        # 计划里**没有**声明 needs_write，但 prompt 明确要落文件；office 岗只有纯文本执行器
        plan = {"subtasks": [{"id": "t1", "role": "office",
                              "prompt": "把下面这段保存为 weekly.md 文件", "deps": []}],
                "acceptance": ["weekly.md 文件存在"], "deliverable": "周报"}
        adapters = {"http": A("http", {"type": "http_openai"}),
                    "ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}})}
        orch = Orch(plan, adapters)
        runner = TeamRunner(orch, {"commander": "http", "auditor": "ro",
                                   "workers": {"office": ["http"]},
                                   "deliverables_dir": base})
        try:
            await runner.run("写周报", run_id="cap-omit")
        except CapabilityError as e:
            assert e.code == "CAPABILITY_UNAVAILABLE", e
        else:
            raise AssertionError("漏标 needs_write 也必须被兜底拦下")
        assert not os.path.isdir(os.path.join(base, "cap-omit"))
        print("✅ 漏标不绕过：文本线索兜底补 needs_write → 仍按能力选人 → CAPABILITY_UNAVAILABLE")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def main():
    case_adapter_caps()
    case_meets_negative()
    case_select_unavailable()
    await case_dispatch_blocks_before_worker()
    await case_executor_identity_recorded()
    await case_omitted_flags_dont_bypass()
    print("\n✅ 能力策略用例全部通过")


asyncio.run(main())
