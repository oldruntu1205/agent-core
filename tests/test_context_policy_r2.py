"""R2-P0-01 派生数据跨域收口：python tests/test_context_policy_r2.py

L1 指出的残留：最终交付阶段把 `run.audit` 原样序列化发给 Commander，审计报告里的
私有证据（文件内容、测试日志、内部结果、异常信息）没有走子任务产出那套分级/过滤。

本文件用"全链路捕获"验证：受限消费者收到的每一段 prompt 里，虚构敏感串出现 0 次。
覆盖 A4 的 7 条验收：

  1. 受信任 Auditor 的私有证据 → 受限 Commander
  2. 私有测试日志 → 审计摘要 → 跨域
  3. 私有任务结果 → 异常信息 → 跨域
  4. 私有审计意见 → Rework Prompt → 跨域
  5. Planner 依赖材料 Fallback 时重新验证敏感度
  6. 未知敏感等级默认拒绝跨域
  7. 全程虚构敏感数据（不使用真实凭证）
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import paths as pathsec                                     # noqa: E402
from core.context_policy import (REDACTED, ContextPolicy,              # noqa: E402
                                 SensitivityBlocked, combine)
from core.models import Result, Task                                  # noqa: E402
from core.orchestrator import Orchestrator                            # noqa: E402
from core.team import TeamRunner, TeamTask                                      # noqa: E402

PRIVATE_OUTPUT = "私有产出：客户名单 X9-ALPHA"
TEST_LOG = "私有测试日志：连接串 postgres://x9beta"
ERROR_TEXT = "异常里的私密路径 /private/x9gamma"
AUDIT_EVIDENCE = "审计证据引用：/private/x9delta 第 42 行"
REWORK_SECRET = "私有审计意见：删掉 x9epsilon 文件"
PUBLIC_TEXT = "公开说明：测试命令是 python -m unittest"

TRUSTED = "trusted_h"
RESTRICTED = "restricted_h"
SECRETS = [PRIVATE_OUTPUT, TEST_LOG, ERROR_TEXT, AUDIT_EVIDENCE, REWORK_SECRET]


def policy_for(derived_max="public"):
    return ContextPolicy({"restricted_derived_max": derived_max},
                         legacy_inject={"restricted_harnesses": [RESTRICTED],
                                        "restricted_tags": ["public"]})


class EgressOrch:
    """模拟编排层安全出口：真正执行 check_egress，并记录每一次发送。"""

    def __init__(self, policy, *, plan, work_out, audit_out, work_ok=True,
                 work_error=None, work_level="private", audit_ctx_level=None,
                 audit_fail=False, audit_fail_times=0, audit_levels=None):
        self.policy = policy
        self.plan, self.work_out, self.audit_out = plan, work_out, audit_out
        self.work_ok, self.work_error, self.work_level = work_ok, work_error, work_level
        # 审计自身注入的上下文等级（模拟 trusted auditor 读到了私有记忆）
        self.audit_ctx_level = audit_ctx_level
        self.audit_fail = audit_fail
        self.audit_fail_times = audit_fail_times
        self.audit_calls = 0
        self.audit_levels = audit_levels or []
        self.audit_levels_seen = []
        self.sent = []            # (harness, purpose, prompt, level, allowed)
        self.vault = type("V", (), {"write": staticmethod(self._write)})()
        # TeamRunner 需要看适配器集合来判定能力；用与真实配置一致的假适配器
        self.adapters = {
            TRUSTED: type("A", (), {"name": TRUSTED, "cfg": {"type": "cli"}, "tags": []})(),
            RESTRICTED: type("A", (), {"name": RESTRICTED, "cfg": {"type": "cli"}, "tags": []})(),
        }

    @staticmethod
    async def _write(rel, content, actor="core"):
        return None

    async def _run_one(self, task: Task) -> Result:
        level = combine(task.sensitivity or "public")
        try:
            self.policy.check_egress(task.harness, level, label=task.purpose)
            allowed = True
        except SensitivityBlocked as e:
            self.sent.append((task.harness, task.purpose, task.prompt, level, False))
            return Result(task.id, task.harness, False, "", 0.0,
                          f"SENSITIVITY_BLOCKED: {e}", sensitivity=level)
        self.sent.append((task.harness, task.purpose, task.prompt, level, True))
        if task.purpose == "team_audit":
            self.audit_calls += 1
            idx = min(self.audit_calls - 1, max(len(self.audit_levels) - 1, 0))
            if self.audit_levels:
                self.audit_ctx_level = self.audit_levels[idx]
            self.audit_levels_seen.append(self.audit_ctx_level or level)
        if task.purpose == "team_audit" and (
                self.audit_fail or self.audit_calls <= self.audit_fail_times):
            r = Result(task.id, task.harness, False, "", 0.0,
                       f"audit crashed: {AUDIT_EVIDENCE}", cost=0.001)
            r.context_level = self.audit_ctx_level or level
            return r
        if task.purpose == "team_plan":
            out = json.dumps(self.plan, ensure_ascii=False)
        elif task.purpose == "team_audit":
            out = self.audit_out
        elif task.purpose == "team_deliver":
            out = "最终交付正文"
        else:
            out = self.work_out if self.work_ok else ""
        r = Result(task.id, task.harness, self.work_ok if task.purpose == "team_work" else True,
                   out, 0.0, self.work_error if (task.purpose == "team_work" and not self.work_ok) else None,
                   cost=0.001)
        r.context_level = self.work_level if task.purpose == "team_work" else level
        if task.purpose == "team_audit" and self.audit_ctx_level:
            r.context_level = self.audit_ctx_level
        return r

    def prompts_for(self, harness):
        return [p for h, _purpose, p, _lvl, ok in self.sent if h == harness and ok]


def plan_for(role="code", needs_exec=False):
    return {"subtasks": [{"id": "t1", "role": role, "prompt": "产出交付物",
                          "deps": [], "needs_exec": needs_exec, "needs_write": False}],
            "acceptance": ["产出存在"], "deliverable": "交付物"}


def audit(verdict="pass", evidence="ok", findings=None, item="产出存在"):
    return json.dumps({"verdict": verdict,
                       "checklist": [{"item": item, "status": "pass" if verdict == "pass" else "fail",
                                      "evidence": evidence}],
                       "findings": findings or []}, ensure_ascii=False)


def team_cfg(base, commander, auditor, worker):
    return {"commander": commander, "auditor": auditor,
            "workers": {"code": [worker], "text": [worker]},
            "deliverables_dir": base, "max_subtasks": 3,
            "audit": {"max_rework": 1}}


def count_leaks(texts, secrets=SECRETS):
    return sum(1 for t in texts for s in secrets if s in t)


async def run_team(policy, *, commander, auditor, worker, base, plan=None,
                   work_out=PRIVATE_OUTPUT, work_ok=True, work_error=None,
                   audit_out=None):
    orch = EgressOrch(policy, plan=plan or plan_for(), work_out=work_out,
                      audit_out=audit_out or audit(), work_ok=work_ok,
                      work_error=work_error)
    run = await TeamRunner(orch, team_cfg(base, commander, auditor, worker)).run(
        "目标", run_id="r2-" + os.path.basename(base))
    return orch, run


async def case_private_audit_to_restricted_commander():
    base = tempfile.mkdtemp(prefix="r2_deliver_")
    try:
        # 审计证据里带私有文件内容；Commander 受限 → 交付 prompt 里不得出现
        orch, run = await run_team(policy_for(), commander=RESTRICTED, auditor=TRUSTED,
                                   worker=TRUSTED, base=base,
                                   audit_out=audit(evidence=AUDIT_EVIDENCE))
        prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                   if h == RESTRICTED and purpose == "team_deliver" and ok]
        assert prompts, "受限 Commander 应至少收到交付请求（内容被脱敏）"
        leaks = count_leaks(prompts)
        assert leaks == 0, f"受限 Commander 收到了私有证据（{leaks} 处）"
        assert all(REDACTED in p for p in prompts), "脱敏应留下明确标记而不是静默消失"
        assert run.final, "仍应产出交付正文"
        print(f"✅ A4-1 私有审计证据不泄露给受限 Commander（泄露 {leaks} 次，含 REDACTED 标记）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_private_test_log():
    base = tempfile.mkdtemp(prefix="r2_log_")
    try:
        # 需要实证的任务：复核日志里带私有内容；受限 Commander 不得看到
        orch, run = await run_team(policy_for(), commander=RESTRICTED, auditor=TRUSTED,
                                   worker=TRUSTED, base=base,
                                   plan=plan_for(needs_exec=True),
                                   audit_out=audit(evidence="测试通过，见日志"))
        # 手工把一条带私有内容的复核记录挂到任务上（模拟真实 unittest 输出）
        t = list(run.tasks.values())[0]
        t.verify = [{"cmd": "python -m unittest", "exit": 0, "ok": True,
                     "tests_run": 1, "tests_failed": 0, "tail": TEST_LOG}]
        run.audit = await TeamRunner(orch, team_cfg(base, RESTRICTED, TRUSTED, TRUSTED))._audit(run)
        from core.team import _fmt_verify
        txt = _fmt_verify(run.tasks, policy=orch.policy, consumer=RESTRICTED)
        assert TEST_LOG not in txt, "私有测试日志经复核摘要泄露"
        assert REDACTED in txt
        print("✅ A4-2 私有测试日志不会经审计摘要跨域泄露")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_private_error():
    base = tempfile.mkdtemp(prefix="r2_err_")
    try:
        orch, run = await run_team(policy_for(), commander=RESTRICTED, auditor=TRUSTED,
                                   worker=TRUSTED, base=base, work_ok=False,
                                   work_error=ERROR_TEXT,
                                   audit_out=audit(verdict="reject", evidence="失败",
                                                   findings=[{"severity": "major",
                                                              "problem": "执行失败",
                                                              "fix": "重试"}]))
        from core.team import _fmt_parts
        t = list(run.tasks.values())[0]
        txt = _fmt_parts({"t1": t}, policy=orch.policy, consumer=RESTRICTED)
        assert ERROR_TEXT not in txt, "私有异常信息跨域泄露"
        assert REDACTED in txt
        print("✅ A4-3 私有任务结果不会通过异常信息跨域泄露")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_private_rework_feedback():
    base = tempfile.mkdtemp(prefix="r2_rework_")
    try:
        # 审计 reject，findings 里带私有内容；worker 受限 → 打回 prompt 必须脱敏
        reject = audit(verdict="reject", evidence="不合格",
                       findings=[{"severity": "major", "problem": REWORK_SECRET,
                                  "fix": "按意见修改"}])
        orch, run = await run_team(policy_for(), commander=TRUSTED, auditor=TRUSTED,
                                   worker=RESTRICTED, base=base,
                                   work_out=PRIVATE_OUTPUT, audit_out=reject)
        work_prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                        if h == RESTRICTED and purpose == "team_work" and ok]
        assert len(work_prompts) >= 2, f"应发生一次打回重派，实际 {len(work_prompts)} 次"
        leaks = count_leaks(work_prompts)
        assert leaks == 0, f"打回 prompt 泄露私有审计意见（{leaks} 处）"
        assert REDACTED in work_prompts[-1], "重做 prompt 应带脱敏标记"
        print(f"✅ A4-4 私有审计意见不会通过 Rework Prompt 跨域泄露（泄露 {leaks} 次）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


class CaptureAdapter:
    def __init__(self, name, ok=True, error="boom", cfg=None):
        self.name, self.ok, self.error = name, ok, error
        self.cfg = cfg or {"type": "cli"}
        self.calls, self.ctxs, self.prompts = 0, [], []

    async def run(self, task, context=""):
        self.calls += 1
        self.ctxs.append(context)
        self.prompts.append(task.prompt)
        return Result(task.id, self.name, self.ok, "ok" if self.ok else "", 0.0,
                      None if self.ok else self.error)


def make_orchestrator(tmp, *, default=TRUSTED, restricted=(RESTRICTED,)):
    cfg = {"vault": {"mode": "fs", "path": tmp, "context_budget": 4000, "facts_top_k": 4,
                     "inject": {"restricted_harnesses": list(restricted),
                                "restricted_tags": ["public"]}},
           "context_policy": {"restricted_derived_max": "public"},
           "harnesses": {TRUSTED: {"type": "cli", "enabled": True, "cmd": ["x"]},
                         RESTRICTED: {"type": "cli", "enabled": True, "cmd": ["x"]}},
           "router": {"default": default, "llm_fallback": False},
           "usage": {"ledger": os.path.join(tmp, "usage.jsonl")}}
    o = Orchestrator(cfg)
    a, b = CaptureAdapter(TRUSTED), CaptureAdapter(RESTRICTED)
    o.adapters = {TRUSTED: a, RESTRICTED: b}
    o.router.adapters = o.adapters
    o.limits = {TRUSTED: asyncio.Semaphore(1), RESTRICTED: asyncio.Semaphore(1)}
    return o, a, b


async def case_fallback_revalidates():
    tmp = tempfile.mkdtemp(prefix="r2_fb_")
    try:
        o, a, b = make_orchestrator(tmp, default=RESTRICTED)
        a.ok = False                       # 主执行器失败 → 会尝试回退到 default（受限）
        task = Task(prompt="私有任务", harness=TRUSTED, sensitivity="private")
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is False
        assert "SENSITIVITY_BLOCKED" in (r.error or ""), r.error
        assert b.calls == 0, "回退到受限执行器前必须重新校验敏感度（不得发送）"
        assert a.calls == 2, f"主执行器应正常重试 1 次，实际 {a.calls}"
        assert PRIVATE_OUTPUT not in (b.prompts[0] if b.prompts else "")
        print("✅ A4-5 Planner/执行 Fallback 时重新校验敏感度：私有任务不回退到受限执行器")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_unknown_level_denied():
    tmp = tempfile.mkdtemp(prefix="r2_unknown_")
    try:
        o, a, b = make_orchestrator(tmp)
        # 未知等级 → 按最高级（secret）；受限执行器必须拒绝
        task = Task(prompt="未知等级任务", harness=RESTRICTED, sensitivity="mystery-level")
        r = await o._execute(task, o._job(task, "test"))
        assert r.ok is False and "SENSITIVITY_BLOCKED" in (r.error or ""), r.error
        assert b.calls == 0, "未知等级不得发送给受限执行器"
        # 受信执行器允许（同域），但结果被标记为最高级
        task2 = Task(prompt="未知等级任务", harness=TRUSTED, sensitivity="mystery-level")
        r2 = await o._execute(task2, o._job(task2, "test"))
        assert r2.ok is True and r2.sensitivity == "secret", (r2.ok, r2.sensitivity)
        print("✅ A4-6 未知敏感等级默认按 secret 处理：受限执行器拒绝，受信执行器标记为最高级")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_planner_dep_level():
    """Planner 依赖材料：定级要跟随过滤后的实际内容（不是原始输入）。"""
    tmp = tempfile.mkdtemp(prefix="r2_plan_")
    try:
        pol = policy_for(derived_max="internal")
        orch = EgressOrch(pol, plan=plan_for(), work_out=PRIVATE_OUTPUT,
                          audit_out=audit())

        class R:
            cfg = {"default": TRUSTED}

            async def pick(self, task):
                return TRUSTED
        orch.router = R()
        orch.adapters = {TRUSTED: object(), RESTRICTED: object()}
        orch.policy = pol
        from core.planner import Plan, Planner, SubTask
        planner = Planner(orch)
        dep = SubTask("t1", "产出")
        dep.status = "done"
        dep.harness = TRUSTED
        dep.result = Result("t1", TRUSTED, True, PRIVATE_OUTPUT, 0.0, context_level="private")
        s = SubTask("t2", "汇总", deps=["t1"])
        plan = Plan("目标", {"t1": dep, "t2": s})
        _, lvl_restricted = planner._with_deps(s, plan, RESTRICTED)
        _, lvl_trusted = planner._with_deps(s, plan, TRUSTED)
        assert lvl_trusted == "private", lvl_trusted
        assert lvl_restricted == "public", lvl_restricted
        print("✅ Planner 依赖材料按「过滤后内容」定级：受信 private / 受限 public")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



async def case_model_declared_level_ignored():
    """L1 待确认风险：模型在审计 JSON 里自报 level=public，不得让私有证据绕过过滤。

    等级必须由可信代码根据材料产出计算；模型字段被显式丢弃。
    """
    base = tempfile.mkdtemp(prefix="r2_lvl_")
    try:
        spoof = json.dumps({"verdict": "pass", "level": "public",
                            "checklist": [{"item": "产出存在", "status": "pass",
                                           "evidence": AUDIT_EVIDENCE}],
                            "findings": []}, ensure_ascii=False)
        orch, run = await run_team(policy_for(), commander=RESTRICTED, auditor=TRUSTED,
                                   worker=TRUSTED, base=base, audit_out=spoof)
        assert (run.audit or {}).get("level") != "public", \
            f"审计等级必须由代码计算，不能被模型声明覆盖: {run.audit.get('level')}"
        prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                   if h == RESTRICTED and purpose == "team_deliver" and ok]
        leaks = count_leaks(prompts)
        assert leaks == 0, f"模型自报 public 导致私有证据泄露（{leaks} 处）"
        assert REDACTED in prompts[0]
        print("✅ L1 待确认风险：模型自报 level 被丢弃，私有审计证据仍被过滤（泄露 0）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_mixed_level_parts():
    """L1 混合等级风险：私有段被脱敏、内部段保留时，等级必须是 internal 而不是 public。"""
    tmp = tempfile.mkdtemp(prefix="ctx_mixed_")
    try:
        from core.team import _render_parts

        def mk(tid, level, text):
            t = TeamTask(tid, "text", f"任务 {tid}")
            t.status = "done"
            t.harness = TRUSTED
            t.result = Result(tid, TRUSTED, True, text, 0.0, context_level=level)
            return t

        tasks = {"t1": mk("t1", "private", "私有正文 X9-MIXED"),
                 "t2": mk("t2", "internal", "内部正文 keep-me")}
        # 消费方只允许 public → 两段都应被替换，等级 public
        pol_pub = policy_for(derived_max="public")
        text_pub, lvl_pub = _render_parts(tasks, policy=pol_pub, consumer=RESTRICTED)
        assert "keep-me" not in text_pub and "X9-MIXED" not in text_pub, text_pub
        assert lvl_pub == "public", lvl_pub
        # 消费方允许 internal → 内部段保留，等级必须 internal（不能按 public 算）
        pol_int = policy_for(derived_max="internal")
        text_int, lvl_int = _render_parts(tasks, policy=pol_int, consumer=RESTRICTED)
        assert "keep-me" in text_int and "X9-MIXED" not in text_int, text_int
        assert lvl_int == "internal", f"保留的 internal 段被算成 {lvl_int}（混合等级被低估）"
        print("✅ L1 混合等级：私有段脱敏 + 内部段保留 → 等级 internal（不低估、不泄露）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_audit_own_context_level():
    """L1 反例：worker 产出 public，但审计自身注入了 private 记忆 → 审计等级必须取最高。"""
    base = tempfile.mkdtemp(prefix="r2_audctx_")
    try:
        pol = policy_for(derived_max="internal")
        orch = EgressOrch(pol, plan=plan_for(), work_out="公开产出",
                          audit_out=audit(evidence=AUDIT_EVIDENCE),
                          work_level="public", audit_ctx_level="private")
        run = await TeamRunner(orch, team_cfg(base, RESTRICTED, TRUSTED, TRUSTED)).run(
            "目标", run_id="r2-audctx")
        assert (run.audit or {}).get("level") == "private", run.audit.get("level")
        prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                   if h == RESTRICTED and purpose == "team_deliver" and ok]
        assert prompts, "应至少有一次交付请求"
        assert all(AUDIT_EVIDENCE not in p for p in prompts), "审计自身私有上下文被外发"
        print("✅ L1 反例：审计自身 context_level=private 被并入审计等级，受限 Commander 收不到")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_historical_verify_levels():
    """L1 反例：历史复核日志按**记录时**的等级过滤，不随当前结果重定级。"""
    tmp = tempfile.mkdtemp(prefix="r2_hist_")
    try:
        from core.team import _render_verify
        pol = policy_for(derived_max="internal")
        t = TeamTask("t1", "text", "任务")
        t.status = "done"
        t.harness = TRUSTED
        t.result = Result("t1", TRUSTED, True, "当前产出是公开的", 0.0, context_level="public")
        t.verify = [
            {"cmd": "test", "exit": 0, "ok": True, "state": "passed", "round": 0,
             "level": "private", "tail": TEST_LOG},
            {"cmd": "test", "exit": 0, "ok": True, "state": "passed", "round": 1,
             "level": "public", "tail": "公开日志"},
            {"cmd": "old", "exit": 0, "ok": True, "state": "passed", "round": 1,
             "tail": "缺等级的旧记录 " + ERROR_TEXT},
        ]
        text, level = _render_verify({"t1": t}, policy=pol, consumer=RESTRICTED)
        assert TEST_LOG not in text, "历史 private 日志被按当前的 public 重定级后外发"
        assert ERROR_TEXT not in text, "缺等级的旧记录必须保守处理（secret）"
        assert "公开日志" in text
        print("✅ L1 反例：历史复核日志逐条按记录等级过滤，缺失等级按 secret 保守处理")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_audit_failure_path_level():
    """L1 反例：审计两次都失败时，其私有错误文本也不得外发（等级仍按累计值）。"""
    base = tempfile.mkdtemp(prefix="r2_audfail_")
    try:
        pol = policy_for(derived_max="internal")
        orch = EgressOrch(pol, plan=plan_for(), work_out="公开产出",
                          audit_out=audit(), work_level="public",
                          audit_ctx_level="private", audit_fail=True)
        run = await TeamRunner(orch, team_cfg(base, RESTRICTED, TRUSTED, TRUSTED)).run(
            "目标", run_id="r2-audfail")
        assert (run.audit or {}).get("audit_failed") is True
        assert (run.audit or {}).get("level") == "private", run.audit.get("level")
        prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                   if h == RESTRICTED and purpose == "team_deliver" and ok]
        assert prompts and AUDIT_EVIDENCE not in prompts[0], "审计失败错误文本被外发"
        print("✅ L1 反例：审计失败路径累计等级（private），私有错误文本不外发")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_audit_retry_level():
    """L1 新增要求：首次审计失败（private）→ 重试成功（public），等级必须仍为 private。"""
    base = tempfile.mkdtemp(prefix="r2_audretry_")
    try:
        pol = policy_for(derived_max="internal")
        orch = EgressOrch(pol, plan=plan_for(), work_out="公开产出",
                          audit_out=audit(evidence=AUDIT_EVIDENCE),
                          work_level="public", audit_ctx_level="private",
                          audit_fail_times=1, audit_levels=["private", "public"])
        run = await TeamRunner(orch, team_cfg(base, RESTRICTED, TRUSTED, TRUSTED)).run(
            "目标", run_id="r2-audretry")
        assert orch.audit_calls == 2, orch.audit_calls
        # 两次审计的真实等级序列必须是 private → public（否则用例无法区分"是否累计"）
        assert orch.audit_levels_seen == ["private", "public"], orch.audit_levels_seen
        assert (run.audit or {}).get("level") == "private", run.audit.get("level")
        # 变异敏感性：_audit_level() 的下限是 internal，所以丢弃首败等级会得到 internal；
        # 实际结果必须是 private —— 二者不同即证明该断言能检出"只看最后一次"的实现
        from core.context_policy import combine
        without_history = combine("internal", "public")
        assert without_history == "internal", without_history
        assert run.audit.get("level") != without_history, \
            "用例必须能区分「累计首败等级」与「只看最后一次」"
        prompts = [p for h, purpose, p, _lvl, ok in orch.sent
                   if h == RESTRICTED and purpose == "team_deliver" and ok]
        assert prompts
        assert all(AUDIT_EVIDENCE not in p for p in prompts), "重试成功后私有证据被外发"
        print("✅ L1 要求：首败 private + 重试 public → 等级仍取 private，全部交付提示均无泄露")
    finally:
        shutil.rmtree(base, ignore_errors=True)

async def main():
    await case_private_audit_to_restricted_commander()
    await case_private_test_log()
    await case_private_error()
    await case_private_rework_feedback()
    await case_fallback_revalidates()
    await case_unknown_level_denied()
    await case_planner_dep_level()
    await case_model_declared_level_ignored()
    await case_mixed_level_parts()
    await case_audit_own_context_level()
    await case_historical_verify_levels()
    await case_audit_failure_path_level()
    await case_audit_retry_level()
    print("\n✅ R2-P0-01 派生数据跨域收口用例全部通过（泄露 0）")


if __name__ == "__main__":
    import sys as _sys
    _names = _sys.argv[1:]
    if _names:
        async def _only():
            for _n in _names:
                await globals()[_n]()
        asyncio.run(_only())
    else:
        asyncio.run(main())
