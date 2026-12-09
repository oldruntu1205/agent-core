"""团队模式状态机测试（不调模型）：python tests/test_team.py

覆盖三件事：
1. 审计 reject → 只重派失败项，重跑后 pass → 交付
2. 审计一直 reject → 到达 max_rework 后停止，且如实带缺陷交付
3. 审计输出不是 JSON（无法判定）→ 按 blocker 处理，不静默放行
"""
import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.models import Result, Task          # noqa: E402
from core.team import TeamError, TeamRunner   # noqa: E402

DELIV_DIR = tempfile.mkdtemp(prefix="deliv_")   # 测试不往仓库里写交付物


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class FakeAdapter:
    def __init__(self, name, cfg=None):
        self.name = name
        self.cfg = cfg or {"type": "cli"}
        self.calls = 0


class FakeOrch:
    """按 harness 名 + prompt 特征返回预设结果"""

    def __init__(self, plan, work_fn, audit_fn, deliver="交付说明", extra=None):
        self.vault = FakeVault()
        self.adapters = {"cmd": FakeAdapter("cmd", {"type": "cli"}),
                         "work": FakeAdapter("work", {"type": "cli"}),
                         "fast": FakeAdapter("fast", {"type": "acp",
                                                      "permission": {"allow_kinds": ["read"]}}),
                         "aud": FakeAdapter("aud", {"type": "acp",
                                                    "permission": {"allow_kinds": ["read"]}})}
        self.adapters.update(extra or {})
        self.plan, self.work_fn, self.audit_fn, self.deliver = plan, work_fn, audit_fn, deliver
        self.seen = []          # (harness, prompt)
        self.router = type("R", (), {"cfg": {"default": "cmd"}})()   # 给 ConsoleAPI/Planner 用

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.prompt))
        if task.harness == "cmd":
            out = self.plan if isinstance(self.plan, str) else json.dumps(self.plan, ensure_ascii=False)
        elif task.harness == "aud":
            out = self.audit_fn(len([h for h, _ in self.seen if h == "aud"]))
        else:
            out = self.work_fn(task.prompt)
        return Result(task.id, task.harness, True, out, 0.1, cost=0.001)


TEAM = {"commander": "cmd", "auditor": "aud",
        "workers": {"text": ["work"], "code": ["fast", "slow"], "pure": ["pure"],
                    "office": ["writer"]},
        "role_fallback": {"needs_write": "office", "needs_exec": "code"},
        "deliverables_dir": DELIV_DIR,
        "max_subtasks": 3, "audit": {"max_rework": 1}}


def plan_one():
    return {"subtasks": [{"id": "t1", "role": "text", "prompt": "写文案", "deps": []}],
            "acceptance": ["少于 60 字"], "deliverable": "文案"}


def pass_audit(_n):
    return json.dumps({"verdict": "pass",
                       "checklist": [{"item": "少于 60 字", "status": "pass", "evidence": "共 12 字"}],
                       "findings": []}, ensure_ascii=False)


def pass_audit_of(items):
    """按给定验收项逐条给 pass（用于不让"审计漏检"干扰被测行为）"""
    def _f(_n):
        return json.dumps({"verdict": "pass",
                           "checklist": [{"item": i, "status": "pass", "evidence": "已核对"}
                                         for i in items],
                           "findings": []}, ensure_ascii=False)
    return _f


def reject_then_pass(n):
    if n <= 1:
        return json.dumps({"verdict": "reject", "checklist": [
            {"item": "少于 60 字", "status": "fail", "evidence": "无"}],
            "findings": [{"severity": "major", "problem": "太长", "fix": "压缩到 60 字内"}]},
            ensure_ascii=False)
    return pass_audit(n)


def always_reject(n):
    return json.dumps({"verdict": "reject", "checklist": [
        {"item": "少于 60 字", "status": "fail", "evidence": "无"}],
        "findings": [{"severity": "blocker", "problem": "始终超标", "fix": "重写"}]},
        ensure_ascii=False)


def garbage_audit(_n):
    return "我觉得还行（不是 JSON）"


