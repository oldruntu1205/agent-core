"""Git 备份失败重试与互斥（P1-06 / P2-05）：python tests/test_backup_retry.py

覆盖：
  1. commit 成功、push 失败 → **工作区干净**时再次运行仍必须完成同步（旧实现直接"无变化，跳过"）
  2. 推送前对最终待推送提交重新做密钥扫描（重试路径不能绕过闸门）
  3. 手动 / 自动备份共用同一把锁：另一个进程持锁 → 本次返回 3，不并发 commit/push

全部使用隔离的本地 git 仓库（bare 远端），不碰生产备份仓库。
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_backup_mod():
    path = os.path.join(ROOT, "tools", "backup_deliverables.py")
    spec = importlib.util.spec_from_file_location("backup_deliverables_t", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(args, cwd):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)
    return p


def init_repos(tmp):
    base = os.path.join(tmp, "deliverables")
    remote = os.path.join(tmp, "remote.git")
    os.makedirs(base, exist_ok=True)
    git(["init", "-q", "-b", "main"], base)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], base)
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    git(["remote", "add", "origin", remote], base)
    return base, remote


def cfg_for(base, remote):
    return {"team": {"deliverables_dir": base,
                     "backup": {"enabled": True, "remote": remote, "branch": "main",
                                "max_mb": 100}}}


def rev_count(repo, ref="main"):
    p = git(["rev-list", "--count", ref], repo)
    return int(p.stdout.strip() or 0)


def write(base, rel, text):
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def case_retry_after_push_failure():
    tmp = tempfile.mkdtemp(prefix="bk_retry_")
    mod = load_backup_mod()
    try:
        base, remote = init_repos(tmp)
        cfg = cfg_for(base, remote)
        # 第一次：远端指向不存在的路径 → commit 成功、push 失败
        git(["remote", "set-url", "origin", os.path.join(tmp, "missing.git")], base)
        write(base, "run-1/deliverable.md", "第一次交付\n")
        code1 = mod.backup(cfg)
        assert code1 == 1, f"预期 push 失败返回 1，实际 {code1}"
        assert git(["status", "--porcelain"], base).stdout.strip() == "", "前置：工作区应为干净"
        assert rev_count(remote) == 0, "远端此时不该有提交"
        # 第二次：远端修好，工作区仍然干净 → 必须继续推送
        git(["remote", "set-url", "origin", remote], base)
        code2 = mod.backup(cfg)
        assert code2 == 0, f"干净工作区 + 未推送提交时应完成同步，实际 {code2}"
        assert rev_count(remote) >= 1, "远端应收到提交"
        # 第三次：真的没有变化 → 0 且不新增提交
        n = rev_count(remote)
        code3 = mod.backup(cfg)
        assert code3 == 0 and rev_count(remote) == n, (code3, rev_count(remote), n)
        print("✅ 备份重试：commit 成功 + push 失败 → 工作区干净时仍完成同步；无变化时不再提交")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_retry_rescans_commits():
    """推送前**重新**扫描待推送提交：前两道闸门放行，推送前发现命中 → 拒绝推送。

    直接构造"待推送提交含密钥"的 git 历史很容易被工作区扫描先拦下（那是正确行为，
    但测不到推送前这道闸门）。所以这里用一个计数 spy：前两次（治理前/治理后）放行，
    第三次（推送前）报告命中，验证重试路径确实会重新扫描。
    """
    tmp = tempfile.mkdtemp(prefix="bk_scan_")
    mod = load_backup_mod()
    try:
        base, remote = init_repos(tmp)
        cfg = cfg_for(base, remote)
        git(["remote", "set-url", "origin", os.path.join(tmp, "missing.git")], base)
        write(base, "run-1/deliverable.md", "第一次交付\n")
        assert mod.backup(cfg) == 1, "前置：应制造出 1 个未推送提交"
        git(["remote", "set-url", "origin", remote], base)
        assert rev_count(remote) == 0

        orig = mod.scan_pending_push
        calls = []

        def spy(base_, branch):
            calls.append(1)
            return [] if len(calls) <= 2 else [("commit:run-1/x.md", "fake-secret")]

        mod.scan_pending_push = spy
        try:
            code = mod.backup(cfg)
        finally:
            mod.scan_pending_push = orig
        assert len(calls) >= 3, f"推送前必须再扫一次，实际调用 {len(calls)} 次"
        assert code == 2, f"推送前命中密钥必须拒绝，实际 {code}"
        assert rev_count(remote) == 0, "命中后不得推送"
        # 去掉 spy 后正常重试应当推上去（证明拒绝是"当时"的判定，不是永久卡死）
        assert mod.backup(cfg) == 0
        assert rev_count(remote) >= 1
        print("✅ 推送前重扫：前两道闸门放行、推送前命中 → 拒绝；解除后重试可正常推送")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_mutex():
    tmp = tempfile.mkdtemp(prefix="bk_lock_")
    mod = load_backup_mod()
    try:
        base, remote = init_repos(tmp)
        cfg = cfg_for(base, remote)
        lock = mod.BackupLock(Path(base))
        lock.acquire()
        try:
            code = mod.backup(cfg)
            assert code == 3, f"持锁时第二次备份应返回 3（跳过），实际 {code}"
            assert rev_count(remote) == 0, "持锁期间不该推送"
        finally:
            lock.release()
        write(base, "run-2/deliverable.md", "锁释放后\n")
        code = mod.backup(cfg)
        assert code == 0, f"释放锁后应正常备份，实际 {code}"
        assert rev_count(remote) >= 1
        print("✅ 备份互斥：另一个备份持锁 → 返回 3 不并发写；释放后正常完成")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_pending_history_added_then_deleted():
    """P1-06 补充：敏感文件"新增后删除"仍必须拦住（端点 diff 看不到，历史里有）"""
    tmp = tempfile.mkdtemp(prefix="bk_hist_del_")
    mod = load_backup_mod()
    try:
        base, remote = init_repos(tmp)
        cfg = cfg_for(base, remote)
        write(base, "run-x/secret.md", "token 是 sk-" + "B" * 24 + "\n")
        git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], base)
        git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add secret"], base)
        git(["rm", "-q", "run-x/secret.md"], base)
        git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "remove secret"], base)
        assert git(["status", "--porcelain"], base).stdout.strip() == ""
        assert not os.path.exists(os.path.join(base, "run-x", "secret.md"))
        objs, err = mod._pending_objects(base, "main")
        assert not err, err
        assert any(rel.endswith("secret.md") for _sha, rel in objs), \
            f"待推送对象里应仍能看到被删除的文件: {objs}"
        code = mod.backup(cfg)
        assert code == 2, f"历史里含密钥的提交必须拒绝推送，实际 {code}"
        assert rev_count(remote) == 0, "含密钥的历史被推上去了"
        print("✅ 历史扫描：敏感文件新增后删除（工作区已无痕迹）→ 仍拒绝推送")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_pending_history_committed_then_cleared():
    """P1-06 补充：敏感内容提交后被改成干净内容 → 历史 blob 仍在，必须拦住"""
    tmp = tempfile.mkdtemp(prefix="bk_hist_clear_")
    mod = load_backup_mod()
    try:
        base, remote = init_repos(tmp)
        cfg = cfg_for(base, remote)
        write(base, "run-y/notes.md", "api_key = sk-" + "C" * 24 + "\n")
        git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], base)
        git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add key"], base)
        write(base, "run-y/notes.md", "api_key = <redacted>\n")
        git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], base)
        git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "redact key"], base)
        # 工作区与 HEAD 都是干净的 → 只有历史对象里还有密钥
        assert "sk-" not in open(os.path.join(base, "run-y", "notes.md"), encoding="utf-8").read()
        code = mod.backup(cfg)
        assert code == 2, f"改写后的历史仍含密钥，必须拒绝推送，实际 {code}"
        assert rev_count(remote) == 0
        print("✅ 历史扫描：敏感内容提交后清除（HEAD 已干净）→ 仍拒绝推送")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    case_retry_after_push_failure()
    case_retry_rescans_commits()
    case_pending_history_added_then_deleted()
    case_pending_history_committed_then_cleared()
    case_mutex()
    print("\n✅ 备份重试与互试用例全部通过")


main()
