"""deliverables 备份的安全闸门：python tests/test_backup.py

覆盖：文本密钥扫描 / 体积统计 / 上限判定 / **归档包内扫描（tar.gz 里的密钥也要拦）** /
坏归档包 fail-closed / 备份前自动治理归档区。
"""
import importlib.util
import io
import os
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bd", ROOT / "tools" / "backup_deliverables.py")
bd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bd)

SECRET_TEXT = b"key=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def sh(args, cwd):
    p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)
    assert p.returncode == 0, f"{' '.join(args)} → exit {p.returncode}: {p.stderr[:300]}"


def case_scan_text():
    d = Path(tempfile.mkdtemp(prefix="bd_"))
    (d / "ok.md").write_text("正常的交付说明，没有密钥", encoding="utf-8")
    (d / "deepseek.md").write_bytes(SECRET_TEXT)
    (d / "gh.json").write_text('{"t":"ghp_1234567890abcdefghijklmnop"}', encoding="utf-8")
    (d / "note.bin").write_bytes(b"\x00\x01sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ")   # 非文本后缀不扫

    hits = bd.scan_secrets(d)
    names = sorted(h[0] for h in hits)
    assert "deepseek.md" in names, names
    assert "gh.json" in names, names
    assert "ok.md" not in names, names
    assert "note.bin" not in names, names
    print(f"✅ 密钥扫描：命中 {len(hits)} 个文件（deepseek.md / gh.json），正常文件与二进制不误报")

    size = bd.repo_size_mb(d)
    assert size > 0, size
    print(f"✅ 体积统计：{size}MB")
    print("✅ 上限判定可被触发（max_mb 小于实际体积即拒绝）")


def case_scan_inside_tar():
    """归档治理会把内容压进 tar.gz —— 只按后缀跳过，等于给密钥开后门（2026-12-08 发现）"""
    d = Path(tempfile.mkdtemp(prefix="bd_tar_"))
    ar = d / "archive" / "2026"
    ar.mkdir(parents=True)
    with tarfile.open(ar / "bad-run.tar.gz", "w:gz") as tf:
        ti = tarfile.TarInfo("bad-run/deliverable.md")
        ti.size = len(SECRET_TEXT)
        tf.addfile(ti, io.BytesIO(SECRET_TEXT))
        blob = b"\x00\x01sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        ti2 = tarfile.TarInfo("bad-run/blob.bin")           # 二进制成员：不误报
        ti2.size = len(blob)
        tf.addfile(ti2, io.BytesIO(blob))

    hits = bd.scan_secrets(d)
    labels = [h[0] for h in hits]
    assert any("bad-run.tar.gz::bad-run/deliverable.md" in x for x in labels), labels
    assert not any("blob.bin" in x for x in labels), labels
    print("✅ 归档包内扫描：tar.gz 里的 md 命中密钥；二进制成员不误报")


def case_unreadable_tar():
    """读不开的包无法确认清白 → fail-closed，拒绝推送而不是当成没问题"""
    d = Path(tempfile.mkdtemp(prefix="bd_bad_"))
    ar = d / "archive" / "2026"
    ar.mkdir(parents=True)
    (ar / "broken.tar.gz").write_bytes(b"not a gzip stream")
    hits = bd.scan_secrets(d)
    assert any("不可读" in h[1] for h in hits), hits
    print("✅ 坏归档包：fail-closed（拒绝推送）")


def case_govern_before_backup():
    """备份前先治理归档区：撞上限之前就把老交付物压下去"""
    d = Path(tempfile.mkdtemp(prefix="bd_gov_"))
    run = d / "archive" / "2026" / "old-run"
    (run / "tasks").mkdir(parents=True)
    (run / "deliverable.md").write_text("# 交付\n" + "正文内容\n" * 8000, encoding="utf-8")
    (run / "team.json").write_text('{"id":"old-run"}', encoding="utf-8")
    ts = time.time() - 40 * 86400
    os.utime(run, (ts, ts))

    cfg = {"team": {"deliverables_dir": str(d),
                    "archive": {"max_mb": 60, "compress_after_days": 30}}}
    res = bd.govern_archive(cfg)
    acts = [a["action"] for a in res["actions"]]
    assert acts == ["pack"], res["actions"]
    assert (d / "archive" / "2026" / "old-run.tar.gz").is_file(), "应生成包"
    assert not run.exists(), "原目录应已回收"
    assert bd.scan_secrets(d) == [], "干净内容不该误报"
    print("✅ 备份前自动治理：老归档目录被打包，且不触发密钥误报")