async def case(name, plan, work_fn, audit_fn, expect_state, expect_verdict,
               expect_rounds=0, expect_audit_calls=None):
    orch = FakeOrch(plan, work_fn, audit_fn)
    run = await TeamRunner(orch, TEAM).run("测试目标")
    got_rounds = [t.rounds for t in run.tasks.values()]
    audit_calls = len([h for h, _ in orch.seen if h == "aud"])
    assert run.state == expect_state, f"{name}: state={run.state} 期望 {expect_state}"
    assert (run.audit or {}).get("verdict") == expect_verdict, \
        f"{name}: verdict={(run.audit or {}).get('verdict')} 期望 {expect_verdict}"
    assert max(got_rounds) == expect_rounds, f"{name}: rounds={got_rounds} 期望 {expect_rounds}"
    if expect_audit_calls is not None:
        assert audit_calls == expect_audit_calls, f"{name}: 审计调用 {audit_calls} 次，期望 {expect_audit_calls}"
    # 报告必须落盘
    assert any(k.startswith("plans/") for k in orch.vault.files), f"{name}: 没有写 plans 报告"
    print(f"✅ {name}（state={run.state} verdict={(run.audit or {}).get('verdict')} "
          f"rounds={max(got_rounds)} 审计{audit_calls}次 成本¥{run.total_cost}）")


async def case_routing(name, needs_exec, expect_harness):
    """按 needs_exec 自动分流：需要执行的活必须落到有执行能力的执行器"""
    plan = {"subtasks": [{"id": "t1", "role": "code", "prompt": "写代码", "deps": [],
                          "needs_exec": needs_exec}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit,
                    extra={"slow": FakeAdapter("slow", {"type": "cli"})})
    run = await TeamRunner(orch, TEAM).run("测试")
    t = list(run.tasks.values())[0]
    assert t.harness == expect_harness, f"{name}: 选中 {t.harness}，期望 {expect_harness}"
    assert t.can_exec == (expect_harness == "slow"), f"{name}: can_exec={t.can_exec}"
    print(f"✅ {name}（needs_exec={needs_exec} → {t.harness}, can_exec={t.can_exec}）")


async def case_write_routing():
    """要落地文件但角色只配了纯文本执行器 → 自动改派能写的"""
    plan = {"subtasks": [{"id": "t1", "role": "pure", "prompt": "把周报保存为当前目录下的 weekly.md",
                          "deps": []}],
            "acceptance": ["weekly.md 文件存在"], "deliverable": "周报文件"}
    orch = FakeOrch(plan, lambda p: "已写入 weekly.md", pass_audit,
                    extra={"pure": FakeAdapter("pure", {"type": "http_openai"}),
                           "writer": FakeAdapter("writer", {"type": "cli"})})
    run = await TeamRunner(orch, TEAM).run("写周报")
    t = list(run.tasks.values())[0]
    assert t.needs_write is True, "needs_write 未被识别"
    assert t.harness == "writer", f"应按 role_fallback 改派到 office 岗，实际 {t.harness}"
    assert t.can_write is True, f"改派后仍不可写: {t.harness}"
    print(f"✅ 需写文件 → 按 role_fallback 改派 office 岗（{t.harness}）")


async def case_verify_gate():
    """外部复核：失败用例必须被系统判 fail（这是"事实"，不靠模型自述）"""
    import tempfile
    from core.team import detect_verify_cmds

    d = tempfile.mkdtemp(prefix="verify_")
    with open(os.path.join(d, "test_bad.py"), "w", encoding="utf-8") as f:
        f.write("import unittest\n\nclass T(unittest.TestCase):\n"
                "    def test_bad(self):\n        self.assertEqual(1, 2)\n")
    cmds = detect_verify_cmds(d)
    assert cmds, "未检测到复核命令"

    plan = {"subtasks": [{"id": "t1", "role": "code", "prompt": "写代码", "deps": [],
                          "needs_exec": True}],
            "acceptance": ["测试通过"], "deliverable": "代码"}
    orch = FakeOrch(plan, lambda p: "我写好了，测试都过", pass_audit,
                    extra={"slow": FakeAdapter("slow", {"type": "cli", "workdir": d})})
    # 让 slow 的 cfg 指向放有失败测试的目录
    orch.adapters["slow"].cfg = {"type": "cli", "workdir": d}
    run = await TeamRunner(orch, TEAM).run("写代码", run_id="verify-case")
    t = list(run.tasks.values())[0]
    assert t.verify, "流水线没有执行复核"
    assert t.verify[0]["ok"] is False, f"失败用例应被判 fail，实际 {t.verify[0]}"
    assert t.verify[0]["exit"] not in (0, None), "退出码应非 0"
    assert "plans/verify-case.md" in orch.vault.files, "报告名应与 run_id 一致"
    assert run.deliverable_path and os.path.isdir(run.deliverable_path), "交付物目录未创建"
    assert os.path.isfile(os.path.join(run.deliverable_path, "deliverable.md")), "缺 deliverable.md"
    assert os.path.isfile(os.path.join(run.deliverable_path, "report.md")), "缺 report.md"
    assert os.path.isdir(os.path.join(run.deliverable_path, "tasks")), "缺 tasks/ 目录"
    print(f"✅ 外部复核判定失败用例（exit={t.verify[0]['exit']}），报告名=run_id，交付物已落盘")


async def case_cost_split():
    """按执行器拆成本，且各份之和等于 total_cost"""
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写文案", "deps": []}],
            "acceptance": ["少于 60 字"], "deliverable": "文案"}
    orch = FakeOrch(plan, lambda p: "短文案", pass_audit)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="cost-case")
    by = run.cost_by_harness()
    assert abs(sum(by.values()) - run.total_cost) < 1e-9, f"{by} 之和 != {run.total_cost}"
    assert by.get("cmd") == round(0.002, 6), f"指挥官应有规划+交付 0.002，实际 {by}"
    assert by.get("work") == round(0.001, 6) and by.get("aud") == round(0.001, 6), by
    by_role = run.cost_by_role()
    assert abs(sum(by_role.values()) - run.total_cost) < 1e-9, f"岗位成本 {by_role} 之和 != {run.total_cost}"
    assert by_role.get("commander") == round(0.002, 6), by_role
    print(f"✅ 成本按执行器/岗位拆分（{by} · {by_role} 合计 ¥{run.total_cost}）")


