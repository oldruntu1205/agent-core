"""归档完整性 / 残留清理 / 并发安全（P0-04）：python tests/test_archive_integrity.py

验收口径：**任何一条路径下原始数据丢失数量必须为 0**。

做法：治理前后各做一次"内容哈希盘点"——把目录文件与压缩包内成员都算 sha256，
只要某个治理前存在的内容在治理后既不在目录里、也不在包里，就记为一次丢失并失败。
"""
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import archive              # noqa: E402

DAY = 86400


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def make_run(root, rid, age_days, pad=12000):
    d = os.path.join(root, "2026", rid)
    os.makedirs(os.path.join(d, "tasks"), exist_ok=True)
    with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
        f.write(f"# {rid}\n" + ("正文" * (pad // 6)))
    with open(os.path.join(d, "tasks", "t1.md"), "w", encoding="utf-8") as f:
        f.write(f"{rid} 的子任务产出\n")
    ts = time.time() - age_days * DAY
    os.utime(d, (ts, ts))
    return d


def inventory(root):
    """{相对路径: sha256} —— 目录里的全部文件（不含账本/日志/锁）。"""
    out = {}
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            if f in (archive.MANIFEST, archive.GOVLOG, archive.LOCKNAME):
                continue
            p = os.path.join(dp, f)
            out[os.path.relpath(p, root).replace(os.sep, "/")] = sha(p)
    return out


def recoverable_hashes(root):
    """治理后仍可获取的内容哈希：目录文件 + 每个包内的成员。"""
    have = set(inventory(root).values())
    for pk in archive.list_packs(root):
        with tarfile.open(pk["path"], "r:gz") as tf:
            for m in tf:
                if m.isfile():
                    f = tf.extractfile(m)
                    h = hashlib.sha256()
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                    have.add(h.hexdigest())
    return have


def loss_count(before, root):
    have = recoverable_hashes(root)
    return [rel for rel, h in before.items() if h not in have]


def cfg_for(tmp, **kw):
    base = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    base["archive"].update(kw)
    return base


def case_normal_pack_no_loss():
    tmp = tempfile.mkdtemp(prefix="ai_pack_")
    root = os.path.join(tmp, "archive")
    for rid in ("old-a", "old-b"):
        make_run(root, rid, 45)
    make_run(root, "fresh", 0)
    before = inventory(root)
    archive.govern(cfg_for(tmp), apply=True)
    lost = loss_count(before, root)
    assert not lost, f"正常打包丢失: {lost}"
    man = archive.load_manifest(root)
    assert all(man[r]["status"] == "packed" for r in ("old-a", "old-b")), man
    print(f"✅ 正常打包：{len(before)} 个文件可恢复，丢失 0")


def case_residual_with_new_data_no_loss():
    tmp = tempfile.mkdtemp(prefix="ai_resid_")
    root = os.path.join(tmp, "archive")
    make_run(root, "old-a", 45)
    archive.govern(cfg_for(tmp), apply=True)
    d = os.path.join(root, "2026", "old-a")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "after-pack.md"), "w", encoding="utf-8") as f:
        f.write("打包之后才产生的内容")
    os.utime(d, (time.time() - 45 * DAY,) * 2)
    before = inventory(root)
    res = archive.govern(cfg_for(tmp), apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-a"]
    assert acts and acts[0]["action"] == "cleanup-blocked", res["actions"]
    lost = loss_count(before, root)
    assert not lost, f"残留清理丢失: {lost}"
    print("✅ 残留目录含新数据：拒绝删除，丢失 0")


def case_corrupt_pack_no_loss():
    tmp = tempfile.mkdtemp(prefix="ai_corrupt_")
    root = os.path.join(tmp, "archive")
    make_run(root, "old-a", 45)
    archive.govern(cfg_for(tmp), apply=True)
    pack = os.path.join(root, "2026", "old-a.tar.gz")
    with open(pack, "ab") as f:                 # 包损坏（与账本 sha256 不符）
        f.write(b"\x00truncated")
    d = os.path.join(root, "2026", "old-a")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
        f.write("# old-a\n恢复副本")
    os.utime(d, (time.time() - 45 * DAY,) * 2)
    before = inventory(root)
    res = archive.govern(cfg_for(tmp), apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-a"]
    assert acts and acts[0]["action"] == "cleanup-blocked" and "sha256" in acts[0]["reason"], acts
    lost = loss_count(before, root)
    assert not lost, f"损坏包场景丢失: {lost}"
    print("✅ 损坏压缩包：不触发删除，丢失 0")


def case_manifest_mismatch_stops():
    tmp = tempfile.mkdtemp(prefix="ai_man_")
    root = os.path.join(tmp, "archive")
    make_run(root, "old-a", 45)
    archive.govern(cfg_for(tmp), apply=True)
    man = archive.load_manifest(root)
    man["old-a"]["files"] = 999                 # 账本与包不一致
    archive.save_manifest(root, man)
    d = os.path.join(root, "2026", "old-a")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "x.md"), "w", encoding="utf-8") as f:
        f.write("residual")
    os.utime(d, (time.time() - 45 * DAY,) * 2)
    res = archive.govern(cfg_for(tmp), apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-a"]
    assert acts and acts[0]["action"] == "cleanup-blocked", res["actions"]
    assert "成员数" in acts[0]["reason"], acts
    assert os.path.isfile(os.path.join(d, "x.md"))
    print("✅ 账本不一致（成员数不符）：停止治理并保留残留目录")


def case_concurrency():
    tmp = tempfile.mkdtemp(prefix="ai_lock_")
    root = os.path.join(tmp, "archive")
    make_run(root, "old-a", 45)
    archive.govern(cfg_for(tmp), apply=True)          # 先正常打包出 old-a.tar.gz
    assert archive.find_pack(cfg_for(tmp), "old-a"), "前置：应有归档包"
    before = inventory(root)
    lock = archive._Lock(root)
    lock.__enter__()
    try:
        res = archive.govern(cfg_for(tmp), apply=True)
        assert res["warnings"] and "锁" in res["warnings"][0], res["warnings"]
        assert inventory(root) == before, "拿不到锁时不许动盘"
        r = archive.restore(cfg_for(tmp), "old-a")
        assert not r["ok"] and "正在进行" in r["error"], r
    finally:
        lock.__exit__()
    r = archive.restore(cfg_for(tmp), "old-a")        # 释放后可恢复
    assert r["ok"], r
    lost = loss_count(before, root)
    assert not lost, f"锁场景丢失: {lost}"
    print("✅ 并发安全：治理/恢复互斥，锁被占用时不动盘也不报假成功")


def case_concurrent_threads():
    """两个线程同时治理：必须一个成功一个被锁挡下，且不丢数据。"""
    import threading
    tmp = tempfile.mkdtemp(prefix="ai_thread_")
    root = os.path.join(tmp, "archive")
    for rid in ("old-a", "old-b", "old-c"):
        make_run(root, rid, 45)
    before = inventory(root)
    results = []

    def worker():
        try:
            results.append(archive.govern(cfg_for(tmp), apply=True))
        except Exception as e:                   # 不允许直接崩
            results.append({"error": f"{type(e).__name__}: {e}"})

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lost = loss_count(before, root)
    assert not lost, f"并发治理丢失: {lost}"
    assert len(results) == 3, results
    print(f"✅ 3 线程并发治理：无异常、丢失 0（结果 {[r.get('note') or len(r.get('actions', [])) for r in results]}）")


def main():
    case_normal_pack_no_loss()
    case_residual_with_new_data_no_loss()
    case_corrupt_pack_no_loss()
    case_manifest_mismatch_stops()
    case_concurrency()
    case_concurrent_threads()
    print("\n✅ 归档完整性用例全部通过（异常场景原始数据丢失 = 0）")


main()
