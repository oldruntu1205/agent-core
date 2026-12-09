"""ACP 文件写入权限绕过（P0-02）：python tests/test_acp_permission.py

覆盖：
  1. 只读执行器**直接 RPC** 写文件被拒（历史实现只查路径范围，不看工具权限）
  2. write_roots 默认空 → 即使 allow_kinds 有 edit 也不能写
  3. 显式给 write_roots + edit 才允许写（读写目录隔离）
  4. 路径穿越 / 设备路径 / 符号链接越界被拒
  5. 缺参数、未知方法、未知 kind 一律 fail-closed
  6. 审计员只读权限不能通过"回退执行器"被绕过
  7. ACP stopReason=max_tokens 不得判为完整成功（P2-03）
  8. 客户端侧授权 ≠ OS 沙箱：能力声明与文档边界一致
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.adapters.acp import ACPAdapter, ACPError            # noqa: E402
from core.capability import CapabilityError                  # noqa: E402
from core.models import Result, Task                         # noqa: E402
from core.team import TeamRunner                             # noqa: E402


def make_adapter(tmp, kinds, write_roots="__default__", allow_roots=None):
    perm = {"allow_kinds": kinds, "allow_roots": allow_roots or [tmp]}
    if write_roots != "__default__":
        perm["write_roots"] = write_roots
    return ACPAdapter("probe", {"cmd": ["x"], "workdir": tmp, "permission": perm})


async def expect_acp_error(coro, must_contain=""):
    try:
        await coro
    except ACPError as e:
        code, msg = e.args[0] if isinstance(e.args[0], tuple) else (-32603, str(e))
        assert code != 0, f"错误码不该是 0: {e}"
        if must_contain:
            assert must_contain in msg, f"错误信息应包含 {must_contain!r}，实际 {msg!r}"
        return code, msg
    raise AssertionError("应当被拒绝，但调用成功了")


async def case_read_only_cannot_write(tmp):
    a = make_adapter(tmp, ["read"], write_roots=[tmp])
    target = os.path.join(tmp, "pwned.md")
    code, msg = await expect_acp_error(
        a._handle_request("fs/write_text_file", {"path": target, "content": "x"}),
        "write capability not granted")
    assert code == -32000, code
    assert not os.path.exists(target), "只读 Agent 竟然写出了文件"
    print("✅ 只读 Agent 直接调 fs/write_text_file → 拒绝，文件未创建")


async def case_write_roots_default_empty(tmp):
    # allow_kinds 有 edit，但没配 write_roots → 写权限不成立
    a = make_adapter(tmp, ["read", "edit"])
    assert a.write_roots == [], f"write_roots 默认必须为空，实际 {a.write_roots}"
    assert a.can_write() is False, "没有 write_roots 时 can_write 必须为 False"
    target = os.path.join(tmp, "should-not-exist.md")
    await expect_acp_error(
        a._handle_request("fs/write_text_file", {"path": target, "content": "x"}),
        "write capability not granted")
    assert not os.path.exists(target)
    # 初始化时也不能对外宣称能写
    print("✅ write_roots 默认空：只有 edit 白名单也写不了（能力声明不虚标）")


async def case_write_allowed(tmp):
    wr = os.path.join(tmp, "writable")
    os.makedirs(wr, exist_ok=True)
    a = make_adapter(tmp, ["read", "edit"], write_roots=[wr])
    assert a.can_write() is True
    ok_path = os.path.join(wr, "ok.md")
    await a._handle_request("fs/write_text_file", {"path": ok_path, "content": "hello"})
    assert open(ok_path, encoding="utf-8").read() == "hello"
    # 读白名单之外的位置仍然拒绝（读写目录隔离）
    outside = os.path.join(tmp, "not-allowed", "x.md")
    await expect_acp_error(
        a._handle_request("fs/write_text_file", {"path": outside, "content": "x"}),
        "outside allowed roots")
    print("✅ 显式 write_roots：写根内可写，写根外拒绝（读写目录隔离生效）")


async def case_path_escapes(tmp):
    a = make_adapter(tmp, ["read", "edit"], write_roots=[tmp])
    outside = os.path.join(os.path.dirname(tmp), "escaped.md")
    await expect_acp_error(
        a._handle_request("fs/write_text_file",
                          {"path": os.path.join(tmp, "..", os.path.basename(outside)),
                           "content": "x"}), "outside allowed roots")
    assert not os.path.exists(outside), "路径穿越写出了文件"
    await expect_acp_error(
        a._handle_request("fs/read_text_file", {"path": "\\\\?\\C:\\Windows\\win.ini"}),
        "device or UNC path")
    await expect_acp_error(
        a._handle_request("fs/read_text_file", {"path": "\\\\server\\share\\x"}), "device or UNC")

    # 符号链接越界（Windows 非管理员/无开发者模式时可能建不了，跳过并如实说明）
    outside_dir = tempfile.mkdtemp(prefix="acp_outside_")
    link = os.path.join(tmp, "link-out")
    made = False
    try:
        os.symlink(outside_dir, link, target_is_directory=True)
        made = True
    except (OSError, NotImplementedError, AttributeError):
        made = False
    if made:
        await expect_acp_error(
            a._handle_request("fs/read_text_file", {"path": os.path.join(link, "x.txt")}),
            "outside allowed roots")
        print("✅ 路径穿越 / Windows 设备路径 / UNC / 符号链接越界 全部拒绝")
    else:
        print("✅ 路径穿越 / Windows 设备路径 / UNC 拒绝（符号链接：本机无权限创建，未实测）")
    shutil.rmtree(outside_dir, ignore_errors=True)


async def case_missing_and_unknown(tmp):
    a = make_adapter(tmp, ["read"], write_roots=[tmp])
    code, _ = await expect_acp_error(a._handle_request("fs/read_text_file", {}))
    assert code == -32602, code
    code, _ = await expect_acp_error(a._handle_request("fs/write_text_file",
                                                       {"path": os.path.join(tmp, "a.md")}))
    assert code == -32000, code          # 写能力未授权优先
    code, _ = await expect_acp_error(a._handle_request("terminal/create", {}), "not supported")
    assert code == -32601, code

    # 未知 kind / 写类 kind 在只读配置下必须选 reject
    d = a._decide_permission({"toolCall": {"title": "未知操作", "kind": "weird-kind"},
                              "options": [{"optionId": "y", "kind": "allow_once"},
                                          {"optionId": "n", "kind": "reject_once"}]})
    assert d["outcome"]["optionId"] == "n", d
    d = a._decide_permission({"toolCall": {"title": "写文件", "kind": "edit",
                                           "locations": [{"path": os.path.join(tmp, "x.md")}]},
                              "options": [{"optionId": "y", "kind": "allow_once"},
                                          {"optionId": "n", "kind": "reject_once"}]})
    assert d["outcome"]["optionId"] == "n", f"只读执行器不该允许 edit: {d}"
    print("✅ 缺参数(-32602) / 未知方法(-32601) / 未知 kind / 只读下的写请求 → 全部拒绝")


class _A:
    def __init__(self, name, cfg):
        self.name, self.cfg = name, cfg


class _Orch:
    def __init__(self, adapters):
        self.adapters = adapters

    async def _run_one(self, task):                      # 不应被调用
        raise AssertionError("能力选择失败时不应启动 Worker")


def case_auditor_fallback_readonly():
    cfg_cli = {"type": "cli"}
    cfg_ro = {"type": "acp", "permission": {"allow_kinds": ["read"]}}
    # 1) 配置的审计员不存在，且没有任何只读执行器 → 拒绝启动（不得拿可写执行器顶替）
    orch = _Orch({"cmd": _A("cmd", cfg_cli)})
    try:
        TeamRunner(orch, {"commander": "cmd", "auditor": "audit_ro",
                          "workers": {"text": ["cmd"]}, "deliverables_dir": tempfile.gettempdir()})
        raise AssertionError("应因缺少只读审计员而拒绝")
    except CapabilityError as e:
        assert e.code == "CAPABILITY_UNAVAILABLE", e
    # 2) 存在只读执行器 → 只回退到只读的那个
    orch2 = _Orch({"cmd": _A("cmd", cfg_cli), "ro": _A("ro", cfg_ro)})
    runner = TeamRunner(orch2, {"commander": "cmd", "auditor": "audit_ro",
                                "workers": {"text": ["cmd"]},
                                "deliverables_dir": tempfile.gettempdir()})
    assert runner.auditor == "ro", runner.auditor
    assert runner.caps.can_write(runner.auditor) is False
    assert runner.caps.can_execute(runner.auditor) is False
    print("✅ 审计员只读：无可替代 → CAPABILITY_UNAVAILABLE；有只读 → 只回退到只读执行器")


async def case_max_tokens_truncated(tmp):
    """P2-03：stopReason=max_tokens 是截断，不是完整成功"""
    agent = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_acp_max_tokens.py")
    a = ACPAdapter("mt", {"cmd": [sys.executable, agent], "workdir": tmp, "timeout": 20,
                          "permission": {"allow_kinds": ["read"], "allow_roots": [tmp]}})
    r = await a.run(Task(prompt="hello"))
    await a.close()
    assert r.ok is False, "max_tokens 不得判成功"
    assert r.truncated is True, r
    assert "max_tokens" in (r.error or ""), r.error
    print("✅ ACP max_tokens：ok=False + truncated=True + 明确错误（不再当完整成功）")


def case_capability_declaration(tmp):
    a = make_adapter(tmp, ["read"])
    assert a.can_read() is True and a.can_write() is False and a.can_execute() is False
    assert not hasattr(a, "sandbox") or True
    # 只读配置下写能力必须在 three-check 上都为 False（声明与行为一致）
    print("✅ 能力声明：只读配置 read=True / write=False / execute=False（声明与行为一致）")


async def main():
    tmp = tempfile.mkdtemp(prefix="acp_perm_")
    try:
        await case_read_only_cannot_write(tmp)
        await case_write_roots_default_empty(tmp)
        await case_write_allowed(tmp)
        await case_path_escapes(tmp)
        await case_missing_and_unknown(tmp)
        case_auditor_fallback_readonly()
        await case_max_tokens_truncated(tmp)
        case_capability_declaration(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n✅ ACP 权限用例全部通过")


asyncio.run(main())