async def case_cost_rework_history():
    """P2-02：重做轮次与被覆盖的历史审计成本都必须计入账本（旧实现只算最后一次）"""
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写文案", "deps": []}],
            "acceptance": ["少于 60 字"], "deliverable": "文案"}
    orch = FakeOrch(plan, lambda p: "长" * 80, reject_then_pass)   # 打回一轮后通过
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="cost-rework")
    by = run.cost_by_harness()
    # 子任务跑了 2 次（首次 + 重做）、审计跑了 2 次：都必须计费，不能因为覆盖结果而丢账
    assert by.get("work") == round(0.002, 6), f"重做轮次成本丢失：{by}"
    assert by.get("aud") == round(0.002, 6), f"历史审计成本丢失：{by}"
    assert len(run.audit_history) == 2, run.audit_history
    assert abs(sum(by.values()) - run.total_cost) < 1e-9, f"{by} 之和 != {run.total_cost}"
    print(f"✅ 重做/多轮审计成本不丢（{by} 合计 ¥{run.total_cost}）")


async def case_prune():
    """保留策略：超出 N 条的旧交付物**归档**到 archive/<year>/，不删除"""
    base = tempfile.mkdtemp(prefix="prune_")
    for i in range(5):
        d = os.path.join(base, f"old{i}")
        os.makedirs(d)
        os.utime(d, (1_600_000_000 + i, 1_600_000_000 + i))
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit)
    runner = TeamRunner(orch, dict(TEAM, deliverables_dir=base, deliverables_keep=2))
    run = await runner.run("t", run_id="prune-new")

    top = sorted(x for x in os.listdir(base) if x != "archive")
    assert len(top) == 2, f"应只留 2 条，实际 {top}"
    assert "prune-new" in top, f"新交付物被误删: {top}"
    archived = []
    for year in os.listdir(os.path.join(base, "archive")):
        archived += os.listdir(os.path.join(base, "archive", year))
    assert len(archived) == 4, f"应归档 4 条，实际 {sorted(archived)}"
    print(f"✅ 保留策略：留 2 条（{top}），归档 4 条到 archive/<year>/")


async def case_archive_governance():
    """交付后自动治理归档区：老的 run 目录被压缩成 tar.gz（team.archive 真正接上了）"""
    from core import archive as arch

    base = tempfile.mkdtemp(prefix="gov_")
    for rid in ("old-a", "old-b"):
        d = os.path.join(base, "archive", "2026", rid)
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("正文" * 5000)                     # ~30KB 可压缩，超过 min_pack_kb 下限
        ts = time.time() - 40 * 86400
        os.utime(d, (ts, ts))
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit)
    runner = TeamRunner(orch, dict(TEAM, deliverables_dir=base, deliverables_keep=0,
                                   archive={"max_mb": 60, "compress_after_days": 30}))
    await runner.run("t", run_id="gov-new")

    packs = arch.list_packs(os.path.join(base, "archive"))
    assert {p["run_id"] for p in packs} == {"old-a", "old-b"}, f"应压缩 2 个老目录，实际 {packs}"
    assert os.path.isdir(os.path.join(base, "gov-new")), "本次交付物不该被压缩"
    print(f"✅ 交付后自动治理：2 个老归档目录 → tar.gz（{sum(p['bytes'] for p in packs)}B）")


