"""文件路径与任务 ID 安全（P0-03）：python tests/test_path_security.py

覆盖：
  1. `validate_id` 接受正常 ID，拒绝绝对路径 / 分隔符 / 父目录引用 / 保留设备名 / 控制字符
  2. `safe_join` 解析后必须仍在授权根内（含 `..`）
  3. 模型给出的异常子任务 ID → 计划被拒绝，**在任何 Worker 启动前**失败
  4. 异常 run_id → 拒绝执行，不落盘
  5. 正常 ID 与既有交付流程不受影响
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import paths as pathsec                       # noqa: E402
from core.models import Result, Task                    # noqa: E402
from core.team import TeamError, TeamRunner             # noqa: E402

GOOD_IDS = ["t1", "run-old", "a.b_c-1", "2026-12-09", "T" * 64]
BAD_IDS = ["", "   ", "../evil", "..", ".", "/etc/passwd", "C:\\Windows\\x", "a/b",
           "a\\b", "con", "CON.md", "trailing.", "trailing ", "a\x00b", "T" * 65,
           "a|b", "x:y"]


def case_validate_id():
    for good in GOOD_IDS:
        assert pathsec.validate_id(good) == good, good
    for bad in BAD_IDS:
        try:
            pathsec.validate_id(bad)
        except pathsec.PathSecurityError:
            continue
        raise AssertionError(f"应拒绝非法 ID: {bad!r}")
    print(f"✅ validate_id：接受 {len(GOOD_IDS)} 个正常 ID，拒绝 {len(BAD_IDS)} 个非法 ID")


def case_safe_join():
    tmp = tempfile.mkdtemp(prefix="path_join_")
    try:
        inside = pathsec.safe_join(tmp, "a", "b.md")
        assert pathsec.is_inside(tmp, inside)
        for bad in ("../x", "..\\x", "/abs", "C:\\abs"):
            try:
                pathsec.safe_join(tmp, bad)
            except pathsec.PathSecurityError:
                continue
            raise AssertionError(f"safe_join 应拒绝 {bad!r}")
        # 已有路径越界（符号链接解析后）
        outside = tempfile.mkdtemp(prefix="path_out_")
        try:
            try:
                pathsec.assert_inside(tmp, outside)
            except pathsec.PathSecurityError:
                pass
            else:
                raise AssertionError("assert_inside 应拒绝根外路径")
        finally:
            shutil.rmtree(outside, ignore_errors=True)
        print("✅ safe_join / assert_inside：解析后仍必须在授权根内")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class FakeVault:
    def __init__(self):
        self.files = {}

    async def write(self, rel, content, actor="core"):
        self.files[rel] = content


class FakeAdapter:
    def __init__(self, name, cfg=None):
        self.name, self.cfg = name, cfg or {"type": "cli"}


class FakeOrch:
    def __init__(self, plan, deliver_dir):
        self.vault = FakeVault()
        self.adapters = {"cmd": FakeAdapter("cmd"), "work": FakeAdapter("work")}
        self.seen = []
        self.plan = plan
        self.router = type("R", (), {"cfg": {"default": "cmd"}})()
        self.deliver_dir = deliver_dir

    async def _run_one(self, task: Task) -> Result:
        self.seen.append((task.harness, task.prompt))
        if task.harness == "cmd":
            out = self.plan if isinstance(self.plan, str) else json.dumps(self.plan, ensure_ascii=False)
        else:
            out = "ok"
        return Result(task.id, task.harness, True, out, 0.0, cost=0.001)


def pass_audit(_n=0):
    return json.dumps({"verdict": "pass",
                       "checklist": [{"item": "x", "status": "pass", "evidence": "ok"}],
                       "findings": []}, ensure_ascii=False)


class PatchOrch(FakeOrch):
    async def _run_one(self, task: Task) -> Result:
        r = await super()._run_one(task)
        if task.harness == "cmd" and "AUDIT" in task.prompt:
            r.output = pass_audit()
        return r


async def case_plan_bad_id():
    base = tempfile.mkdtemp(prefix="path_plan_")
    parent = os.path.dirname(base)
    try:
        plan = {"subtasks": [{"id": "../../evil", "role": "text", "prompt": "写文件",
                              "deps": [], "needs_write": True}],
                "acceptance": ["x"], "deliverable": "d"}
        orch = PatchOrch(plan, base)
        runner = TeamRunner(orch, {"commander": "cmd", "auditor": "cmd",
                                   "workers": {"text": ["work"]},
                                   "deliverables_dir": base, "max_subtasks": 3})
        try:
            await runner.run("测试", run_id="bad-id-case")
        except TeamError as e:
            assert "id" in str(e) or "非法" in str(e) or "可用计划" in str(e), e
        else:
            raise AssertionError("异常子任务 ID 必须拒绝执行")
        # 只调用了规划（可能两次重试），没有派给 worker
        assert all(h == "cmd" for h, _ in orch.seen), orch.seen
        assert len(orch.seen) <= 2, f"重试次数异常: {orch.seen}"
        leaked = os.path.join(parent, "evil")
        assert not os.path.exists(leaked), "越界路径被创建了"
        assert not any(os.path.isdir(os.path.join(base, n)) for n in os.listdir(base)), \
            "计划被拒后不应产生交付物目录"
        print("✅ 模型给出异常子任务 ID → 计划被拒、Worker 未启动、无越界文件")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_bad_run_id():
    base = tempfile.mkdtemp(prefix="path_run_")
    try:
        plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写", "deps": []}],
                "acceptance": ["x"], "deliverable": "d"}
        orch = PatchOrch(plan, base)
        runner = TeamRunner(orch, {"commander": "cmd", "auditor": "cmd",
                                   "workers": {"text": ["work"]},
                                   "deliverables_dir": base, "max_subtasks": 3})
        for bad in ("../escape", "a/b", "/abs"):
            try:
                await runner.run("测试", run_id=bad)
            except TeamError as e:
                assert "run_id" in str(e) or "非法" in str(e) or "绝对路径" in str(e), e
            else:
                raise AssertionError(f"异常 run_id 必须拒绝: {bad!r}")
        print("✅ 异常 run_id → 拒绝执行（不落盘）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def case_normal_ids_ok():
    base = tempfile.mkdtemp(prefix="path_ok_")
    try:
        plan = {"subtasks": [{"id": "t1", "role": "text", "prompt": "写", "deps": []}],
                "acceptance": ["x"], "deliverable": "d"}
        orch = PatchOrch(plan, base)
        runner = TeamRunner(orch, {"commander": "cmd", "auditor": "cmd",
                                   "workers": {"text": ["work"]},
                                   "deliverables_dir": base, "max_subtasks": 3})
        run = await runner.run("测试", run_id="run-old_1.2")
        assert os.path.isdir(run.deliverable_path), run.deliverable_path
        assert os.path.isfile(os.path.join(run.deliverable_path, "tasks", "t1.md"))
        print("✅ 正常 ID（run-old_1.2 / t1）交付流程不受影响")
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def main():
    case_validate_id()
    case_safe_join()
    await case_plan_bad_id()
    await case_bad_run_id()
    await case_normal_ids_ok()
    print("\n✅ 路径与 ID 安全用例全部通过")


asyncio.run(main())
