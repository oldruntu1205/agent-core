"""R2-P1-01 能力与权限贯穿全生命周期：python tests/test_capability_policy_r2.py

L1 指出的残留：CapabilityPolicy 只覆盖 TeamRunner 初次分派，Orchestrator 的自动回退
仍直接跑 default；Task 也没携带执行约束。

验收（B4 七条）：
  1. 写代码任务回退到纯文本模型 → 拒绝（CAPABILITY_UNAVAILABLE）
  2. 只读 Auditor 回退到可写执行器 → 拒绝
  3. ACP 空写入白名单不被识别为有效写能力
  4. 任务字段无法覆盖角色禁止能力
  5. Fallback 不得扩大授权范围
  6. 实际执行器身份在完整调用链一致
  7. 原有合法回退场景继续正常运行
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.capability import (CapabilityError, CapabilityPolicy,   # noqa: E402
                             adapter_caps)
from core.context_policy import ContextPolicy                     # noqa: E402
from core.models import ExecutionConstraints, Result, Task        # noqa: E402
from core.orchestrator import Orchestrator                        # noqa: E402
from core.sandbox import parse_cmd                                # noqa: E402
from core.team import TeamRunner                                  # noqa: E402


class A:
    def __init__(self, name, cfg):
        self.name, self.cfg = name, cfg


class Capture:
    def __init__(self, name, ok=True, error="boom", cfg=None):
        self.name, self.ok, self.error = name, ok, error
        self.cfg = cfg or {"type": "cli"}
        self.calls = 0

    async def run(self, task, context=""):
        self.calls += 1
        return Result(task.id, self.name, self.ok, "ok" if self.ok else "", 0.0,
                      None if self.ok else self.error)


def orch_with(tmp, *, default, harnesses):
    cfg = {"vault": {"mode": "fs", "path": tmp, "context_budget": 2000, "facts_top_k": 2,
                     "inject": {"restricted_harnesses": []}},
           "context_policy": {"mode": "personal"},
           "harnesses": {n: {"type": t, "enabled": True, "cmd": ["x"]} for n, t in harnesses.items()},
           "router": {"default": default, "llm_fallback": False},
           "usage": {"ledger": os.path.join(tmp, "usage.jsonl")}}
    o = Orchestrator(cfg)
    caps = {}
    for n, t in harnesses.items():
        hc = {"type": t, "enabled": True}
        if t == "acp":
            hc["permission"] = {"allow_kinds": ["read"]}
        caps[n] = Capture(n, ok=(n == default), cfg=hc)
    o.adapters = caps
    o.router.adapters = caps
    o.caps = CapabilityPolicy(caps)
    o.router.caps = o.caps
    o.limits = {n: asyncio.Semaphore(1) for n in caps}
    return o, caps


async def case_write_to_text_blocked():
    tmp = tempfile.mkdtemp(prefix="r2b_write_")
    try:
        o, caps = orch_with(tmp, default="textbot",
                            harnesses={"coder": "cli", "textbot": "http_openai"})
        caps["coder"].ok = False
        task = Task(prompt="写代码", harness="coder",
                    constraints=ExecutionConstraints(required_capabilities={"write"}))
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is False, r
        assert "CAPABILITY_UNAVAILABLE" in (r.error or ""), r.error
        assert caps["textbot"].calls == 0, "纯文本模型不该收到写代码任务"
        print("✅ B4-1 写代码任务回退到纯文本模型 → CAPABILITY_UNAVAILABLE，未发送")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_readonly_auditor_fallback():
    """只读审计员不能回退到可写执行器（团队层 + 编排层双重约束）。"""
    adapters = {"cli": A("cli", {"type": "cli"}),
                "ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}})}

    class O:
        def __init__(self):
            self.adapters = adapters
            self.policy = ContextPolicy()

        async def _run_one(self, task):
            raise AssertionError("不应启动 Worker")
    runner = TeamRunner(O(), {"commander": "cli", "auditor": "ghost_ro",
                              "workers": {"text": ["cli"]},
                              "deliverables_dir": tempfile.gettempdir()})
    assert runner.auditor == "ro", runner.auditor
    # 编排层：审计约束 forbidden={write,exec}，回退到 CLI 必须被拒
    tmp = tempfile.mkdtemp(prefix="r2b_aud_")
    try:
        o, caps = orch_with(tmp, default="cli", harnesses={"ro": "acp", "cli": "cli"})
        caps["ro"].ok = False
        task = Task(prompt="审计", harness="ro",
                    constraints=ExecutionConstraints(forbidden_capabilities={"write", "exec"}))
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is False and "CAPABILITY_UNAVAILABLE" in (r.error or ""), r.error
        assert caps["cli"].calls == 0, "只读审计任务被回退到可写执行器"
        print("✅ B4-2 只读审计员回退到可写执行器 → 拒绝（团队层只读回退 + 编排层约束）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_acp_empty_write_roots():
    with_edit_no_roots = A("a", {"type": "acp", "permission": {"allow_kinds": ["read", "edit"]}})
    assert "write" not in adapter_caps(with_edit_no_roots), \
        "空 write_roots 不得被识别为有效写能力"
    ok = A("b", {"type": "acp", "permission": {"allow_kinds": ["read", "edit"],
                                               "write_roots": ["/tmp/x"]}})
    assert "write" in adapter_caps(ok)
    print("✅ B4-3 ACP：有 edit 但 write_roots 为空 → 无写能力；配置写根后才有")


def case_role_negative_not_overridable():
    adapters = {"ro": A("ro", {"type": "acp", "permission": {"allow_kinds": ["read"]}}),
                "cli": A("cli", {"type": "cli"})}
    caps = CapabilityPolicy(adapters, workers={"audit": ["ro"], "code": ["cli"]})
    # 任务字段要求写，但 audit 角色明确禁止写 → 冲突，不得用任务字段覆盖
    try:
        caps.select("audit", needs_write=True)
    except CapabilityError as e:
        assert "禁止写能力" in str(e), e
    else:
        raise AssertionError("角色禁止写时，needs_write 不能覆盖")
    try:
        caps.select("audit", needs_exec=True)
    except CapabilityError as e:
        assert "禁止执行能力" in str(e), e
    else:
        raise AssertionError("角色禁止执行时，needs_exec 不能覆盖")
    # 同样不能通过 ExecutionConstraints 自相矛盾绕过
    try:
        caps.check("cli", ExecutionConstraints(required_capabilities={"write"},
                                               forbidden_capabilities={"write"}))
    except CapabilityError as e:
        assert "自相矛盾" in str(e), e
    else:
        raise AssertionError("约束自相矛盾必须被拒绝")
    print("✅ B4-4 任务字段/约束无法覆盖角色禁止能力（冲突显式报错）")


async def case_fallback_not_expand():
    tmp = tempfile.mkdtemp(prefix="r2b_expand_")
    try:
        o, caps = orch_with(tmp, default="power",
                            harnesses={"power": "cli", "weak": "acp"})
        caps["weak"].ok = False
        # 任务只允许弱执行器：即使它失败，也不得回退到能力更强的 power
        task = Task(prompt="受限任务", harness="weak",
                    constraints=ExecutionConstraints(allowed_harnesses={"weak"}))
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is False and "CAPABILITY_UNAVAILABLE" in (r.error or ""), r.error
        assert caps["power"].calls == 0, "Fallback 扩大了授权范围"
        print("✅ B4-5 Fallback 不得扩大授权范围（allowed_harnesses 之外一律不发）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_identity_consistent():
    tmp = tempfile.mkdtemp(prefix="r2b_id_")
    try:
        o, caps = orch_with(tmp, default="fallback",
                            harnesses={"primary": "cli", "fallback": "cli"})
        caps["primary"].ok = False
        task = Task(prompt="普通任务", harness="primary")
        r = await o._execute(task, o._job(task, "test"))
        j = o.jobs[task.id]
        assert r.ok and r.harness == "fallback", (r.ok, r.harness)
        assert j["harness"] == "fallback", j["harness"]
        run = o.results[task.id]
        assert run.harness == j["harness"] == r.harness
        print("✅ B4-6 实际执行器身份一致（Result / job / results 三处同源）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_legit_fallback_works():
    tmp = tempfile.mkdtemp(prefix="r2b_ok_")
    try:
        o, caps = orch_with(tmp, default="fallback",
                            harnesses={"primary": "cli", "fallback": "cli"})
        caps["primary"].ok = False
        task = Task(prompt="普通任务", harness="primary")
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is True and caps["fallback"].calls == 1
        assert caps["primary"].calls == 2, "主执行器应重试一次后回退"
        print("✅ B4-7 原有合法回退场景正常（无约束时 primary 失败 → fallback 成功）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_enterprise_auditor_refused():
    adapters = {"cli": A("cli", {"type": "cli"}),
                "http": A("http", {"type": "http_openai"})}

    class O:
        def __init__(self):
            self.adapters = adapters
            self.policy = ContextPolicy({"mode": "enterprise",
                                         "harness_trust": {"http": "restricted"}})

        async def _run_one(self, task):
            raise AssertionError("不应启动")
    try:
        TeamRunner(O(), {"commander": "http", "auditor": "cli",
                         "workers": {"text": ["http"]},
                         "deliverables_dir": tempfile.gettempdir()})
    except CapabilityError as e:
        assert "企业模式要求审计员只读" in str(e), e
    else:
        raise AssertionError("企业模式不得用可写执行器当审计员")
    print("✅ B3 企业模式下审计员非只读 → 拒绝启动（不是只记告警）")


def case_sandbox_structured_parse():
    assert parse_cmd(["codex", "exec", "-s", "read-only", "-"])["mode"] == "read-only"
    assert parse_cmd(["codex", "-s", "workspace-write"])["mode"] == "workspace-write"
    assert parse_cmd(["x", "--sandbox=danger-full-access"])["mode"] == "danger-full-access"
    # 子串不算：--skip-git-repo-check 里含 "-s"，但不是沙箱参数
    assert parse_cmd(["codex", "exec", "--skip-git-repo-check", "-"])["mode"] == "unspecified"
    assert parse_cmd(["x", "-s", "weird-mode"])["mode"] == "unknown"
    ro = A("ro", {"type": "cli", "cmd": ["codex", "-s", "read-only"]})
    assert adapter_caps(ro) == {"read"}, adapter_caps(ro)
    print("✅ B3 沙箱参数结构化解析：子串不误判；read-only CLI 不再声明写/执行能力")


async def main():
    await case_write_to_text_blocked()
    await case_readonly_auditor_fallback()
    case_acp_empty_write_roots()
    case_role_negative_not_overridable()
    await case_fallback_not_expand()
    await case_identity_consistent()
    await case_legit_fallback_works()
    case_enterprise_auditor_refused()
    case_sandbox_structured_parse()
    print("\n✅ R2-P1-01 能力与权限收口用例全部通过")


asyncio.run(main())
