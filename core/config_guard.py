"""生产配置安全基线自检（阶段 D）。

把"配置层面的安全要求"做成**可执行检查**，而不是文档里的口号：

  D1  danger-full-access 不得作为企业生产的推荐默认值
  D2  个人开发模式 / 企业生产模式必须显式区分（context_policy.mode）
  D3  企业模式启用最小权限、工作区隔离与必要的人工审批
  D4  控制台远程访问必须鉴权（非回环地址 + 足够强的 token）
  D5  Token 不得进入日志、备份、交付物与持久化 URL
  D6  审计员权限不得高于其职责所需（只读）
  D7  无法建立安全边界时，禁止降级至无沙箱运行

用法：
    python -m core.config_guard            # 检查 config.yaml
    python -m core.config_guard config.example.yaml --mode personal
    from core.config_guard import audit_config; audit_config(cfg)
返回 findings 列表（每项 {id, level, message}）；error 会阻止企业模式启动。
"""
from __future__ import annotations

import sys

from core.capability import adapter_caps
from core.context_policy import ContextPolicy

PERSONAL = "personal"
ENTERPRISE = "enterprise"

# 常见沙箱/隔离参数（出现任一即认为该 CLI 执行器不是"无沙箱裸跑"）
SANDBOX_FLAGS = ("-s", "--sandbox", "workspace-write", "read-only", "bwrap", "firejail",
                 "docker", "container", "nsjail")


def _harness_cfgs(cfg: dict) -> dict:
    return {n: c for n, c in (cfg.get("harnesses") or {}).items()
            if isinstance(c, dict) and c.get("enabled")}


def _has_sandbox_flag(cmd) -> bool:
    parts = [str(x) for x in (cmd or [])]
    return any(flag in parts or any(flag in p for p in parts) for flag in SANDBOX_FLAGS)


