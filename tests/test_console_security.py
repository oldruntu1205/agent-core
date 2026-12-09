"""R2-SEC-02/03/04 企业安全边界：python tests/test_console_security.py

覆盖：
  - SSE 一次性票据（有效/重用/过期/作用域不符/伪造）
  - 控制台不再接受 URL 里的长期 token
  - 审批接口（request/approve/list）与鉴权
  - 启动门禁：企业模式配置 error → 拒绝启动；个人模式只告警
  - 配置门禁：结构化沙箱解析（子串不算）、部署验收时间戳、ACP 写根越界、审计员只读
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config_guard import audit_config, enforce_startup            # noqa: E402
from core.sse_ticket import TicketError, TicketIssuer                  # noqa: E402


def case_ticket():
    t = TicketIssuer(ttl=30)
    tk = t.issue("sse")
    t.consume(tk["ticket"], "sse")                    # 第一次成功
    try:
        t.consume(tk["ticket"], "sse")
    except TicketError as e:
        assert "一次性" in str(e), e
    else:
        raise AssertionError("票据必须一次性")
    # 作用域不符
    tk2 = t.issue("sse")
    try:
        t.consume(tk2["ticket"], "other")
    except TicketError as e:
        assert "作用域" in str(e), e
    else:
        raise AssertionError("作用域不符必须拒绝")
    # 伪造 / 篡改
    for bad in ("", "a:b:c:d", tk2["ticket"][:-1] + "x"):
        try:
            t.consume(bad, "sse")
        except TicketError:
            pass
        else:
            raise AssertionError(f"非法票据必须拒绝: {bad!r}")
    # 过期
    t2 = TicketIssuer(ttl=-1)
    tk3 = t2.issue("sse")
    try:
        t2.consume(tk3["ticket"], "sse")
    except TicketError as e:
        assert "过期" in str(e), e
    else:
        raise AssertionError("过期票据必须拒绝")
    print("✅ R2-SEC-02 SSE 票据：一次性 / 作用域 / 伪造 / 过期 全部拒绝")


def minimal_cfg(tmp, **over):
    cfg = {
        "vault": {"mode": "fs", "path": tmp, "context_budget": 1000},
        "harnesses": {},
        "router": {"default": "x"},
        "usage": {"ledger": os.path.join(tmp, "usage.jsonl")},
        "console": {"host": "127.0.0.1", "port": 8787, "token": "t" * 24},
        "team": {"commander": "x", "auditor": "y", "deliverables_dir": os.path.join(tmp, "d")},
        "context_policy": {"mode": "personal"},
    }
    cfg.update(over)
    return cfg


def case_console_endpoints():
    """用 TestClient 验证：URL token 拒绝、票据端点鉴权、审批接口。"""
    tmp = tempfile.mkdtemp(prefix="sec_console_")
    try:
        from core.console import create_app
        cfg = minimal_cfg(tmp)
        app = create_app(cfg)
        from fastapi.testclient import TestClient
        with TestClient(app) as c:
            # URL 里带 token：即使 token 正确也拒绝（长期凭证不得进 URL）
            r = c.get("/api/events", params={"token": "t" * 24})
            assert r.status_code == 401 and r.json().get("error") == "token_in_url_forbidden", r.text
            # 没有票据也拒绝
            assert c.get("/api/events").status_code == 401
            # 未带 Authorization 不能领票
            assert c.post("/api/events/ticket").status_code == 401
            r = c.post("/api/events/ticket", headers={"Authorization": "Bearer " + "t" * 24})
            assert r.status_code == 200 and r.json()["ticket"], r.text
            # 审批接口
            req = c.post("/api/approvals/request", json={"action_type": "delete_data",
                                                         "target": "archive/x"},
                         headers={"Authorization": "Bearer " + "t" * 24})
            assert req.status_code == 200, req.text
            token = req.json()["token"]
            appr = c.post(f"/api/approvals/{token}/approve", json={"approver": "human"},
                          headers={"Authorization": "Bearer " + "t" * 24})
            assert appr.status_code == 200 and appr.json()["state"] == "APPROVED", appr.text
            lst = c.get("/api/approvals", headers={"Authorization": "Bearer " + "t" * 24})
            assert any(i["token"] == token for i in lst.json()["items"]), lst.text
        print("✅ R2-SEC-02/01 控制台：token-in-URL 拒绝、领票需鉴权、审批接口可用")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_startup_gate():
    tmp = tempfile.mkdtemp(prefix="sec_start_")
    try:
        # 企业模式 + danger-full-access → 拒绝启动
        bad = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                          security={"approval": "required"},
                          harnesses={"codex": {"type": "cli", "enabled": True,
                                               "cmd": ["codex", "-s", "danger-full-access"]}})
        try:
            enforce_startup(bad)
        except SystemExit as e:
            assert "企业模式配置自检失败" in str(e), e
        else:
            raise AssertionError("企业模式危险配置必须拒绝启动")
        # 个人模式同样配置：只告警，不阻断（保持兼容）
        personal = minimal_cfg(tmp, harnesses=bad["harnesses"])
        findings = enforce_startup(personal)
        assert any(f["id"] == "D1" for f in findings)
        print("✅ R2-SEC-04 启动门禁：企业模式 error → SystemExit；个人模式仅告警")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def base_harness(**kw):
    h = {"type": "cli", "enabled": True, "cmd": ["codex", "exec", "-s", "workspace-write", "-"]}
    h.update(kw)
    return h


def case_config_structured():
    tmp = tempfile.mkdtemp(prefix="sec_cfg_")
    try:
        # 1) 子串不算沙箱：--skip-git-repo-check 里含 "-s"，但不是沙箱参数
        cfg = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                          security={"approval": "required"},
                          harnesses={"c": base_harness(
                              cmd=["codex", "exec", "--skip-git-repo-check", "-"])})
        ids = {f["id"] for f in audit_config(cfg, "enterprise") if f["level"] == "error"}
        assert "D7" in ids, ids
        # 2) 受控模式但缺 verified_at → 拒绝
        cfg2 = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                           security={"approval": "required"},
                           harnesses={"c": base_harness()})
        errs = [f for f in audit_config(cfg2, "enterprise") if f["level"] == "error"]
        assert any("verified_at" in f["message"] for f in errs), errs
        # 3) 配了 sandbox.mode 与命令行不一致 → 拒绝
        cfg3 = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                           security={"approval": "required"},
                           harnesses={"c": base_harness(
                               sandbox={"mode": "read-only", "verified_at": "2026-12-10T00:00:00"})})
        errs3 = [f for f in audit_config(cfg3, "enterprise") if f["level"] == "error"]
        assert any("不一致" in f["message"] for f in errs3), errs3
        # 4) ACP write_roots 不在 allow_roots 内 → 拒绝
        cfg4 = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                           security={"approval": "required"},
                           harnesses={"a": {"type": "acp", "enabled": True, "cmd": ["x"],
                                            "sandbox": {"mode": "workspace-write",
                                                        "verified_at": "2026-12-10T00:00:00"},
                                            "permission": {"allow_kinds": ["read", "edit"],
                                                           "allow_roots": ["/srv/ro"],
                                                           "write_roots": ["/srv/rw"]}}})
        errs4 = [f for f in audit_config(cfg4, "enterprise") if f["level"] == "error"]
        assert any("write_roots" in f["message"] for f in errs4), errs4
        # 4b) 可写 ACP 缺 sandbox.mode → 拒绝（不能默认按 workspace-write 放行）
        cfg4b = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                            security={"approval": "required"},
                            harnesses={"a": {"type": "acp", "enabled": True, "cmd": ["x"],
                                             "permission": {"allow_kinds": ["read", "edit"],
                                                            "allow_roots": ["/srv/ro"],
                                                            "write_roots": ["/srv/ro/x"]}}})
        errs4b = [f for f in audit_config(cfg4b, "enterprise") if f["level"] == "error"]
        assert any("sandbox.mode" in f["message"] for f in errs4b), errs4b
        # 5) 审计员可写 → 拒绝（企业）
        cfg5 = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                           security={"approval": "required"},
                           harnesses={"c": base_harness(
                               sandbox={"mode": "workspace-write",
                                        "verified_at": "2026-12-10T00:00:00"})})
        cfg5["team"] = dict(cfg5["team"], auditor="c")
        errs5 = [f for f in audit_config(cfg5, "enterprise") if f["level"] == "error"]
        assert any(f["id"] == "D6" for f in errs5), errs5
        # 6) 企业模式缺 approval: required → 拒绝
        cfg6 = minimal_cfg(tmp, context_policy={"mode": "enterprise"},
                           harnesses={"c": base_harness(
                               sandbox={"mode": "workspace-write",
                                        "verified_at": "2026-12-10T00:00:00"})})
        errs6 = [f for f in audit_config(cfg6, "enterprise") if f["level"] == "error"]
        assert any(f["id"] == "D3" for f in errs6), errs6
        print("✅ R2-SEC-03/04 配置门禁：结构化解析、verified_at、模式一致、写根越界、审计员、审批开关")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def case_sandbox_write_root_boundary():
    """L1 反例：写根必须真的在读根**内**（前缀相同不算）。"""
    tmp = tempfile.mkdtemp(prefix="sec_wr_")
    try:
        from core.sandbox import deployment_check
        base = os.path.join(tmp, "srv")
        os.makedirs(os.path.join(base, "work"), exist_ok=True)
        os.makedirs(os.path.join(base, "work-other"), exist_ok=True)
        ro = os.path.join(base, "work")
        rw = os.path.join(base, "work-other")
        ok = {"type": "acp", "permission": {"allow_roots": [ro], "write_roots": [rw]},
              "sandbox": {"mode": "workspace-write", "verified_at": "2026-12-10T00:00:00"}}
        v = deployment_check(ok)
        assert v["ok"] is False and "不在 allow_roots" in v["reason"], v
        # 穿越
        bad2 = {"type": "acp", "permission": {"allow_roots": [ro],
                                             "write_roots": [os.path.join(ro, "..", "work-other")]},
                "sandbox": {"mode": "workspace-write", "verified_at": "2026-12-10T00:00:00"}}
        assert deployment_check(bad2)["ok"] is False
        # 链接越界（有权限时）
        link = os.path.join(ro, "link")
        made = False
        try:
            os.symlink(rw, link, target_is_directory=True)
            made = True
        except (OSError, NotImplementedError):
            made = False
        if made:
            bad3 = {"type": "acp", "permission": {"allow_roots": [ro],
                                                 "write_roots": [os.path.join(link, "x")]},
                    "sandbox": {"mode": "workspace-write", "verified_at": "2026-12-10T00:00:00"}}
            assert deployment_check(bad3)["ok"] is False, "符号链接越界必须拒绝"
        # 真正在内部：允许
        good = {"type": "acp",
                "permission": {"allow_roots": [ro], "write_roots": [os.path.join(ro, "sub")]},
                "sandbox": {"mode": "workspace-write", "verified_at": "2026-12-10T00:00:00"}}
        assert deployment_check(good)["ok"] is True, deployment_check(good)
        print("✅ R2-SEC-03 写根边界：同名前缀目录 / .. / 符号链接越界均拒绝，真正子目录放行")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_ticket_pool_capacity():
    """L1 反例：票据池满时不得删除未过期记录（否则可重放）。"""
    t = TicketIssuer(ttl=60, max_used=3)
    tickets = [t.issue("sse") for _ in range(3)]
    for tk in tickets:
        t.consume(tk["ticket"], "sse")
    # 池满：拒绝签发，而不是删掉已用记录
    try:
        t.issue("sse")
    except TicketError as e:
        assert "池满" in str(e) or "拒绝" in str(e), e
    else:
        raise AssertionError("池满时必须拒绝签发")
    # 已用票据仍然不能重放
    for tk in tickets:
        try:
            t.consume(tk["ticket"], "sse")
        except TicketError:
            pass
        else:
            raise AssertionError("已用票据在池满后仍可重放")
    # 过期后可清理并继续签发
    t2 = TicketIssuer(ttl=-1, max_used=2)
    tk = t2.issue("sse")
    try:
        t2.consume(tk["ticket"], "sse")
    except TicketError:
        pass
    t2.issue("sse")            # 过期条目被清理，可以继续签发
    # 预签发绕过：容量 1，先签发 2 张再兑换，第二张必须在兑换侧被拒
    t3 = TicketIssuer(ttl=60, max_used=1)
    a, b = t3.issue("sse"), t3.issue("sse")
    t3.consume(a["ticket"], "sse")
    try:
        t3.consume(b["ticket"], "sse")
    except TicketError as e:
        assert "池" in str(e) or "满" in str(e), e
    else:
        raise AssertionError("兑换侧必须守容量（预签发不能绕过上限）")
    print("✅ R2-SEC-02 票据池：满则拒签/拒兑（不删未过期记录），已用票据不可重放")


def case_ticket_expiry_boundary():
    """L1 反例：now == exp 时既接受票据又清理已用记录 → 可重放。统一为 now >= exp。"""
    now = [1000.0]
    t = TicketIssuer(ttl=10, max_used=10, clock=lambda: now[0])
    tk = t.issue("sse")                     # exp = 1010
    now[0] = 1009.0                         # 到期前
    t.consume(tk["ticket"], "sse")
    now[0] = 1010.0                         # 恰好到期
    try:
        t.consume(tk["ticket"], "sse")
    except TicketError as e:
        assert "过期" in str(e) or "已使用" in str(e), e
    else:
        raise AssertionError("now == exp 时不得接受票据（否则可重放）")
    # 到期后清理并允许继续签发
    now[0] = 1011.0
    t.issue("sse")
    print("✅ R2-SEC-02 到期边界：now == exp 即拒绝；到期后清理不影响新票据")

def main():
    case_ticket()
    case_console_endpoints()
    case_startup_gate()
    case_config_structured()
    case_sandbox_write_root_boundary()
    case_ticket_pool_capacity()
    case_ticket_expiry_boundary()
    print("\n✅ R2-SEC-01..04 企业安全边界用例全部通过")


main()