async def case_archive_loadable():
    """归档的团队记录仍然可查（load_teams 也要扫 archive/）"""
    from core.console import ConsoleAPI

    base = tempfile.mkdtemp(prefix="arch_")
    adir = os.path.join(base, "archive", "2026", "run-old")
    os.makedirs(adir)
    v = {"id": "run-old", "goal": "老任务", "state": "delivered", "created": "2026-01-01T00:00:00",
         "error": None, "cost": 0.01, "acceptance": ["a"], "tasks": [{"id": "t1", "status": "done"}],
         "audit": {"verdict": "pass"}, "cost_by_role": {}, "cost_by_harness": {},
         "deliverable_path": adir, "deliverable": "d", "final": "f"}
    with open(os.path.join(adir, "team.json"), "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False)

    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit)
    api = ConsoleAPI(orch, cfg=dict(TEAM, deliverables_dir=base))
    got = api.get_team("run-old")
    assert got["state"] == "delivered" and got["goal"] == "老任务", got
    print("✅ 归档记录可查（archive/<year>/<run>/team.json）")


async def case_deliverable_api():
    """交付物接口：能列出文件并返回正文"""
    from core.console import ConsoleAPI

    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="api-case")
    api = ConsoleAPI(orch, cfg=TEAM)
    api.teams["api-case"] = {"id": "api-case", "goal": "t", "state": run.state,
                             "run": run, "error": None, "created": "now"}
    out = api.get_team_deliverable("api-case")
    assert "deliverable.md" in (out.get("texts") or {}), out.keys()
    assert "report.md" in out["files"], out["files"]
    assert any(f.startswith("tasks/") for f in out["files"]), out["files"]
    print(f"✅ 交付物接口（文件 {len(out['files'])} 个，返回 deliverable.md 正文）")


async def case_audit_coverage():
    """审计漏检验收项 → 系统补记 fail 并判 reject，不许"少审几条也算过" """
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["产出包含 A 项", "产出包含 B 项"], "deliverable": "d"}

    def partial(_n):
        return json.dumps({"verdict": "pass",
                           "checklist": [{"item": "产出包含 A 项", "status": "pass", "evidence": "有"}],
                           "findings": []}, ensure_ascii=False)

    orch = FakeOrch(plan, lambda p: "ok", partial)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="cover-case")
    a = run.audit or {}
    assert a.get("verdict") == "reject", f"漏检应判 reject，实际 {a.get('verdict')}"
    assert len(a.get("checklist") or []) == 2, f"应补齐到 2 条，实际 {a.get('checklist')}"
    assert any("漏检" in (f.get("problem") or "") for f in (a.get("findings") or [])), a.get("findings")
    print(f"✅ 审计漏检 → 系统补记 fail 并判 reject（checklist {len(a['checklist'])} 条）")


async def case_audit_coverage_tolerant():
    """审计改写了措辞（全角引号/标点不同）不应被判"漏检" —— 这是实测踩过的误报"""
    from core.team import _norm_text, _similar
    a = '答案明确指向“敏感信息（密钥/隐私/机密）被写入长期记忆并在后续上下文注入中被反复带出、扩散导致泄露”这一风险'
    b = '答案明确指向"敏感信息(密钥/隐私/机密)被写入长期记忆并在后续上下文注入中被反复带出、扩散导致泄露"这一风险'
    assert _similar(_norm_text(a), _norm_text(b)), "改标点后应判为同一句"
    c = "答案未超出提问范围：没有把注入敏感度误答成提示词注入攻击防护"
    assert not _similar(_norm_text(a), _norm_text(c)), "不同句子不应误判为同一句"

    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": [a], "deliverable": "d"}

    def rewritten(_n):
        return json.dumps({"verdict": "pass",
                           "checklist": [{"item": b, "status": "pass", "evidence": "有"}],
                           "findings": []}, ensure_ascii=False)

    orch = FakeOrch(plan, lambda p: "ok", rewritten)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="tol-case")
    assert (run.audit or {}).get("verdict") == "pass", f"不应误判漏检: {run.audit}"
    assert len((run.audit or {}).get("checklist") or []) == 1, "不应补记多余的 fail"
    print("✅ 审计改写措辞不误判（归一化 + 二元组重合度）")



