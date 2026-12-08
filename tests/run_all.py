"""一键门禁：python tests/run_all.py

跑齐所有离线用例 + 归档账本校验 + 备份密钥/体积自检：
  1. tests/*.py           全部用例（子进程，互不污染）
  2. archivectl --verify  归档包与账本 sha256 一致
  3. backup --check       密钥（含包内、含待推送提交）与体积
退出码：0 全绿；非 0 = 有失败项，逐条列出。
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = ["test_acp.py", "test_archive.py", "test_backup.py", "test_console_bind.py",
         "test_team.py", "test_vault_expire.py", "test_vault_inject.py"]


def run(args, label):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable] + args, cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=env)
    tail = (p.stdout or "").strip().splitlines()
    last = tail[-1] if tail else ""
    ok = p.returncode == 0
    print(f"{'✅' if ok else '⛔'} {label:<28} exit={p.returncode}  {last[:100]}")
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

    print()
    if failed:
        print(f"⛔ 门禁未通过：{len(failed)} 项 —— {', '.join(failed)}")
        return 1
    print("✅ 门禁全绿（用例 + 归档账本 + 备份闸门自检）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
