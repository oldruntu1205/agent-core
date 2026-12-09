"""R2-SEC-01 人工审批链：python tests/test_approval_policy.py

覆盖状态机、绑定、一次性、过期、拒绝/撤销，以及"归档淘汰必须审批"的集成点。
"""
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import archive                                             # noqa: E402
from core.approval import (ApprovalDenied, ApprovalRequired,          # noqa: E402
                           ApprovalStore, HIGH_RISK_ACTIONS)

DAY = 86400


def store(tmp, required=True):
    cfg = {"security": {"approval": "required" if required else "optional",
                        "approval_store": os.path.join(tmp, "approvals.jsonl")}}
    return ApprovalStore(cfg)


def case_happy_path():
    tmp = tempfile.mkdtemp(prefix="appr_ok_")
    try:
        s = store(tmp)
        rec = s.request(action_type="delete_data", target="archive/2026/run-a.tar.gz",
                        harness="archivectl", scope="archive-evict", task_id="t-1", ttl=600)
        assert rec["state"] == "PENDING_APPROVAL" and rec["high_risk"] is True
        s.approve(rec["token"], "human:ajie")
        done = s.consume(rec["token"], action_type="delete_data",
                         target="archive/2026/run-a.tar.gz", harness="archivectl",
                         scope="archive-evict")
        assert done["state"] == "COMPLETED" and done["consumed"] is True
        # 一次性：再消费必须拒绝
        try:
            s.consume(rec["token"])
        except ApprovalDenied as e:
            assert "一次性" in str(e) or "未获批" in str(e), e
        else:
            raise AssertionError("同一审批不得执行两次")
        # 重启后可重放
        s2 = store(tmp)
        assert s2.get(rec["token"])["state"] == "COMPLETED"
        print("✅ 审批 happy path：REQUESTED→APPROVED→EXECUTING→COMPLETED，一次性且可重放")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_binding():
    tmp = tempfile.mkdtemp(prefix="appr_bind_")
    try:
        s = store(tmp)
        rec = s.request(action_type="deploy_prod", target="prod:btc5m", harness="codex",
                        scope="deploy", ttl=600)
        s.approve(rec["token"], "human:ajie")
        bad = [("action_type", "delete_data"), ("target", "prod:other"),
               ("harness", "deepseek"), ("scope", "other")]
        for field, value in bad:
            kwargs = {field: value}
            try:
                s.consume(rec["token"], **kwargs)
            except ApprovalDenied as e:
                assert "绑定不一致" in str(e), e
            else:
                raise AssertionError(f"绑定不符（{field}）仍被执行")
        # 绑定全部一致才执行
        s.consume(rec["token"], action_type="deploy_prod", target="prod:btc5m",
                  harness="codex", scope="deploy")
        print("✅ 审批绑定：action/target/harness/scope 任一不符即拒绝")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_expire_reject_revoke():
    tmp = tempfile.mkdtemp(prefix="appr_state_")
    try:
        s = store(tmp)
        rec = s.request(action_type="delete_data", target="x", ttl=-1)   # 立即过期
        assert s.get(rec["token"])["state"] == "EXPIRED"
        try:
            s.approve(rec["token"], "human")
        except ApprovalDenied as e:
            assert "EXPIRED" in str(e), e
        else:
            raise AssertionError("过期审批不得批准")

        rec2 = s.request(action_type="delete_data", target="y", ttl=600)
        s.reject(rec2["token"], "human", reason="不允许")
        try:
            s.consume(rec2["token"])
        except ApprovalDenied as e:
            assert "REJECTED" in str(e), e
        else:
            raise AssertionError("被拒绝的审批不得执行")

        rec3 = s.request(action_type="delete_data", target="z", ttl=600)
        s.approve(rec3["token"], "human")
        s.revoke(rec3["token"], "human")
        try:
            s.consume(rec3["token"])
        except ApprovalDenied as e:
            assert "CANCELLED" in str(e), e
        else:
            raise AssertionError("撤销后的审批不得执行")
        print("✅ 审批终态：EXPIRED / REJECTED / CANCELLED 均不可执行")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_require_gate():
    tmp = tempfile.mkdtemp(prefix="appr_gate_")
    try:
        s = store(tmp, required=True)
        try:
            s.require(None, action_type="delete_data", target="archive/x")
        except ApprovalRequired as e:
            assert e.code == "APPROVAL_REQUIRED" and "需要人工审批" in str(e), e
        else:
            raise AssertionError("无 token 的高风险操作必须拒绝")
        # 个人模式（optional）不阻断，但也不伪造"已审批"
        s2 = store(tmp, required=False)
        r = s2.require(None, action_type="delete_data", target="x")
        assert r["state"] == "NOT_REQUIRED"
        print("✅ 高风险门：required 时无 token 拒绝；optional 时标记 NOT_REQUIRED（不冒充已审批）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def make_pack(tmp, rid, age=45):
    root = os.path.join(tmp, "archive")
    d = os.path.join(root, "2026", rid)
    os.makedirs(d)
    with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
        f.write("待淘汰" * 500)
    if age:
        ts = time.time() - age * DAY
        os.utime(d, (ts, ts))
    return root


def case_archive_evict_requires_approval():
    tmp = tempfile.mkdtemp(prefix="appr_arch_")
    try:
        root = make_pack(tmp, "run-a")
        cfg = {"deliverables_dir": tmp,
               "archive": {"max_mb": 0, "compress_after_days": 30},
               "security": {"approval": "required",
                            "approval_store": os.path.join(tmp, "approvals.jsonl")}}
        archive.govern(cfg, apply=True)            # 打包
        total = archive.dir_bytes(root)
        cfg_evict = {"deliverables_dir": tmp,
                     "archive": {"max_mb": (total - 1) / (1024 * 1024),
                                 "compress_after_days": 30,
                                 "evict": True, "evict_requires_commit": False},
                     "security": cfg["security"]}
        res = archive.govern(cfg_evict, apply=True)
        assert len(archive.list_packs(root)) == 1, "未审批不得删除归档包"
        assert any("需要人工审批" in w for w in res["warnings"]), res["warnings"]

        s = ApprovalStore(cfg_evict)
        rel = archive.list_packs(root)[0]["rel"]
        rec = s.request(action_type="delete_data", target=f"archive/{rel}",
                        scope="archive-evict", ttl=600)
        s.approve(rec["token"], "human:ajie")
        cfg_ok = dict(cfg_evict)
        cfg_ok["security"] = dict(cfg["security"], approval_token=rec["token"])
        res2 = archive.govern(cfg_ok, apply=True)
        assert any(a["action"] == "evict" for a in res2["actions"]), res2["actions"]
        assert not archive.list_packs(root), "获批后应完成淘汰"
        print("✅ 归档淘汰集成：未审批→不删并提示；获批（绑定 target）→只删一次")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_high_risk_actions():
    assert "delete_data" in HIGH_RISK_ACTIONS and "deploy_prod" in HIGH_RISK_ACTIONS
    assert "publish_remote" in HIGH_RISK_ACTIONS
    print(f"✅ 高风险动作清单：{sorted(HIGH_RISK_ACTIONS)}")


def main():
    case_happy_path()
    case_binding()
    case_expire_reject_revoke()
    case_require_gate()
    case_archive_evict_requires_approval()
    case_high_risk_actions()
    print("\n✅ R2-SEC-01 审批链用例全部通过")


main()