async def case_cross_machine_rebind():
    """换一台机器：配置里写的执行器不存在时，按能力自动换人（而不是直接崩）"""
    plan = {"subtasks": [{"id": "t1", "role": "office", "prompt": "写文件", "deps": []}],
            "acceptance": ["产出文件"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit_of(["产出文件"]))
    runner = TeamRunner(orch, dict(TEAM, workers={"office": ["ghost_harness"]}))
    assert runner.rebound.get("office"), f"应记录替代: {runner.rebound}"
    got = runner.workers["office"]
    assert got, "应回退到有能力的执行器"
    assert all(n in orch.adapters for n in got), got
    run = await runner.run("t", run_id="rebind-case")
    assert run.state in ("delivered", "failed"), run.state
    print(f"✅ 跨机器自愈：ghost_harness 缺失 → 改用 {got}（rebound 已记录）")



def case_extract_json_inner_quotes():
    """审计员输出里带未转义英文双引号（实测高频）必须能解析，而不是判"审计侧故障" """
    from core.team import _extract_json
    bad = ('{"verdict":"pass","checklist":[{"item":"正文含"只读核查"两点","status":"pass",'
           '"evidence":"原文："审计员只读核查""}]}')
    d = _extract_json(bad)
    assert d["verdict"] == "pass", d
    assert len(d["checklist"]) == 1, d
    assert "只读核查" in d["checklist"][0]["item"], d
    # 正常 JSON 仍然照常解析（不能被修复逻辑改坏）
    ok = _extract_json('{"verdict":"reject","findings":[{"severity":"major","problem":"x"}]}')
    assert ok["verdict"] == "reject" and ok["findings"][0]["problem"] == "x"
    print("✅ 内层引号修复：坏 JSON 可解析，好 JSON 不受影响")



async def case_audit_line_format():
    """行式审计格式：不依赖 JSON，且 pass/fail 与 checklist 必须一致"""
    from core.team import parse_audit

    txt = ("VERDICT: pass\n"
           "CHECK: ok | 产出是合法 UTF-8 | 亲读文件第 1 行\n"
           "CHECK: fail | 字数 ≤ 50 | 实际 57 字\n"
           "FINDING: major | 字数超标 | 压到 50 字内\n")
    d = parse_audit(txt)
    assert d["verdict"] == "pass" and len(d["checklist"]) == 2, d
    assert d["checklist"][1]["status"] == "fail", d
    assert d["findings"][0]["fix"] == "压到 50 字内", d

    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["产出是合法 UTF-8", "字数 ≤ 50"], "deliverable": "d"}

    def line_audit(_n):
        return txt

    orch = FakeOrch(plan, lambda p: "ok", line_audit)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="line-case")
    a = run.audit or {}
    assert a.get("verdict") == "reject", f"有 fail 项时 pass 必须被改成 reject: {a.get('verdict')}"
    assert len(a.get("checklist") or []) == 2, a.get("checklist")
    print("✅ 行式审计解析 + 一致性闸门（pass/fail 冲突时强制 reject）")



async def case_plan_line_format():
    """行式规划：不依赖 JSON，且 deps/exec/write 必须被正确解析"""
    from core.team import parse_plan

    txt = ("SUBTASK: t1 | code | 写 calc.py 与 test_calc.py | deps=无 | exec=yes | write=yes\n"
           "SUBTASK: t2 | text | 写一段使用说明 | deps=t1 | exec=no | write=no\n"
           "ACCEPT: 文件存在\n"
           "ACCEPT: 测试 exit=0\n"
           "DELIVER: 可运行的 calc.py\n")
    d = parse_plan(txt)
    assert [x["id"] for x in d["subtasks"]] == ["t1", "t2"], d
    assert d["subtasks"][0]["needs_exec"] and d["subtasks"][0]["needs_write"], d
    assert d["subtasks"][1]["deps"] == ["t1"], d
    assert len(d["acceptance"]) == 2 and d["deliverable"].startswith("可运行"), d

    plan_text = ("SUBTASK: t1 | text | 写文案 | deps=无 | exec=no | write=no\n"
                 "ACCEPT: 少于 60 字\n"
                 "DELIVER: 文案\n")
    orch = FakeOrch(plan_text, lambda p: "短文案", pass_audit)   # 计划直接给行式文本
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="plan-line-case")
    assert run.state == "delivered", run.state
    assert len(run.tasks) == 1, run.tasks
    print("✅ 行式规划解析（deps/exec/write 正确）+ 全流程可跑")



