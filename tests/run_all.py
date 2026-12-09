"""一键门禁：python tests/run_all.py

跑齐所有离线用例 + 归档账本校验 + 备份密钥/体积自检：
  1. tests/*.py           全部用例（子进程，互不污染）
  2. archivectl --verify  归档包与账本 sha256 一致
  3. backup --check       密钥（含包内、含待推送提交）与体积
  4. config_guard         配置安全基线（个人模式：只告警不拦）

退出码：0 全绿；非 0 = 有失败项，逐条列出。

注意：Windows 控制台默认 GBK，输出 ✅/⛔ 会 UnicodeEncodeError（2026-12 实测把门禁直接
打成 exit=1）。这里显式把 stdout/stderr 切到 UTF-8，保证"门禁失败"只代表真的有用例失败。
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CASES = [
    # —— V0.2.0 既有 7 组 ——
    "test_acp.py", "test_archive.py", "test_backup.py", "test_console_bind.py",
    "test_team.py", "test_vault_expire.py", "test_vault_inject.py",
    # —— V0.2.1 安全与稳定性新增 ——
    "test_context_policy.py",       # P0-01 跨 Harness 数据隔离
    "test_acp_permission.py",       # P0-02 ACP 权限绕过
    "test_path_security.py",        # P0-03 路径与 ID 校验
    "test_archive_integrity.py",    # P0-04 归档完整性 / 残留清理 / 并发
    "test_capability_policy.py",    # P1-01 能力与权限策略
    "test_budget_concurrency.py",   # P1-02 并发预算预占
    "test_plan_validator.py",       # P1-03 统一 DAG 校验
    "test_delivery_gate.py",        # P1-04/P1-05 确定性闸门与状态拆分
    "test_backup_retry.py",         # P1-06/P2-05 备份重试与互斥
    "test_process_lifecycle.py",    # P1-07 进程树回收
    "test_usage_reconciliation.py", # 成本账本对账
    "test_runtime_stability.py",    # P2-01/04/06/07/08/09
    # —— V0.2.2 Security Closure 新增 ——
    "test_context_policy_r2.py",    # R2-P0-01 派生数据跨域（审计/日志/异常/打回/Fallback/未知等级）
    "test_capability_policy_r2.py", # R2-P1-01 约束贯穿路由/重试/回退 + 能力声明一致性
    "test_delivery_gate_r2.py",     # R2-P1-04 验证状态机 / 零测试 / 轮次证据
    "test_archive_access_r2.py",    # R2-P2-06 归档访问 7 态
    "test_approval_policy.py",      # R2-SEC-01 人工审批链
    "test_console_security.py",     # R2-SEC-02/03/04 票据 / 沙箱结构化 / 启动门禁
]


def run(args, label):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable] + args, cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=env)
    tail = (p.stdout or "").strip().splitlines()
    last = tail[-1] if tail else ""
    ok = p.returncode == 0
    print(f"{'✅' if ok else '⛔'} {label:<30} exit={p.returncode}  {last[:110]}")
    if not ok:
        print("   --- stdout 末尾 ---")
        for line in tail[-12:]:
            print("   " + line[:160])
        err = (p.stderr or "").strip().splitlines()
        if err:
            print("   --- stderr 末尾 ---")
            for line in err[-12:]:
                print("   " + line[:160])
    return ok


def main() -> int:
    failed = []
    for name in CASES:
        if not run([os.path.join("tests", name)], name):
            failed.append(name)
    if not run([os.path.join("tools", "archivectl.py"), "--verify"], "archivectl --verify"):
        failed.append("archivectl --verify")
    if not run([os.path.join("tools", "backup_deliverables.py"), "--check"], "backup --check"):
        failed.append("backup --check")
    if not run(["-m", "core.config_guard", "config.example.yaml", "--mode", "personal"],
               "config_guard (personal)"):
        failed.append("config_guard")
    if not run(["-m", "core.config_guard", "config.enterprise.example.yaml", "--mode", "enterprise"],
               "config_guard (enterprise)"):
        failed.append("config_guard-enterprise")
    # 部署侧跑门禁时：用 AGENT_CORE_CONFIG 指定的那份配置按企业模式再自检一次
    deploy_cfg = os.environ.get("AGENT_CORE_CONFIG")
    if deploy_cfg:
        if not run(["-m", "core.config_guard", deploy_cfg, "--mode", "enterprise"],
                   f"config_guard (deploy: {os.path.basename(deploy_cfg)})"):
            failed.append("config_guard-deploy")

    print()
    if failed:
        print(f"⛔ 门禁未通过：{len(failed)} 项 —— {', '.join(failed)}")
        return 1
    print(f"✅ 门禁全绿（{len(CASES)} 组用例 + 归档账本 + 备份闸门 + 配置基线）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
