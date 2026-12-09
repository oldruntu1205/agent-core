"""deliverables 自动备份到私有仓库

    python tools/backup_deliverables.py --init      # 第一次：git init + 关联远端 + 首推
    python tools/backup_deliverables.py             # 平时：治理归档 → 扫密钥 → commit + push
    python tools/backup_deliverables.py --dry-run   # 只看会做什么
    python tools/backup_deliverables.py --check     # 只做密钥扫描与体积检查

安全闸门（任一命中就不推）：
  1. 密钥扫描，**三处都扫**：
     a) 工作区文本文件
     b) 归档包（.tar.gz）内部的文本成员 —— 体积治理会把 md 压进包里，只按后缀跳过等于开后门
     c) 本次将推送的新增提交（origin/<branch>..HEAD）里的 blob
        —— 治理可能先淘汰（删）含密钥的包，工作区看不见它，但提交仍会把内容推上去（2026-12-08 L1 指出）
  2. 体积上限：仓库总量超 max_mb（默认 100MB）

顺序：先扫治理输入 → 治理归档区 → 复扫 → 体积判定 → commit → **推送前再扫一次待推送提交** → push。
读不开的归档包按「命中」处理（fail-closed）：无法确认清白就不推。

同步状态与工作区状态**分开判断**（P1-06）：commit 成功、push 失败时工作区是干净的，
旧实现会打印"无变化"并 return 0，于是那次提交永远不会被推送出去。现在只要
`origin/<branch>..HEAD` 还有提交就继续尝试推送（并对这些提交重新做密钥扫描）。

互斥（P2-05）：控制台的自动备份与 `--check` 之外的所有入口共用
`<deliverables>/.backup.lock` 上的操作系统文件锁；拿不到锁说明另一个进程正在备份，
本次直接返回 3（不是失败：调用方可以稍后重试），不会两边同时 commit/push 把仓库搞乱。

退出码：0 成功/无变化；1 其它失败；2 被安全闸门拦下；3 另一个备份正在进行
"""
import argparse
import io
import os
import re
import subprocess
import sys
import tarfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.stdio import utf8_stdio        # noqa: E402
from core.orchestrator import load_config          # noqa: E402

LOCKNAME = ".backup.lock"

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


def _dedupe(hits) -> list:
    seen, out = set(), []
    for h in hits:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _match_secret(text: str):
    for label, pat in SECRET_PATTERNS:
        if pat.search(text):
            return label
    return None


def _scan_tar_stream(fileobj, label: str, hits: list) -> None:
    """扫归档包内部：只扫文本后缀的成员；读不开 → fail-closed。"""
    try:
        with tarfile.open(fileobj=fileobj, mode="r:gz") as tf:
            for m in tf:
                if not m.isfile() or not any(m.name.lower().endswith(s) for s in TEXT_SUFFIX):
                    continue
                f = tf.extractfile(m)
                if f is None:
                    continue
                text = f.read(8 * 1024 * 1024).decode("utf-8", "ignore")
                label_found = _match_secret(text)
                if label_found:
                    hits.append((f"{label}::{m.name}", label_found))
    except (OSError, tarfile.TarError, EOFError):
        hits.append((label, "归档包不可读（无法确认是否含密钥）"))