def case_sanitize_acceptance():
    """验收项清洗：剔除指令型条目，保留可核对属性（实测规划常写成"逐条列出…"）"""
    from core.team import sanitize_acceptance
    raw = ["正文不超过40字", "逐条列出核对结果", "给出两个数值", "全文不含花括号", "检查是否残留"]
    out = sanitize_acceptance(raw)
    assert out == ["正文不超过40字", "全文不含花括号"], out
    # 少于 2 条时退回原列表（不能因为清洗把验收标准清空）
    out2 = sanitize_acceptance(["逐条列出结果", "检查是否残留"])
    assert len(out2) == 2, out2
    print("✅ 验收项清洗（剔除指令型，保底不退化为空）")



async def case_dependency_waits():
    """依赖必须"等"而不是"跳过"（实测并行派发时 t2 被直接 skip）"""
    import time as _t
    plan = {"subtasks": [
        {"id": "t1", "role": "text", "prompt": "先做", "deps": []},
        {"id": "t2", "role": "text", "prompt": "依赖 t1", "deps": ["t1"]},
    ], "acceptance": ["a", "b"], "deliverable": "d"}

    def slow_work(prompt):
        if prompt.startswith("先做"):
            _t.sleep(0.6)          # 模拟前置任务耗时
        return "ok"

    orch = FakeOrch(plan, slow_work, pass_audit)
    run = await TeamRunner(orch, dict(TEAM, deliverables_keep=0)).run("t", run_id="dep-case")
    t2 = run.tasks["t2"]
    assert t2.status == "done", f"依赖任务应等待前置后执行，实际 {t2.status}"
    assert run.tasks["t1"].status == "done", run.tasks["t1"].status
    print("✅ 依赖等待（t2 等 t1 完成再跑，不再被跳过）")



async def case_team_persistence():
    """团队记录落盘：新实例（=重启后的进程）能从 deliverables/<id>/team.json 恢复"""
    import tempfile

    from core.console import ConsoleAPI

    base = tempfile.mkdtemp(prefix="persist_")
    plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "p", "deps": []}],
            "acceptance": ["x"], "deliverable": "d"}
    orch = FakeOrch(plan, lambda p: "ok", pass_audit)
    cfg = dict(TEAM, deliverables_dir=base, deliverables_keep=0)
    run = await TeamRunner(orch, cfg).run("t", run_id="persist-case")

    api = ConsoleAPI(orch, cfg=cfg)
    api.teams["persist-case"] = {"id": "persist-case", "goal": "t", "state": run.state,
                                 "created": "2026-12-08T00:00:00", "run": run}
    api._persist_team(api.teams["persist-case"])

    api2 = ConsoleAPI(orch, cfg=cfg)      # 模拟重启：全新实例，只有磁盘
    v = api2.get_team("persist-case")
    assert v["state"] in ("delivered", "review_required", "failed"), v
    assert v.get("acceptance"), v
    assert v.get("tasks"), v
    print("✅ 团队记录持久化（重启后仍可查详情）")


async def main():
    await case("一次通过", plan_one(), lambda p: "短文案", pass_audit,
               "delivered", "pass", 0, 1)
    await case("打回一轮后通过", plan_one(), lambda p: "长" * 80, reject_then_pass,
               "delivered", "pass", 1, 2)
    await case("始终不合格→带缺陷交付（review_required，不算通过验收）",
               plan_one(), lambda p: "长" * 80, always_reject,
               "review_required", "reject", 1, 2)
    await case("审计无法解析→按 blocker，重试审计但不连坐 worker", plan_one(), lambda p: "短文案", garbage_audit,
               "review_required", "reject", 0, 2)
    await case_routing("只写不跑 → 用快的执行器", False, "fast")
    await case_routing("要跑测试自验证 → 自动跳过不能执行的执行器", True, "slow")
    await case_write_routing()
    await case_verify_gate()
    await case_cost_split()
    await case_cost_rework_history()
    await case_prune()
    await case_archive_governance()
    await case_archive_loadable()
    await case_deliverable_api()
    await case_audit_coverage()
    await case_audit_coverage_tolerant()
    await case_cross_machine_rebind()
    case_extract_json_inner_quotes()
    await case_audit_line_format()
    await case_plan_line_format()
    case_sanitize_acceptance()
    await case_dependency_waits()
    await case_team_persistence()
    print("\n✅ 团队状态机全部用例通过")


asyncio.run(main())
