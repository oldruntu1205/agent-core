"""deliverables 自动备份到私有仓库

    python tools/backup_deliverables.py --init      # 第一次：git init + 关联远端 + 首推
    python tools/backup_deliverables.py             # 平时：commit + push（有变化才做）
    python tools/backup_deliverables.py --dry-run   # 只看会做什么
    python tools/backup_deliverables.py --check     # 只做密钥扫描与体积检查

安全闸门（任一命中就不推）：
  1. 密钥扫描：sk-xxx / ghp_ / gho_ / AKIA / 私钥头 / 微信 token 形态
  2. 体积上限：仓库总量超 max_mb（默认 100MB）
退出码：0 成功/无变化；2 被安全闸门拦下；1 其它失败
"""
import argparse
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.orchestrator import load_config          # noqa: E402

SECRET_PATTERNS = [
    ("openai/deepseek key", re.compile(r"\bsk-[A-Za-z0-9]{16,}")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("wechat token", re.compile(r"\bWEIXIN_TOKEN\s*=\s*['\"]?[A-Za-z0-9_-]{12,}")),
]
TEXT_SUFFIX = {".md", ".json", ".txt", ".log", ".py", ".yaml", ".yml", ".html", ".js", ".css", ".csv"}
ARCHIVE_SUFFIX = ".tar.gz"


def sh(args, cwd, check=True):
    p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} → exit {p.returncode}\n{p.stderr.strip()[:500]}")
    return p


def git_ident():
    return ["-c", "user.name=Agent-core", "-c", "user.email=agent-core@local"]


def repo_dir(cfg) -> Path:
    d = (cfg.get("team") or {}).get("deliverables_dir") or "deliverables"
    return Path(os.path.expanduser(str(d)))


def backup_cfg(cfg) -> dict:
    return (cfg.get("team") or {}).get("backup") or {}


def _scan_tar(path: Path, base: Path, hits: list) -> None:
    """归档包也要扫：内容被打包成 .tar.gz 后已不是「文本文件」，
    只按后缀跳过等于给密钥开一扇后门（2026-12-08 发现）。"""
    import tarfile
    rel = str(path.relative_to(base))
    try:
        with tarfile.open(path, "r:gz") as tf:
            for m in tf:
                if not m.isfile() or not any(m.name.lower().endswith(s) for s in TEXT_SUFFIX):
                    continue
                f = tf.extractfile(m)
                if f is None:
                    continue
                text = f.read(4 * 1024 * 1024).decode("utf-8", "ignore")
                for label, pat in SECRET_PATTERNS:
                    if pat.search(text):
                        hits.append((f"{rel}::{m.name}", label))
                        break
    except (OSError, tarfile.TarError):
        # 读不开就没法确认是否含密钥 → 按 fail-closed 处理，拒绝推送
        hits.append((rel, "归档包不可读（无法确认是否含密钥）"))


def scan_secrets(base: Path) -> list:
    hits = []
    for p in base.rglob("*"):
        if not p.is_file() or ".git" in p.parts:
            continue
        if p.name.lower().endswith(ARCHIVE_SUFFIX):
            _scan_tar(p, base, hits)
            continue
        if p.suffix.lower() not in TEXT_SUFFIX:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for label, pat in SECRET_PATTERNS:
            if pat.search(text):
                hits.append((str(p.relative_to(base)), label))     # 只报文件名与类型，不回显值
                break
    return hits


def repo_size_mb(base: Path) -> float:
    total = 0
    for p in base.rglob("*"):
        if p.is_file() and ".git" not in p.parts:
            total += p.stat().st_size
    return total / 1024 / 1024


def govern_archive(cfg) -> dict:
    """备份前先做归档治理：把「撞上限才发现」换成「撞上限之前先压缩」。

    未配置 team.archive 时 `govern()` 自己空转（不改盘），所以老部署行为不变。
    """
    from core.archive import govern
    return govern(cfg, apply=True)