def audit_config(cfg: dict, mode: str | None = None) -> list[dict]:
    """返回 findings；level=error 表示该配置不得用于企业生产。"""
    out: list[dict] = []

    def add(cid: str, level: str, message: str) -> None:
        out.append({"id": cid, "level": level, "message": message})

    cp = cfg.get("context_policy") or {}
    mode = (mode or cp.get("mode") or PERSONAL).strip().lower()
    if mode not in (PERSONAL, ENTERPRISE):
        add("D2", "error", f"context_policy.mode={mode!r} 非法（只认 personal/enterprise）")
        mode = PERSONAL
    if not cp:
        add("D2", "warn", "未声明 context_policy：按个人模式（沿用旧注入规则）运行，"
                          "企业部署请显式配置 mode: enterprise")

    # D1 / D7：沙箱模式必须**结构化解析**，且企业模式要求部署验收记录
    from core.sandbox import deployment_check, parse_cmd
    for name, hc in _harness_cfgs(cfg).items():
        cmd = hc.get("cmd") or []
        parsed = parse_cmd(cmd)["mode"]
        if parsed in ("danger-full-access", "bypass", "yolo"):
            add("D1", "error" if mode == ENTERPRISE else "warn",
                f"harness {name} 的沙箱模式解析为 {parsed}（不给执行器加沙箱）；"
                f"企业生产必须改为 read-only / workspace-write")
        elif parsed == "unknown":
            add("D7", "error" if mode == ENTERPRISE else "warn",
                f"harness {name} 的沙箱参数无法识别为受控模式（unknown）；"
                f"企业模式不得使用未经验证的沙箱配置")
        elif parsed == "unspecified" and hc.get("type") == "cli":
            add("D7", "error" if mode == ENTERPRISE else "warn",
                f"harness {name} 是 CLI 执行器但命令里没有可识别的沙箱参数；"
                f"无法建立安全边界时不得降级为无沙箱运行")
        if mode == ENTERPRISE:
            verdict = deployment_check(hc)
            if not verdict["ok"]:
                add("D7", "error", f"harness {name} 沙箱验收未通过：{verdict['reason']}")

    if mode == ENTERPRISE:
        approval = (cfg.get("console") or {}).get("approval") or (cfg.get("security") or {}).get("approval")
        if not approval or str(approval).lower() != "required":
            add("D3", "error", "企业模式必须开启 security.approval: required"
                               "（人工审批链见 core/approval.py）")
        # 高风险动作依赖审批链；审批链不可用时不得声称已受控
        try:
            from core.approval import ApprovalStore
            ApprovalStore(cfg)
        except Exception as e:                      # 存储不可写等问题 → 不能启用
            add("D3", "error", f"审批链初始化失败：{type(e).__name__}: {e}")

    # D4：控制台远程访问鉴权
    console = cfg.get("console") or {}
    host = str(console.get("host") or "127.0.0.1")
    token = str(console.get("token") or "")
    if host not in ("127.0.0.1", "localhost", "::1") and len(token) < 16:
        add("D4", "error", f"控制台监听 {host} 但 token 缺失或过短（<16），等同无鉴权")

    # D5：token 不得出现在 URL 里
    for key, value in _walk(cfg):
        if isinstance(value, str) and "token=" in value.lower():
            add("D5", "warn", f"{key} 的值里出现 token= 查询串："
                              f"URL 会进日志/备份/浏览器历史，改用请求头传递")

    # D6：审计员必须只读
    team = cfg.get("team") or {}
    auditor = team.get("auditor")
    if auditor and auditor in (cfg.get("harnesses") or {}):
        caps = adapter_caps(type("A", (), {"cfg": cfg["harnesses"][auditor]})())
        if "write" in caps or "exec" in caps:
            add("D6", "error" if mode == ENTERPRISE else "warn",
                f"team.auditor={auditor} 具备写/执行能力（caps={sorted(caps)}）；"
                f"审计员权限不得高于其职责所需")

    # D2（企业）：第三方模型必须落在受限信任域
    policy = ContextPolicy(cp, legacy_inject=(cfg.get("vault") or {}).get("inject") or {},
                           harness_types={n: c.get("type") for n, c in _harness_cfgs(cfg).items()})
    if mode == ENTERPRISE:
        for name, hc in _harness_cfgs(cfg).items():
            if hc.get("type") == "http_openai" and policy.trust(name) != "restricted":
                add("D2", "error",
                    f"企业模式下 harness {name}（http_openai，会把 prompt 发到第三方）"
                    f"被声明为 trusted；应设为 restricted 或关闭")
    return out


def _walk(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{prefix}[{i}]")
    else:
        yield prefix, obj


def enforce_startup(cfg: dict, *, logger=None) -> list[dict]:
    """启动期强制门禁（R2-SEC-04）：企业模式下有 error 就**拒绝启动**。

    不接受任何环境变量开关来跳过 —— 生产门禁不能靠环境变量变成摆设。
    个人模式保持兼容：只记录告警。
    """
    mode = str((cfg.get("context_policy") or {}).get("mode") or PERSONAL).lower()
    findings = audit_config(cfg, mode=mode)
    errors = [f for f in findings if f["level"] == "error"]
    warns = [f for f in findings if f["level"] != "error"]
    if logger is not None:
        for f in warns:
            logger.warning("[config] %s", format_findings([f]))
    if errors and mode == ENTERPRISE:
        msg = ("⛔ 企业模式配置自检失败，拒绝启动：\n"
               + format_findings(errors)
               + "\n（修正配置后重试；不允许通过环境变量绕过生产门禁）")
        raise SystemExit(msg)
    return findings


def format_findings(findings: list[dict]) -> str:
    if not findings:
        return "✅ 配置安全基线自检：无发现"
    lines = []
    for f in findings:
        icon = "⛔" if f["level"] == "error" else "⚠"
        lines.append(f"{icon} [{f['id']}] {f['message']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from core.stdio import utf8_stdio
    utf8_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    path = "config.yaml"
    mode = None
    if argv and not argv[0].startswith("-"):
        path = argv.pop(0)
    if "--mode" in argv:
        mode = argv[argv.index("--mode") + 1]
    from core.orchestrator import load_config
    findings = audit_config(load_config(path), mode=mode)
    print(format_findings(findings))
    return 1 if any(f["level"] == "error" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
