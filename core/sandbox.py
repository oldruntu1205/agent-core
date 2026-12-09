"""沙箱模式的结构化识别与部署核验（R2-SEC-03）。

为什么不能"字符串包含"：`"-s" in "--skip-git-repo-check"` 为真（子串），
`"workspace-write" in cmd` 也可能出现在注释、路径或无关参数里。配置门禁如果按子串判断，
就等于**用参数长得像**代替**隔离真的生效**。

本模块只做两件事：

  1. `parse_cmd(cmd)`：结构化解析命令数组，得出 `sandbox_mode` 与 `workdir_arg`。
     只认明确的参数位（`-s VALUE` / `--sandbox VALUE` / `--sandbox=VALUE`），
     其余一律 `unspecified`；无法识别的值 → `unknown`（比"当作安全"更保守）。
  2. `deployment_check(cfg_harness)`：企业模式下的部署验收检查。除了模式合法，
     还要求配置里带 `sandbox.verified_at`（部署时人工/脚本跑完隔离验证后写入的时间戳）。
     **没有这个时间戳就当没验证过**，企业模式拒绝启动该执行器。

⚠️ 边界：本模块不做真实隔离验证（那需要 OS 容器/受限用户/ACL）。它只保证
"配置声明与参数一致"和"部署验收记录存在"，不能替代 `tests/` 里的真实行为验证，
更不能宣称"A 参数存在 ⇒ 已沙箱"。
"""
from __future__ import annotations

SAFE_MODES = ("read-only", "workspace-write")
DANGEROUS_MODES = ("danger-full-access", "bypass", "yolo")
ALL_MODES = SAFE_MODES + DANGEROUS_MODES


def parse_cmd(cmd) -> dict:
    """结构化解析命令数组 → {mode, source}。

    mode ∈ read-only | workspace-write | danger-full-access | bypass | yolo | unknown | unspecified
    """
    parts = [str(x) for x in (cmd or [])]
    found = None
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok in ("-s", "--sandbox"):
            found = parts[i + 1] if i + 1 < len(parts) else "unknown"
            i += 2
            continue
        if tok.startswith("--sandbox="):
            found = tok.split("=", 1)[1]
        i += 1
    if found is None:
        return {"mode": "unspecified", "source": None}
    mode = found.strip().lower()
    if mode in ALL_MODES:
        return {"mode": mode, "source": "flag"}
    return {"mode": "unknown", "source": mode}


def is_safe(mode: str | None) -> bool:
    return (mode or "").lower() in SAFE_MODES


def deployment_check(harness_cfg: dict) -> dict:
    """企业模式下的执行器沙箱验收。

    返回 {"ok": bool, "mode": str, "reason": str, "verified_at": str|None}
    - CLI：必须能解析出 SAFE_MODES 之一，且 `sandbox.verified_at` 存在。
    - ACP：客户端授权不是 OS 沙箱；企业模式要求执行器本身声明受限内核
      （`sandbox.mode` 同样要求）+ 写入白名单不得为空且必须是读白名单子集。
    """
    cfg = harness_cfg or {}
    typ = cfg.get("type")
    declared = (cfg.get("sandbox") or {})
    verified_at = declared.get("verified_at")
    mode = str(declared.get("mode") or "").lower()

    if typ == "cli":
        parsed = parse_cmd(cfg.get("cmd"))["mode"]
        # 配置声明与命令行必须一致（防止"配置写 workspace-write、实际 danger-full-access"）
        if mode and mode != parsed:
            return {"ok": False, "mode": parsed, "verified_at": verified_at,
                    "reason": f"配置 sandbox.mode={mode} 与命令行解析结果 {parsed} 不一致"}
        effective = mode or parsed
        if not is_safe(effective):
            return {"ok": False, "mode": effective, "verified_at": verified_at,
                    "reason": f"沙箱模式 {effective} 不是受控模式（需要 read-only/workspace-write）"}
        if not verified_at:
            return {"ok": False, "mode": effective, "verified_at": None,
                    "reason": "缺少 sandbox.verified_at：部署时未做隔离验收，禁止企业启用"}
        return {"ok": True, "mode": effective, "verified_at": verified_at, "reason": ""}

    if typ == "acp":
        perm = cfg.get("permission") or {}
        writes = list(perm.get("write_roots") or [])
        reads = list(perm.get("allow_roots") or [])
        if not reads:
            return {"ok": False, "mode": mode or "read-only", "verified_at": verified_at,
                    "reason": "ACP 执行器缺少 allow_roots"}
        if writes:
            # 可写 ACP 必须**显式声明**受控模式：客户端授权不等于 OS 沙箱，
            # 缺 mode 时不能默认按 workspace-write 放行（L1 反例）
            if not mode:
                return {"ok": False, "mode": "unspecified", "verified_at": verified_at,
                        "reason": "可写 ACP 执行器必须显式声明 sandbox.mode"
                                  "（read-only / workspace-write）"}
            if not is_safe(mode):
                return {"ok": False, "mode": mode, "verified_at": verified_at,
                        "reason": f"ACP 执行器声明的沙箱模式 {mode} 不受控"}
        elif mode and not is_safe(mode):
            return {"ok": False, "mode": mode, "verified_at": verified_at,
                    "reason": f"ACP 执行器声明的沙箱模式 {mode} 不受控"}
        # 写根必须真的落在**某个读根之内**（规范化真实路径 + 目录边界）。
        # 不能用字符串前缀：`/srv/work` 与 `/srv/work-other` 前缀相同但互不包含
        # （L1 反例；路径模块已处理 realpath / normcase / 符号链接）。
        from core import paths as pathsec
        read_dirs = [pathsec.resolve_user_path(r) for r in reads]
        outside = []
        for w in writes:
            try:
                real_w = pathsec.resolve_user_path(w)
            except (OSError, ValueError):
                outside.append(w)
                continue
            if not any(pathsec.is_inside(r, real_w) for r in read_dirs):
                outside.append(w)
        if outside:
            return {"ok": False, "mode": mode or "unknown", "verified_at": verified_at,
                    "reason": f"write_roots 不在 allow_roots 内（含前缀/穿越/链接越界）：{outside[:3]}"}
        if not writes:
            # 只读 ACP：允许（没有写能力）
            return {"ok": True, "mode": mode or "read-only", "verified_at": verified_at,
                    "reason": ""}
        if not verified_at:
            return {"ok": False, "mode": mode or "unknown", "verified_at": None,
                    "reason": "可写 ACP 执行器缺少 sandbox.verified_at"}
        return {"ok": True, "mode": mode or "workspace-write", "verified_at": verified_at,
                "reason": ""}

    # http_openai 等纯文本执行器：无本地文件系统能力，按"无沙箱需求"处理
    return {"ok": True, "mode": "n/a", "verified_at": verified_at, "reason": ""}