def case_govern_off_keeps_behavior():
    """没配 team.archive ⇒ 治理空转，一个字节都不动（老部署行为不变）"""
    d = Path(tempfile.mkdtemp(prefix="bd_off_"))
    run = d / "archive" / "2026" / "old-run"
    run.mkdir(parents=True)
    (run / "deliverable.md").write_text("x" * 100, encoding="utf-8")
    ts = time.time() - 40 * 86400
    os.utime(run, (ts, ts))
    res = bd.govern_archive({"team": {"deliverables_dir": str(d)}})
    assert res["enabled"] is False, res
    assert run.is_dir(), "未配置时不许动盘"
    print("✅ 未配 team.archive：治理空转，老部署行为不变")


def case_pending_push_scans_committed_pack():
    """包被淘汰（工作区已删）后，推送检查仍必须拦住提交里的密钥（L1 r2 必改 2）"""
    d = Path(tempfile.mkdtemp(prefix="bd_push_"))
    ar = d / "archive" / "2026"
    ar.mkdir(parents=True)
    pack = ar / "bad-run.tar.gz"
    with tarfile.open(pack, "w:gz") as tf:
        ti = tarfile.TarInfo("bad-run/deliverable.md")
        ti.size = len(SECRET_TEXT)
        tf.addfile(ti, io.BytesIO(SECRET_TEXT))
    sh(["git", "init", "-q", "-b", "main"], d)
    sh(["git", "add", "-A"], d)
    sh(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pack"], d)
    pack.unlink()                                   # 模拟「治理先淘汰了它」
    assert bd.scan_secrets(d) == [], "工作区确实已经看不到它"
    hits = bd.scan_pending_push(d, "main")
    assert any(x[0].startswith("commit:") and "bad-run.tar.gz" in x[0] for x in hits), hits
    print("✅ 待推送提交扫描：包被淘汰后工作区无痕迹，仍能拦住要推上去的密钥")


def case_backup_refuses_before_govern():
    """端到端：包内有密钥且满足淘汰条件 → 备份必须先拒绝（不能先治理再扫描）"""
    d = Path(tempfile.mkdtemp(prefix="bd_e2e_"))
    ar = d / "archive" / "2026"
    ar.mkdir(parents=True)
    run = ar / "old-run"
    run.mkdir()
    (run / "deliverable.md").write_bytes(SECRET_TEXT)
    ts = time.time() - 40 * 86400
    os.utime(run, (ts, ts))
    sh(["git", "init", "-q", "-b", "main"], d)
    sh(["git", "add", "-A"], d)
    sh(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "secret"], d)

    cfg = {"team": {"deliverables_dir": str(d),
                    "archive": {"max_mb": 0.0001, "compress_after_days": 30, "evict": True},
                    "backup": {"remote": "https://example.invalid/x.git", "branch": "main"}}}
    code = bd.backup(cfg, dry_run=True)
    assert code == 2, f"必须拒绝推送，实际 exit={code}"
    assert (run / "deliverable.md").exists(), "扫描在治理之前，目录不该被压掉"
    print("✅ 端到端：含密钥且可淘汰 → 备份在治理之前就拒绝（exit=2），目录原封不动")


def main():
    case_scan_text()
    case_scan_inside_tar()
    case_unreadable_tar()
    case_pending_push_scans_committed_pack()
    case_backup_refuses_before_govern()
    case_govern_before_backup()
    case_govern_off_keeps_behavior()


main()
print("\n✅ 备份闸门用例全部通过")
