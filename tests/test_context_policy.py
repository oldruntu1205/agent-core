"""跨 Harness 数据隔离（P0-01）：python tests/test_context_policy.py

覆盖：
  1. 受限执行器的注入：拿不到用户画像 / 私有 facts / 项目笔记 / 显式笔记
  2. 显式 `sensitivity: public` 的项目笔记可以被显式放行（fail-closed 不等于一刀切）
  3. **执行器回退**：主执行器失败 → 回退到受限执行器时，上下文必须按新信任域**重建**
  4. Planner 的依赖结果、TeamRunner 的审计/交付材料都经过同一份策略过滤
  5. 全程用虚构敏感串；统计泄露次数必须为 0

虚构敏感串：PROFILE_SECRET / FACT_SECRET / PROJECT_SECRET / NOTE_SECRET
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.context_policy import REDACTED, ContextPolicy          # noqa: E402
from core.models import Result, Task                             # noqa: E402
from core.orchestrator import Orchestrator                       # noqa: E402
from core.planner import Planner, Plan, SubTask                  # noqa: E402
from core.team import TeamTask, _fmt_parts, _fmt_verify          # noqa: E402
from core.vault import Vault                                     # noqa: E402

PROFILE_SECRET = "画像机密：称呼=阿杰-内部代号X9"
FACT_SECRET = "事实机密：生产数据库口令在 vault 的 X9 条目"
FACT_PUBLIC = "公开事实：项目根在 H:/MyWork/Agent-core"
PROJECT_SECRET = "项目机密：客户名单 X9 不得外传"
NOTE_SECRET = "笔记机密：并购草案 X9"

TRUSTED = "codex"
RESTRICTED = "hermes"


def _write(root, rel, content):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)


def build_vault(root) -> Vault:
    _write(root, "shared/profile.md", f"---\ntype: profile\nsource: human\n---\n{PROFILE_SECRET}\n")
    _write(root, "shared/facts/db-secret.md",
           "---\ntype: fact\nkey: db-secret\nsource: human\nstatus: active\n"
           f"updated: 2026-12-01\ntags: [private, global]\n---\n{FACT_SECRET}\n")
    _write(root, "shared/facts/env-public.md",
           "---\ntype: fact\nkey: env-public\nsource: human\nstatus: active\n"
           f"updated: 2026-12-01\ntags: [public, global]\n---\n{FACT_PUBLIC}\n")
    _write(root, "projects/proj-x/index.md",
           f"---\ntype: project\nproject: proj-x\nstatus: active\n---\n{PROJECT_SECRET}\n")
    _write(root, "notes/private-note.md",
           f"---\ntype: note\nsensitivity: private\n---\n{NOTE_SECRET}\n")
    _write(root, "projects/proj-pub/index.md",
           "---\ntype: project\nproject: proj-pub\nstatus: active\n"
           f"sensitivity: public\n---\n公开项目页\n")
    policy = ContextPolicy(legacy_inject={"restricted_harnesses": [RESTRICTED],
                                          "restricted_tags": ["public"]})
    return Vault({"mode": "fs", "path": root, "context_budget": 6000, "facts_top_k": 8,
                  "inject": {"restricted_harnesses": [RESTRICTED],
                             "restricted_tags": ["public"], "restricted_profile": False}},
                 policy=policy)


def check_no_leak(text: str, label: str, secrets) -> int:
    hits = [s for s in secrets if s in text]
    assert not hits, f"{label} 泄露了 {hits}"
    return 0


FILTER_CASES = [
    ("受限执行器拿不到用户画像", RESTRICTED, PROFILE_SECRET, False),
    ("受限执行器拿不到私有 facts", RESTRICTED, FACT_SECRET, False),
    ("受限执行器拿不到项目笔记", RESTRICTED, PROJECT_SECRET, False),
    ("受限执行器拿不到显式笔记", RESTRICTED, NOTE_SECRET, False),
]


async def case_vault_levels():
    root = tempfile.mkdtemp(prefix="ctx_vault_")
    try:
        v = build_vault(root)
        task = Task(prompt="检查环境与项目", project="proj-x",
                    context_notes=["notes/private-note.md"])
        trusted, lvl_t = await v.build_context_with_meta(task, harness=TRUSTED)
        assert PROFILE_SECRET in trusted and FACT_SECRET in trusted
        assert PROJECT_SECRET in trusted and NOTE_SECRET in trusted
        assert lvl_t == "private", f"注入私有内容后上下文级别应为 private，实际 {lvl_t}"

        restricted, lvl_r = await v.build_context_with_meta(task, harness=RESTRICTED)
        leaks = 0
        for label, harness, secret, expect in FILTER_CASES:
            ctx = restricted if harness == RESTRICTED else trusted
            if expect:
                assert secret in ctx, f"{label}：应可见"
                continue
            leaks += check_no_leak(ctx, label, [secret])
        assert FACT_PUBLIC in restricted, "受限执行器仍应拿到 public 事实"
        assert lvl_r in ("public", "internal"), f"受限上下文级别应 ≤ public，实际 {lvl_r}"
        # 受限上下文里出现过的拦截记录，便于排障（不写盘）
        blocked = [e for e in v.policy.events if not e["allowed"]]
        assert blocked, "应记录被拦截的数据源"
        print(f"✅ 注入分级：trusted 全量（level={lvl_t}）/ restricted 仅 public（level={lvl_r}），泄露 {leaks} 次")

        # 显式 public 的项目笔记：受限执行器允许（fail-closed 由数据级别决定，不是路径一刀切）
        pub = Task(prompt="看公开项目页", project="proj-pub")
        ctx_pub, _ = await v.build_context_with_meta(pub, harness=RESTRICTED)
        assert "公开项目页" in ctx_pub, "显式 sensitivity: public 的项目页应允许跨域"
        print("✅ 显式 sensitivity: public 的项目笔记可跨域（其余默认拒绝）")
    finally:
        shutil.rmtree(root, ignore_errors=True)


class CaptureAdapter:
    """记录收到的 context 的假适配器（ok 可配），用来验证"回退重建上下文"。"""

    def __init__(self, name, ok=True, error=None, cfg=None):
        self.name, self.ok, self.error = name, ok, error
        self.cfg = cfg or {"type": "cli"}
        self.ctxs: list[str] = []
        self.calls = 0

    async def run(self, task, context=""):
        self.calls += 1
        self.ctxs.append(context)
        return Result(task.id, self.name, self.ok, "ok" if self.ok else "", 0.0,
                      None if self.ok else (self.error or "boom"))


async def case_orchestrator_fallback():
    root = tempfile.mkdtemp(prefix="ctx_fb_")
    try:
        build_vault(root)
        cfg = {
            "vault": {"mode": "fs", "path": root, "context_budget": 6000, "facts_top_k": 8,
                      "inject": {"restricted_harnesses": [RESTRICTED], "restricted_tags": ["public"]}},
            "context_policy": {"mode": "personal"},
            "harnesses": {TRUSTED: {"type": "cli", "enabled": True, "cmd": ["x"]},
                          RESTRICTED: {"type": "cli", "enabled": True, "cmd": ["x"]}},
            "router": {"default": RESTRICTED, "llm_fallback": False},
            "usage": {"ledger": os.path.join(root, "usage.jsonl")},
        }
        o = Orchestrator(cfg)
        primary = CaptureAdapter(TRUSTED, ok=False, error="primary down")
        fallback = CaptureAdapter(RESTRICTED, ok=True)
        o.adapters = {TRUSTED: primary, RESTRICTED: fallback}
        o.limits = {TRUSTED: asyncio.Semaphore(1), RESTRICTED: asyncio.Semaphore(1)}
        task = Task(prompt="检查环境", harness=TRUSTED, project="proj-x",
                    context_notes=["notes/private-note.md"])
        r = await o._execute(task, o._job(task, "test"))

        assert primary.calls == 2, f"主执行器应重试 1 次（共 2 次调用），实际 {primary.calls}"
        assert fallback.calls == 1, "应回退到 default 执行器一次"
        leaks = 0
        for secret in (PROFILE_SECRET, FACT_SECRET, PROJECT_SECRET, NOTE_SECRET):
            leaks += check_no_leak(fallback.ctxs[0], "回退上下文", [secret])
        assert PROFILE_SECRET in primary.ctxs[0], "受信执行器仍应拿到完整上下文"
        assert r.harness == RESTRICTED, f"Result 必须记录**实际**执行器，实际 {r.harness}"
        assert r.context_level in ("public", "internal"), r.context_level
        print(f"✅ 执行器回退：受限执行器上下文已按新信任域重建（泄露 {leaks} 次），"
              f"Result.harness={r.harness}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


class _Router:
    cfg = {"default": TRUSTED}

    def __init__(self, names):
        self.names = names

    async def pick(self, task):
        return task.harness or TRUSTED


class FakePlannerOrch:
    def __init__(self, tmp):
        self.policy = ContextPolicy(legacy_inject={"restricted_harnesses": [RESTRICTED]})
        self.adapters = {TRUSTED: type("A", (), {"tags": []})()}
        self.router = _Router([TRUSTED])
        self.vault = type("V", (), {"write": staticmethod(lambda *a, **k: asyncio.sleep(0))})()
        self.tmp = tmp


async def case_derived_payloads():
    tmp = tempfile.mkdtemp(prefix="ctx_derived_")
    try:
        orch = FakePlannerOrch(tmp)
        planner = Planner(orch)
        dep = SubTask("t1", "产出")
        dep.status = "done"
        dep.harness = TRUSTED
        dep.result = Result("t1", TRUSTED, True, f"产出里复述了：{FACT_SECRET}", 0.0,
                            context_level="private")
        s = SubTask("t2", "汇总", deps=["t1"])
        plan = Plan("目标", {"t1": dep, "t2": s})
        for consumer, should_leak in ((RESTRICTED, False), (TRUSTED, True)):
            text, _lvl = planner._with_deps(s, plan, consumer)
            if should_leak:
                assert FACT_SECRET in text, "受信消费者应拿到依赖结果原文"
            else:
                check_no_leak(text, f"Planner 依赖结果 → {consumer}", [FACT_SECRET])
                assert REDACTED in text, "被过滤时应留下明确标记"

        # TeamRunner：审计材料 / 交付材料
        t = TeamTask("t1", "text", "写文案")
        t.status = "done"
        t.harness = TRUSTED
        t.result = Result("t1", TRUSTED, True, f"产出复述 {PROJECT_SECRET}", 0.0,
                          context_level="private")
        t.verify = [{"cmd": "python -m unittest", "exit": 0, "ok": True,
                     "tail": f"日志里带出 {NOTE_SECRET}"}]
        tasks = {"t1": t}
        for consumer, should_leak in ((RESTRICTED, False), (TRUSTED, True)):
            parts = _fmt_parts(tasks, policy=orch.policy, consumer=consumer)
            verify = _fmt_verify(tasks, policy=orch.policy, consumer=consumer)
            if should_leak:
                assert PROJECT_SECRET in parts and NOTE_SECRET in verify
            else:
                check_no_leak(parts, f"审计材料 → {consumer}", [PROJECT_SECRET])
                check_no_leak(verify, f"审计复核 → {consumer}", [NOTE_SECRET])
        print("✅ 派生载荷过滤：Planner 依赖结果 / TeamRunner 审计材料与复核输出均按信任域过滤")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_derived_default_public():
    """L1 第二轮裁定：受限消费者默认只能拿 public 派生内容；internal 需**显式授权**。"""
    tmp = tempfile.mkdtemp(prefix="ctx_derived_lvl_")
    try:
        legacy = {"restricted_harnesses": [RESTRICTED], "restricted_tags": ["public"]}
        default_pol = ContextPolicy(legacy_inject=legacy)
        assert default_pol.restricted_derived_max == "public", \
            "默认派生级别必须是 public（L1 裁定）"

        def task_with(level, text="产出正文"):
            t = TeamTask("t1", "text", "写文案")
            t.status = "done"
            t.harness = TRUSTED
            t.result = Result("t1", TRUSTED, True, text, 0.0, context_level=level)
            return {"t1": t}

        blocked = _fmt_parts(task_with("internal"), policy=default_pol, consumer=RESTRICTED)
        assert REDACTED in blocked and "产出正文" not in blocked, blocked
        allowed = _fmt_parts(task_with("public"), policy=default_pol, consumer=RESTRICTED)
        assert "产出正文" in allowed, allowed

        explicit = ContextPolicy({"restricted_derived_max": "internal"}, legacy_inject=legacy)
        assert explicit.restricted_derived_max == "internal"
        opened = _fmt_parts(task_with("internal"), policy=explicit, consumer=RESTRICTED)
        assert "产出正文" in opened, "显式授权 internal 后应可跨域"
        print("✅ 派生级别默认 public（internal 被拦）；显式配置 restricted_derived_max: internal 才放行")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    await case_vault_levels()
    await case_orchestrator_fallback()
    await case_derived_payloads()
    await case_derived_default_public()
    print("\n✅ 跨 Harness 数据隔离用例全部通过（虚构敏感数据泄露次数 = 0）")


asyncio.run(main())