def scan_secrets(base: Path) -> list:
    """工作区扫描：文本文件 + 每个 .tar.gz 的内部成员。"""
    hits = []
    for p in base.rglob("*"):
        if not p.is_file() or ".git" in p.parts:
            continue
        rel = str(p.relative_to(base))
        if p.name.lower().endswith(ARCHIVE_SUFFIX):
            try:
                with open(p, "rb") as f:
                    _scan_tar_stream(f, rel, hits)
            except OSError:
                hits.append((rel, "归档包不可读（无法确认是否含密钥）"))
            continue
        if p.suffix.lower() not in TEXT_SUFFIX:
            continue
        try:
            label = _match_secret(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if label:
            hits.append((rel, label))              # 只报文件名与类型，不回显密钥值
    return hits


def _git_blob(base: Path, rel: str):
    p = subprocess.run(["git", "-C", str(base), "cat-file", "blob", f"HEAD:{rel}"],
                       capture_output=True, timeout=120)
    return p.stdout if p.returncode == 0 else None


def _git_blob_sha(base: Path, sha: str):
    p = subprocess.run(["git", "-C", str(base), "cat-file", "blob", sha],
                       capture_output=True, timeout=120)
    return p.stdout if p.returncode == 0 else None


MAX_PENDING_OBJECTS = 3000


def _pending_objects(base: Path, branch: str):
    """枚举"本次推送会带上去的全部对象"（blob_sha, path）。

    为什么不能用 `diff origin..HEAD`（2026-12-09 L1 第二轮指出）：
    端点 diff 只看**最终树**的差异。若某次提交先加入一个含密钥的文件、后续提交又把它删掉，
    最终树里看不到它，但它的 blob 仍在 `origin..HEAD` 这段历史里，push 会原样带上去。
    `git rev-list --objects origin..HEAD` 给出的正是"可达但远端不可达"的对象集合，
    包含这种"新增后又删除"的 blob。

    返回 (objects, error)；error 非空表示无法完整枚举 → 调用方 fail-closed。
    """
    try:
        has_remote = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--verify", "--quiet", f"origin/{branch}"],
            capture_output=True).returncode == 0
        rev_range = f"origin/{branch}..HEAD" if has_remote else "HEAD"
        p = subprocess.run(["git", "-C", str(base), "rev-list", "--objects", rev_range],
                           capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"无法枚举待推送对象（{type(e).__name__}）"
    if p.returncode != 0:
        return None, "无法枚举待推送对象（无法确认是否含密钥）"
    out, seen = [], set()
    for line in (p.stdout or "").splitlines():
        parts = line.split(" ", 1)
        sha = parts[0].strip()
        path = parts[1].strip() if len(parts) > 1 else ""
        if not path or sha in seen:          # 提交/树对象没有路径（或路径重复）：跳过
            continue
        seen.add(sha)
        out.append((sha, path))
        if len(out) > MAX_PENDING_OBJECTS:
            return None, f"待推送对象超过 {MAX_PENDING_OBJECTS} 个，无法逐个确认，拒绝推送"
    return out, ""


def scan_pending_push(base: Path, branch: str) -> list:
    """扫「本次将要推送的新增提交」里的**全部历史对象**（不是端点 diff）。

    为什么必须扫：归档治理可能先把含密钥的包**淘汰（删掉）**，之后工作区就看不见它了，
    但这条提交仍在 `origin/<branch>..HEAD` 里，push 会把密钥原样带上去。
    同理，"先提交含密钥的文件、再删掉/改成干净内容"也在这里被拦住。
    """
    objs, err = _pending_objects(base, branch)
    if err:
        return [("git", err)]                        # fail-closed
    hits = []
    for sha, rel in objs:
        low = rel.lower()
        is_archive = low.endswith(ARCHIVE_SUFFIX)
        if not (is_archive or any(low.endswith(s) for s in TEXT_SUFFIX)):
            continue
        data = _git_blob_sha(base, sha)              # blob 是原始字节，二进制安全
        if data is None:
            hits.append((f"commit:{sha[:8]}:{rel}", "对象不可读（无法确认是否含密钥）"))
            continue
        if is_archive:
            _scan_tar_stream(io.BytesIO(data), f"commit:{sha[:8]}:{rel}", hits)
        else:
            label = _match_secret(data.decode("utf-8", "ignore"))
            if label:
                hits.append((f"commit:{sha[:8]}:{rel}", label))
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


IGNORES = ["*.tmp", "*.log", "__pycache__/", ".DS_Store", LOCKNAME, ".govern.lock"]


def _ensure_ignore(base: Path) -> None:
    """锁文件不能进版本库：否则每次备份都会多一个变更，也会把"运行时状态"当交付物推上去。"""
    p = base / ".gitignore"
    try:
        existing = p.read_text(encoding="utf-8") if p.exists() else ""
    except OSError:
        existing = ""
    have = {line.strip() for line in existing.splitlines()}
    missing = [x for x in IGNORES if x not in have]
    if not missing and existing:
        return
    text = existing + ("" if existing.endswith("\n") or not existing else "\n")
    text += "\n".join(missing) + "\n"
    try:
        p.write_text(text, encoding="utf-8")
    except OSError:
        pass


def ensure_repo(base: Path, remote: str, branch: str) -> None:
    if not (base / ".git").is_dir():
        base.mkdir(parents=True, exist_ok=True)
        sh(["git", "init", "-q", "-b", branch], base)
        print(f"已初始化仓库 {base}")
    _ensure_ignore(base)
    remotes = sh(["git", "remote"], base, check=False).stdout.split()
    if "origin" not in remotes:
        sh(["git", "remote", "add", "origin", remote], base)
        print(f"已关联远端 {remote}")
    else:
        sh(["git", "remote", "set-url", "origin", remote], base)


def _gate(cfg, base: Path, branch: str) -> list:
    """两道扫描合并去重：工作区（含包内）+ 待推送提交。"""
    return _dedupe(scan_secrets(base) + scan_pending_push(base, branch))


class BackupLock:
    """备份互斥：OS 持有的排他锁，进程被杀由内核释放（不靠"锁文件多老"猜陈锁）。"""

    def __init__(self, base: Path):
        self.path = os.path.join(str(base), LOCKNAME)
        self.fh = None

    def acquire(self) -> None:
        self.fh = open(self.path, "a+b", buffering=0)
        try:
            self.fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            raise RuntimeError("另一个备份正在进行（持锁中）")
        try:
            self.fh.seek(0)
            self.fh.write(str(os.getpid()).encode()[:16])
            self.fh.truncate()
        except OSError:
            pass

    def release(self) -> None:
        if self.fh is None:
            return
        try:
            self.fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self.fh.close()
        except OSError:
            pass
        self.fh = None


def _unpushed_count(base: Path, branch: str) -> int:
    """本地分支相对 origin/<branch> 还有多少提交没推上去。

    无法判断时**当作有待推送**（≥1）：宁可多试一次 push（幂等），也不要漏掉。
    """
    try:
        has_remote = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--verify", "--quiet", f"origin/{branch}"],
            capture_output=True).returncode == 0
        args = (["git", "-C", str(base), "rev-list", "--count", f"origin/{branch}..HEAD"]
                if has_remote else ["git", "-C", str(base), "rev-list", "--count", "HEAD"])
        p = subprocess.run(args, capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            return 1
        return int((p.stdout or "0").strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 1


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

    lock = BackupLock(base)
    try:
        lock.acquire()
    except (RuntimeError, OSError) as e:
        print(f"⏭ 跳过本次备份：{e}（稍后重试即可，不会丢本次变更）")
        return 3
    try:
        return _backup_locked(cfg, base, remote, branch, max_mb, dry_run, no_push)
    finally:
        lock.release()


def _backup_locked(cfg, base: Path, remote: str, branch: str, max_mb: float,
                   dry_run: bool, no_push: bool) -> int:
    # ① 先扫「治理输入」：治理会压缩/删除文件，先看清它将要处理的内容
    hits = _gate(cfg, base, branch)
    if hits:
        print("⛔ 密钥扫描命中（治理前），拒绝推送：")
        for f, label in hits[:10]:
            print(f"   {f}  ← 疑似 {label}")
        return 2

    # ② 治理归档区
    try:
        gov = govern_archive(cfg)
        for act in gov.get("actions") or []:
            print(f"   归档治理 {act['action']} {act.get('run_id')}")
        for w in gov.get("warnings") or []:
            print(f"   ⚠ {w}")
    except Exception as e:                       # 治理失败不该让备份流程直接崩
        print(f"   归档治理跳过（{type(e).__name__}: {e}）")

    # ③ 复扫：治理可能生成了新包（内容变了，必须重扫）
    hits = _gate(cfg, base, branch)
    if hits:
        print("⛔ 密钥扫描命中（治理后），拒绝推送：")
        for f, label in hits[:10]:
            print(f"   {f}  ← 疑似 {label}")
        return 2

    size = repo_size_mb(base)
    if size > max_mb:
        print(f"⛔ 体积 {size:.2f}MB 超过上限 {max_mb:g}MB，拒绝推送")
        print("   归档治理已尽力（压缩/淘汰按 team.archive）；仍超限请调高 max_mb 或继续压缩")
        return 2

    _ensure_ignore(base)                     # 锁文件永远不进版本库（必须在 add 之前写）
    sh(["git", "add", "-A"], base)
    status = sh(["git", "status", "--porcelain"], base).stdout.strip()
    committed = False
    if status:
        n = len(status.splitlines())
        msg = f"backup: {n} 个文件变更 @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        print(f"待提交 {n} 个文件（{size:.2f}MB）")
        if not dry_run:
            sh(["git"] + git_ident() + ["commit", "-q", "-m", msg], base)
            committed = True
            print("已提交:", msg)
    else:
        print(f"工作区无变化（{size:.2f}MB）")

    # ④ 同步状态独立判断（P1-06）：工作区干净 ≠ 已经推送
    unpushed = _unpushed_count(base, branch)
    if not committed and unpushed <= 0:
        print("无变化且无未推送提交，跳过")
        return 0
    if not committed and unpushed > 0:
        print(f"⚠ 工作区无变化，但有 {unpushed} 个未推送提交 → 继续完成同步")

    if dry_run:
        print("（dry-run，不提交/不推送）")
        return 0
    if no_push:
        print("（--no-push，跳过推送）")
        return 0

    # ⑤ 推送前对**最终待推送提交**再扫一次（提交内容可能与治理前不同）
    hits = scan_pending_push(base, branch)
    if hits:
        print("⛔ 待推送提交的密钥扫描命中，拒绝推送：")
        for f, label in hits[:10]:
            print(f"   {f}  ← 疑似 {label}")
        return 2
    p = sh(["git", "push", "-q", "-u", "origin", branch], base, check=False)
    if p.returncode != 0:
        print("推送失败:", (p.stderr or p.stdout).strip()[:300])
        print("   （提交已保留在本地，下次运行会自动重试推送）")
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
        branch = (backup_cfg(cfg).get("branch") or "main")
        hits = _gate(cfg, base, branch) if base.is_dir() else []
        print(f"体积 {(repo_size_mb(base) if base.is_dir() else 0):.2f}MB；密钥命中 {len(hits)}")
        for f, label in hits[:10]:
            print(f"   {f} ← {label}")
        return 0 if not hits else 2
    return backup(cfg, dry_run=a.dry_run, no_push=a.no_push, init=a.init)


if __name__ == "__main__":
    utf8_stdio()
    sys.exit(main())
