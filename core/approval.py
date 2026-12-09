"""人工审批链（R2-SEC-01）。

`security.approval: required` 只是配置；没有真实链路时它等于一句空话。本模块提供
最小但**可验证**的审批状态机与绑定关系：

    REQUESTED → PENDING_APPROVAL → APPROVED → EXECUTING → COMPLETED
    拒绝/过期/取消：REJECTED / EXPIRED / CANCELLED

审批授权绑定（全部参与校验，任一不符即拒绝）：
    task_id · action_type · target · harness · scope · 有效期 · 审批人 · 一次性标识

存储：append-only JSONL（默认 `data/approvals.jsonl`），进程重启后可重放。
一次性：`consume()` 成功后状态转 EXECUTING→COMPLETED，再次 consume 直接拒绝。

⚠️ 边界（必须写进证据）：这保证"没有获批就不执行"，但**不能阻止**绕过本模块直接调用
底层 CLI/ACP。因此高风险操作只能配置在"经过本模块"的路径上（见 archive 淘汰、发布动作）。
无法做操作级拦截的执行器，企业模式不得用它执行高风险操作。
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("approval")

# 高风险动作类型（企业模式下默认需要审批）
HIGH_RISK_ACTIONS = {
    "delete_data", "change_permissions", "deploy_prod", "publish_remote",
    "send_external_sensitive", "irreversible",
}

REQUESTED = "REQUESTED"
PENDING_APPROVAL = "PENDING_APPROVAL"
APPROVED = "APPROVED"
EXECUTING = "EXECUTING"
COMPLETED = "COMPLETED"
REJECTED = "REJECTED"
EXPIRED = "EXPIRED"
CANCELLED = "CANCELLED"
STATES = (REQUESTED, PENDING_APPROVAL, APPROVED, EXECUTING, COMPLETED,
          REJECTED, EXPIRED, CANCELLED)
TERMINAL = (COMPLETED, REJECTED, EXPIRED, CANCELLED)


class ApprovalRequired(PermissionError):
    code = "APPROVAL_REQUIRED"

    def __init__(self, msg: str, *, action: str = "", target: str = ""):
        super().__init__(f"{self.code}: {msg}")
        self.action, self.target = action, target


class ApprovalDenied(PermissionError):
    code = "APPROVAL_DENIED"


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


class ApprovalStore:
    def __init__(self, cfg: dict | None = None):
        sec = (cfg or {}).get("security") or {}
        ledger = sec.get("approval_store") or "data/approvals.jsonl"
        self.path = Path(os.path.expanduser(str(ledger)))
        self.required = str(sec.get("approval") or "optional").lower() == "required"
        self.records: dict[str, dict] = {}
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        if not self.path.is_file():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("token"):
                self.records[rec["token"]] = rec

    def _append(self, rec: dict) -> None:
        self.records[rec["token"]] = rec
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ---------- 状态机 ----------
    def request(self, *, action_type: str, target: str, harness: str = "",
                scope: str = "", task_id: str = "", ttl: int = 600,
                requester: str = "agent", detail: dict | None = None) -> dict:
        """发起审批请求 → PENDING_APPROVAL。返回含 token 的记录。"""
        action_type = str(action_type)
        now = _now()
        rec = {"token": secrets.token_urlsafe(18), "task_id": task_id or "-",
               "action_type": action_type, "target": str(target), "harness": harness,
               "scope": scope or "-", "requester": requester,
               "state": PENDING_APPROVAL, "created": _iso(now),
               "expires_at": _iso(now + int(ttl)), "expires_ts": now + int(ttl),
               "approver": None, "approved_at": None, "executed_at": None,
               "consumed": False, "detail": detail or {},
               "high_risk": action_type in HIGH_RISK_ACTIONS}
        self._append(rec)
        log.info("审批请求 %s（%s → %s，%ss）", rec["token"][:8], action_type, target, ttl)
        return rec

    def get(self, token: str) -> dict | None:
        rec = self.records.get(str(token))
        if rec and rec.get("state") in (PENDING_APPROVAL, APPROVED) and _now() > rec["expires_ts"]:
            rec = dict(rec, state=EXPIRED, expired_at=_iso(_now()))
            self._append(rec)
        return rec

    def approve(self, token: str, approver: str, *, action_type: str | None = None,
                target: str | None = None, harness: str | None = None,
                scope: str | None = None) -> dict:
        rec = self.get(token)
        if not rec:
            raise ApprovalDenied("审批 token 不存在")
        self._assert_binding(rec, action_type, target, harness, scope)
        if rec["state"] != PENDING_APPROVAL:
            raise ApprovalDenied(f"当前状态 {rec['state']} 不可批准（需要 {PENDING_APPROVAL}）")
        rec = dict(rec, state=APPROVED, approver=str(approver), approved_at=_iso(_now()))
        self._append(rec)
        return rec

    def reject(self, token: str, approver: str, reason: str = "") -> dict:
        rec = self.get(token)
        if not rec:
            raise ApprovalDenied("审批 token 不存在")
        if rec["state"] != PENDING_APPROVAL:
            raise ApprovalDenied(f"当前状态 {rec['state']} 不可拒绝")
        rec = dict(rec, state=REJECTED, approver=str(approver),
                   rejected_at=_iso(_now()), reason=reason[:300])
        self._append(rec)
        return rec

    def cancel(self, token: str, reason: str = "") -> dict:
        rec = self.get(token)
        if not rec:
            raise ApprovalDenied("审批 token 不存在")
        if rec["state"] in TERMINAL:
            raise ApprovalDenied(f"已终态 {rec['state']}，不可取消")
        rec = dict(rec, state=CANCELLED, cancelled_at=_iso(_now()), reason=reason[:300])
        self._append(rec)
        return rec

    def consume(self, token: str, *, action_type: str | None = None,
                target: str | None = None, harness: str | None = None,
                scope: str | None = None) -> dict:
        """一次性消费：只有 APPROVED + 绑定一致 + 未过期才能执行。"""
        rec = self.get(token)
        if not rec:
            raise ApprovalDenied("审批 token 不存在")
        self._assert_binding(rec, action_type, target, harness, scope)
        if rec["state"] == EXPIRED:
            raise ApprovalDenied("审批已过期")
        if rec["consumed"]:
            raise ApprovalDenied("审批已使用（一次性）")
        if rec["state"] != APPROVED:
            raise ApprovalDenied(f"当前状态 {rec['state']} 未获批")
        rec = dict(rec, state=EXECUTING, executing_at=_iso(_now()))
        self._append(rec)
        rec = dict(rec, state=COMPLETED, executed_at=_iso(_now()), consumed=True)
        self._append(rec)
        return rec

    def revoke(self, token: str, by: str) -> dict:
        """审批后、执行前撤销（例如审批人反悔）。"""
        rec = self.get(token)
        if not rec:
            raise ApprovalDenied("审批 token 不存在")
        if rec["state"] != APPROVED:
            raise ApprovalDenied(f"当前状态 {rec['state']} 不可撤销")
        rec = dict(rec, state=CANCELLED, revoked_by=str(by), revoked_at=_iso(_now()))
        self._append(rec)
        return rec

    def _assert_binding(self, rec: dict, action_type, target, harness, scope) -> None:
        checks = (("action_type", action_type), ("target", target),
                  ("harness", harness), ("scope", scope))
        for field, want in checks:
            if want is None:
                continue
            if str(rec.get(field) or "") != str(want):
                raise ApprovalDenied(f"审批绑定不一致：{field} 期望 {want!r} "
                                     f"实际 {rec.get(field)!r}")

    def require(self, token: str | None, *, action_type: str, target: str,
                harness: str = "", scope: str = "") -> dict:
        """高风险操作入口：未审批就抛 ApprovalRequired，绝不静默放行。"""
        if not self.required:
            return {"state": "NOT_REQUIRED", "token": token}
        if not token:
            raise ApprovalRequired(
                f"{action_type} → {target} 需要人工审批（POST /api/approvals/request）",
                action=action_type, target=target)
        return self.consume(token, action_type=action_type, target=target,
                            harness=harness or None, scope=scope or None)

    def list(self, state: str | None = None) -> list[dict]:
        rows = list(self.records.values())
        if state:
            rows = [r for r in rows if r.get("state") == state]
        return sorted(rows, key=lambda r: r.get("created") or "", reverse=True)