def ensure_repo(base: Path, remote: str, branch: str) -> None:
    if not (base / ".git").is_dir():
        base.mkdir(parents=True, exist_ok=True)
        sh(["git", "init", "-q", "-b", branch], base)
        print(f"已初始化仓库 {base}")
    ignore = base / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*.tmp\n*.log\n__pycache__/\n.DS_Store\n", encoding="utf-8")
    remotes = sh(["git", "remote"], base, check=False).stdout.split()
    if "origin" not in remotes:
        sh(["git", "remote", "add", "origin", remote], base)
        print(f"已关联远端 {remote}")
    else:
        sh(["git", "remote", "set-url", "origin", remote], base)


def backup(cfg, dry_run=False, no_push=False, init=False) -> int:
    base = repo_dir(cfg)
    bc = backup_cfg(cfg)
    remote = bc.get("remote") or ""
    branch = bc.get("branch") or "main"
    max_mb = float(bc.get("max_mb") or 100)

    if not base.is_dir():
        print("deliverables 目录不存在，跳过")
        return 0
    if init:
        if not remote:
            print("⛔ 未配置 team.backup.remote，无法初始化")
            return 2
        ensure_repo(base, remote, branch)
    elif not (base / ".git").is_dir():
        print("deliverables 还不是 git 仓库（用 --init 初始化），跳过")
        return 0

    # 先治理归档区，再判定体积：否则永远「撞闸门才知道」，而闸门只会打印一行 ⛔
    try:
        gov = govern_archive(cfg)
        for act in gov.get("actions") or []:
            print(f"   归档治理 {act['action']} {act.get('run_id')}")
        for w in gov.get("warnings") or []:
            print(f"   ⚠ {w}")
    except Exception as e:                       # 治理失败不该让备份流程直接崩
        print(f"   归档治理跳过（{type(e).__name__}: {e}）")

    hits = scan_secrets(base)
    if hits:
        print("⛔ 密钥扫描命中，拒绝推送：")
        for f, label in hits[:10]:
            print(f"   {f}  ← 疑似 {label}")
        return 2

    size = repo_size_mb(base)
    if size > max_mb:
        print(f"⛔ 体积 {size:.2f}MB 超过上限 {max_mb:g}MB，拒绝推送")
        print("   先治理归档区：python tools/archivectl.py --apply"
              "（压缩老交付物；仍超上限再按 team.archive.evict 策略淘汰）")
        return 2

    sh(["git", "add", "-A"], base)
    status = sh(["git", "status", "--porcelain"], base).stdout.strip()
    if not status:
        print(f"无变化（{size:.2f}MB），跳过")
        return 0
    n = len(status.splitlines())
    msg = f"backup: {n} 个文件变更 @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    print(f"待提交 {n} 个文件（{size:.2f}MB）")
    if dry_run:
        print("（dry-run，不提交）")
        return 0
    sh(["git"] + git_ident() + ["commit", "-q", "-m", msg], base)
    print("已提交:", msg)
    if no_push:
        print("（--no-push，跳过推送）")
        return 0
    p = sh(["git", "push", "-q", "-u", "origin", branch], base, check=False)
    if p.returncode != 0:
        print("推送失败:", (p.stderr or p.stdout).strip()[:300])
        return 1
    print("已推送 →", remote)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true", help="初始化仓库并关联远端")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--check", action="store_true", help="只做密钥扫描与体积检查")
    a = ap.parse_args()

    cfg = load_config()
    if a.check:
        base = repo_dir(cfg)
        hits = scan_secrets(base) if base.is_dir() else []
        print(f"体积 {(repo_size_mb(base) if base.is_dir() else 0):.2f}MB；密钥命中 {len(hits)}")
        for f, label in hits[:10]:
            print(f"   {f} ← {label}")
        return 0 if not hits else 2
    return backup(cfg, dry_run=a.dry_run, no_push=a.no_push, init=a.init)


if __name__ == "__main__":
    sys.exit(main())
