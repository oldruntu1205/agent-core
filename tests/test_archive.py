"""交付物归档区体积治理：python tests/test_archive.py

覆盖：默认关闭不改盘 / 老目录压缩 / 控制台仍可查 / restore 逐字节一致 / 超上限淘汰（开与关）/
淘汰必须已在 git 提交 / 幂等 / 残留目录只清理不重打包 / 包校验与损坏拒绝 / 恶意包成员拒绝 /
查询去重与排序 / 不碰归档区之外的结构 / 压不动就跳过 / 互斥锁。
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import archive                    # noqa: E402
from core.console import APIError, ConsoleAPI   # noqa: E402

MB = 1024 * 1024
DAY = 86400


def _utime(path, ts):
    try:
        os.utime(path, (ts, ts))
    except OSError:
        pass


def sh(args, cwd):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, f"{' '.join(args)} → exit {p.returncode}: {p.stderr[:300]}"


def make_runs(tmp, spec, blob=0, pad=0):
    """spec: [(run_id, age_days)] → 造 <tmp>/archive/2026/<run_id>/ 交付物；返回 archive 根

    pad  = 可压缩的填充文本字节数（模拟真实交付物，打包会变小）
    blob = 随机字节（不可压缩，用来验证「压不动就跳过」）
    """
    root = os.path.join(tmp, "archive")
    for rid, age in spec:
        ts = time.time() - age * DAY
        d = os.path.join(root, "2026", rid)
        os.makedirs(os.path.join(d, "tasks"), exist_ok=True)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write(f"# 交付：{rid}\n\n正文 {rid}\n")
        with open(os.path.join(d, "report.md"), "w", encoding="utf-8") as f:
            f.write(f"# 团队交付 {rid}\n\n| 项 | 结论 |\n|---|---|\n| 验收 | 通过 |\n")
        with open(os.path.join(d, "tasks", "t1.md"), "w", encoding="utf-8") as f:
            f.write(f"# t1\n\n{rid} 的产出\n")
        if pad:
            line = "归档区体积治理：老的交付物打包成 tar.gz，需要时再解回。\n"
            with open(os.path.join(d, "filler.md"), "w", encoding="utf-8") as f:
                f.write((line * (pad // len(line.encode("utf-8")) + 2))[:pad])
        if blob:
            with open(os.path.join(d, "blob.bin"), "wb") as f:
                f.write(os.urandom(blob))
        with open(os.path.join(d, "team.json"), "w", encoding="utf-8") as f:
            json.dump({"id": rid, "goal": f"目标 {rid}", "state": "delivered",
                       "created": "2026-01-01T00:00:00", "error": None, "cost": 0.01,
                       "acceptance": ["x"], "tasks": [{"id": "t1", "status": "done"}],
                       "audit": {"verdict": "pass"}, "cost_by_role": {}, "cost_by_harness": {},
                       "deliverable_path": d, "deliverable": "d", "final": "f"},
                      f, ensure_ascii=False, indent=2)
        _utime(d, ts)                       # 目录 mtime = 年龄（打包/淘汰都按它判断）
    return root


def snapshot(root):
    out = {}
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root).replace("\\", "/")] = fh.read()
    return out


def case_default_off():
    tmp = tempfile.mkdtemp(prefix="arch_off_")
    make_runs(tmp, [("old-1", 45)])
    before = snapshot(tmp)
    res = archive.govern({"deliverables_dir": tmp}, apply=True)
    assert res["enabled"] is False and "未配置" in res["note"], res
    assert snapshot(tmp) == before, "未配置 team.archive 时不该改盘"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 未配置 team.archive → 空转，一个字节都不动")


def case_pack_and_query():
    tmp = tempfile.mkdtemp(prefix="arch_pack_")
    root = make_runs(tmp, [("old-1", 45), ("old-2", 40), ("fresh-1", 0)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 0, "compress_after_days": 30}}
    before = snapshot(root)

    res = archive.govern(cfg, apply=True)
    acts = {a["run_id"]: a["action"] for a in res["actions"]}
    assert acts == {"old-1": "pack", "old-2": "pack"}, acts
    assert os.path.isdir(os.path.join(root, "2026", "fresh-1")), "新目录不该被压缩"
    for rid in ("old-1", "old-2"):
        assert not os.path.isdir(os.path.join(root, "2026", rid)), f"{rid} 应已打包删目录"
        assert os.path.isfile(os.path.join(root, "2026", rid + ".tar.gz")), "缺包"
        assert os.path.isfile(os.path.join(root, "2026", rid + ".team.json")), "缺旁挂 team.json"
    print("✅ 压缩：2 个旧目录 → tar.gz + 旁挂 team.json，新目录不动")

    api = ConsoleAPI(SimpleNamespace(), cfg=cfg)
    got = api.get_team("old-1")
    assert got["goal"] == "目标 old-1" and got["state"] == "delivered", got
    # P2-06 契约变更：压缩后的交付物不再报 404（"读不到"与"从未产出"无法区分），
    # 改为 200 + 结构化 archive 状态 + restore 提示。断言比旧版更严（必须给出 state/rel/hint）。
    dl = api.get_team_deliverable("old-1")
    assert dl["state"] == "packed", dl
    assert dl["archive"]["rel"].endswith("old-1.tar.gz"), dl
    assert f"archivectl.py --restore old-1" in dl["hint"], dl
    print("✅ 压缩后控制台仍能查到记录；交付物接口返回 packed 状态 + restore 提示（不再 404）")

    r = archive.restore(cfg, "old-1")
    assert r["ok"], r
    after = snapshot(root)
    for rel, data in before.items():
        if rel.startswith("2026/old-1/"):
            assert after.get(rel) == data, f"restore 后内容不一致: {rel}"
    assert os.path.isfile(os.path.join(root, "2026", "old-1.tar.gz")), "restore 不该删掉包"
    print("✅ restore 解回内容逐字节一致，包保留")

    res2 = archive.govern(cfg, apply=True)
    assert not res2["actions"], f"重复 apply 不该再有动作: {res2['actions']}"
    print("✅ 幂等：重复 apply 无多余动作")
    shutil.rmtree(tmp, ignore_errors=True)


def case_cap_without_evict():
    tmp = tempfile.mkdtemp(prefix="arch_cap_")
    root = make_runs(tmp, [("old-1", 45), ("old-2", 40)], pad=20000)
    archive.govern({"deliverables_dir": tmp,
                    "archive": {"max_mb": 60, "compress_after_days": 30}}, apply=True)
    total = archive.dir_bytes(root)
    cfg = {"deliverables_dir": tmp,
           "archive": {"max_mb": (total - 1) / MB, "compress_after_days": 30, "evict": False}}
    res = archive.govern(cfg, apply=True)
    assert len(archive.list_packs(root)) == 2, "evict=false 时不许删包"
    assert any("evict=false" in w for w in res["warnings"]), res["warnings"]
    assert res["over_cap"], res["total_mb"]
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 超上限但 evict=false → 只压缩不删包，并明确提示")


def case_evict():
    tmp = tempfile.mkdtemp(prefix="arch_evict_")
    root = make_runs(tmp, [("old-1", 50), ("old-2", 40)], pad=20000)
    archive.govern({"deliverables_dir": tmp,
                    "archive": {"max_mb": 60, "compress_after_days": 30}}, apply=True)
    total = archive.dir_bytes(root)
    cfg = {"deliverables_dir": tmp,
           "archive": {"max_mb": (total - 1) / MB, "compress_after_days": 30,
                       "evict": True, "evict_requires_commit": False}}
    res = archive.govern(cfg, apply=True)
    evicted = [a["run_id"] for a in res["actions"] if a["action"] == "evict"]
    assert evicted == ["old-1"], f"应先淘汰最老的（old-1，50 天），实际 {evicted}"
    assert [p["run_id"] for p in archive.list_packs(root)] == ["old-2"], "降到上限内就该停手"
    man = archive.load_manifest(root)
    assert man["old-1"]["status"] == "evicted" and man["old-2"]["status"] == "packed", man
    api = ConsoleAPI(SimpleNamespace(), cfg=cfg)
    assert api.get_team("old-1")["goal"] == "目标 old-1", "旁挂记录应保留，历史仍可查"
    with open(os.path.join(root, archive.GOVLOG), encoding="utf-8") as f:
        assert "EVICT" in f.read(), "淘汰必须留痕"
    r = archive.restore(cfg, "old-1")
    assert not r["ok"] and "淘汰" in r["error"], r
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ evict=true 超上限：先淘汰最老的包、降到上限内即停、账本+日志留痕、旁挂记录仍在")


def case_evict_requires_commit():
    """淘汰前置条件：包必须已在 deliverables 的 git 提交里，否则拒绝删（L1 必改项 1/3）"""
    tmp = tempfile.mkdtemp(prefix="arch_commit_")
    root = make_runs(tmp, [("old-1", 50), ("old-2", 40)], pad=20000)
    archive.govern({"deliverables_dir": tmp,
                    "archive": {"max_mb": 60, "compress_after_days": 30}}, apply=True)
    total = archive.dir_bytes(root)
    cfg = {"deliverables_dir": tmp,
           "archive": {"max_mb": (total - 1) / MB, "compress_after_days": 30, "evict": True}}
    res = archive.govern(cfg, apply=True)
    assert len(archive.list_packs(root)) == 2, "还没进 git 提交时不许淘汰"
    assert any("git" in w for w in res["warnings"]), res["warnings"]

    sh(["git", "init", "-q"], tmp)
    sh(["git", "add", "-A"], tmp)
    sh(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "packs"], tmp)
    res = archive.govern(cfg, apply=True)
    assert any(a["action"] == "evict" for a in res["actions"]), res["actions"]
    assert len(archive.list_packs(root)) == 1, "提交后即可按策略淘汰"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 淘汰前置：未进 git 提交 → 拒绝删；提交后才允许淘汰")


def case_evict_requires_identical_blob():
    """淘汰前置：HEAD 里的包必须与本地包**逐字节一致**（只同路径已提交不够）"""
    tmp = tempfile.mkdtemp(prefix="arch_ident_")
    root = make_runs(tmp, [("old-1", 50), ("old-2", 40)], pad=20000)
    archive.govern({"deliverables_dir": tmp,
                    "archive": {"max_mb": 60, "compress_after_days": 30}}, apply=True)
    sh(["git", "init", "-q"], tmp)
    sh(["git", "add", "-A"], tmp)
    sh(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "packs"], tmp)
    # 老包被重打过（内容与 HEAD 不同）→ 删了就救不回旧版本，必须拒绝淘汰
    old_pack = os.path.join(root, "2026", "old-1.tar.gz")
    with open(old_pack, "ab") as f:
        f.write(b"regenerated-after-commit")
    _utime(old_pack, time.time() - 50 * DAY)      # 保持「最老」，否则淘汰会先挑另一个包
    total = archive.dir_bytes(root)
    cfg = {"deliverables_dir": tmp,
           "archive": {"max_mb": (total - 1) / MB, "compress_after_days": 30, "evict": True}}
    res = archive.govern(cfg, apply=True)
    assert len(archive.list_packs(root)) == 2, "内容与提交不一致时不许淘汰"
    assert any("内容不一致" in w for w in res["warnings"]), res["warnings"]
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 淘汰前置：包与 HEAD blob 内容不一致 → 拒绝淘汰（不是「路径存在就放行」）")


def case_partial_cleanup():
    """残留目录：包与账本完整、残留内容全部在包里 → 只清残留，不重打包（P0-04 正向用例）"""
    tmp = tempfile.mkdtemp(prefix="arch_partial_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)
    pack = os.path.join(root, "2026", "old-1.tar.gz")
    sha0 = archive._sha256(pack)
    d = os.path.join(root, "2026", "old-1")
    # 用包里的真实成员重建一份残留目录（内容与包逐字节一致 = 删掉不丢数据）
    with tarfile.open(pack, "r:gz") as tf:
        member = next(m for m in tf.getmembers() if m.isfile())
        data = tf.extractfile(member).read()
    rel = member.name.split("/", 1)[1]
    os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
    with open(os.path.join(d, rel), "wb") as f:
        f.write(data)
    _utime(d, time.time() - 45 * DAY)

    res = archive.govern(cfg, apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-1"]
    assert acts and acts[0]["action"] == "cleanup", res["actions"]
    assert not os.path.isdir(d), "残留目录应被清掉"
    assert archive._sha256(pack) == sha0, "完整包不该被残缺目录重打包覆盖"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 残留目录（内容全在包内）：只清理不重打包，完整包的 sha256 不变")


def case_cleanup_blocks_foreign_data():
    """残留目录含包外新文件/被改内容 → 拒绝删除并转人工（P0-04 核心：不允许丢数据）"""
    tmp = tempfile.mkdtemp(prefix="arch_foreign_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)
    pack = os.path.join(root, "2026", "old-1.tar.gz")
    sha0 = archive._sha256(pack)
    d = os.path.join(root, "2026", "old-1")
    os.makedirs(d)
    with open(os.path.join(d, "leftover.md"), "w", encoding="utf-8") as f:
        f.write("打包之后才写入的内容——包里没有，删了就真丢了")
    _utime(d, time.time() - 45 * DAY)

    res = archive.govern(cfg, apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-1"]
    assert acts and acts[0]["action"] == "cleanup-blocked", res["actions"]
    assert "包外内容" in acts[0]["reason"], acts
    assert os.path.isfile(os.path.join(d, "leftover.md")), "包外数据必须原样保留"
    assert archive._sha256(pack) == sha0, "包不该被动过"
    man = archive.load_manifest(root)
    assert man["old-1"].get("cleanup_blocked", {}).get("reason"), "异常必须记进账本"
    with open(os.path.join(root, archive.GOVLOG), encoding="utf-8") as f:
        assert "CLEANUP-BLOCKED" in f.read(), "异常必须留痕"
    assert any("未清理" in w for w in res["warnings"]), res["warnings"]

    # 人工处理后再跑一次：内容仍是包外的 → 继续拒绝（幂等，不会"第二次就删"）
    res2 = archive.govern(cfg, apply=True)
    acts2 = [a for a in res2["actions"] if a["run_id"] == "old-1"]
    assert acts2 and acts2[0]["action"] == "cleanup-blocked", res2["actions"]
    assert os.path.isfile(os.path.join(d, "leftover.md"))
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 残留目录含包外数据：拒绝删除、原样保留、账本+日志留痕、重复治理不偷偷删除")


def case_cleanup_blocks_corrupt_pack():
    """包被截断/替换（sha256 与账本不一致）→ 不删残留目录（那是唯一完好的副本来源）"""
    tmp = tempfile.mkdtemp(prefix="arch_corrupt_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)
    pack = os.path.join(root, "2026", "old-1.tar.gz")
    d = os.path.join(root, "2026", "old-1")
    os.makedirs(d)
    with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
        f.write("残留副本")
    _utime(d, time.time() - 45 * DAY)
    with open(pack, "ab") as f:                    # 包被追加垃圾 → sha256 不再匹配账本
        f.write(b"tampered")

    res = archive.govern(cfg, apply=True)
    acts = [a for a in res["actions"] if a["run_id"] == "old-1"]
    assert acts and acts[0]["action"] == "cleanup-blocked", res["actions"]
    assert "sha256" in acts[0]["reason"], acts
    assert os.path.isdir(d), "损坏包不得触发原目录删除"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 损坏包（sha256 与账本不一致）：不触发残留目录删除")


def case_restore_rejects_members():
    """restore 成员白名单：越界路径 / 其他 run 的成员 / 链接一律拒绝（L1 必改项 2）"""
    tmp = tempfile.mkdtemp(prefix="arch_evil_")
    ydir = os.path.join(tmp, "archive", "2026")
    os.makedirs(ydir)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}

    def build(rid, members):
        with tarfile.open(os.path.join(ydir, rid + ".tar.gz"), "w:gz") as tf:
            for name, data in members:
                if data is None:                        # 符号链接成员
                    ti = tarfile.TarInfo(name)
                    ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
                    tf.addfile(ti)
                else:
                    ti = tarfile.TarInfo(name)
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))

    build("evil-dotdot", [("../evil.md", b"x")])
    r = archive.restore(cfg, "evil-dotdot")
    assert not r["ok"] and "可疑成员" in r["error"], r

    build("evil-other", [("other-run/x.md", b"x")])
    r = archive.restore(cfg, "evil-other")
    assert not r["ok"] and "不在" in r["error"], r

    build("evil-link", [("evil-link/x.md", b"ok"), ("evil-link/link", None)])
    r = archive.restore(cfg, "evil-link")
    assert not r["ok"] and "链接" in r["error"], r
    for rid in ("evil-dotdot", "evil-other", "evil-link"):
        assert not os.path.exists(os.path.join(ydir, rid)), f"拒绝时不得留下目标目录 {rid}"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ restore 成员白名单：越界路径 / 别的 run 的成员 / 链接全部拒绝，且不留半成品")


def case_load_order_and_state():
    """查询：按任务 created 排序（不看旁挂 mtime）、同 id 目录优先、淘汰状态可见（L1 必改项 3）"""
    tmp = tempfile.mkdtemp(prefix="arch_order_")
    root = make_runs(tmp, [("old-task", 45), ("new-task", 0)], pad=20000)
    p = os.path.join(root, "2026", "new-task", "team.json")
    with open(p, encoding="utf-8") as f:
        v = json.load(f)
    v["created"] = "2026-12-01T00:00:00"
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)          # old-task 被打包，旁挂 mtime 是「现在」

    api = ConsoleAPI(SimpleNamespace(), cfg=cfg)
    ids = [r["id"] for r in api.list_teams()]
    assert ids[:2] == ["new-task", "old-task"], f"应按 created 排序，实际 {ids}"
    total = archive.dir_bytes(root)
    cfg2 = {"deliverables_dir": tmp,
            "archive": {"max_mb": (total - 1) / MB, "compress_after_days": 30,
                        "evict": True, "evict_requires_commit": False}}
    archive.govern(cfg2, apply=True)
    api2 = ConsoleAPI(SimpleNamespace(), cfg=cfg2)
    assert api2.get_team("old-task")["archive_state"] == "evicted", api2.get_team("old-task")
    # P2-06 契约变更：淘汰后不再 404，改为 200 + state=evicted + 恢复指引
    dl = api2.get_team_deliverable("old-task")
    assert dl["state"] == "evicted", dl
    assert "淘汰" in dl["hint"], dl
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 查询：按 created 排序、目录优先于旁挂、淘汰状态可见且接口说明清楚")


def case_verify_and_corrupt():
    tmp = tempfile.mkdtemp(prefix="arch_ver_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)
    v = archive.verify(cfg)
    assert v["items"] and not v["bad"], v
    with open(os.path.join(root, "2026", "old-1.tar.gz"), "ab") as f:
        f.write(b"corrupt")
    v = archive.verify(cfg)
    assert v["bad"] and v["bad"][0]["status"] == "mismatch", v
    r = archive.restore(cfg, "old-1")
    assert not r["ok"] and "sha256" in r["error"], r
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 校验：正常一致；包被改动 → verify 报 mismatch、restore 拒绝解出")


def case_scope_guard():
    tmp = tempfile.mkdtemp(prefix="arch_scope_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    os.makedirs(os.path.join(root, "keepme"))
    with open(os.path.join(root, "notes.txt"), "w", encoding="utf-8") as f:
        f.write("x")
    os.makedirs(os.path.join(root, "2026", "_meta"))
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    archive.govern(cfg, apply=True)
    assert os.path.isdir(os.path.join(root, "keepme")), "非年份目录不该被碰"
    assert os.path.isfile(os.path.join(root, "notes.txt")), "归档区根下的散文件不该被碰"
    assert os.path.isdir(os.path.join(root, "2026", "_meta")), "下划线目录不该被碰"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 范围守卫：只处理 archive/<年份>/<run_id>/，其它结构一律不碰")


def case_skip_incompressible():
    tmp = tempfile.mkdtemp(prefix="arch_skip_")
    root = make_runs(tmp, [("old-bin", 45)], blob=8192)     # 随机字节压不动
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 60, "compress_after_days": 30}}
    res = archive.govern(cfg, apply=True)
    act = res["actions"][0]
    assert act["action"] == "skip", act
    assert os.path.isdir(os.path.join(root, "2026", "old-bin")), "压不动时应保留原目录"
    assert not os.path.exists(os.path.join(root, "2026", "old-bin.tar.gz")), "不该留半套包"
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 压不动（随机二进制）→ 跳过并保留原目录，不留半套包")


def case_lock():
    tmp = tempfile.mkdtemp(prefix="arch_lock_")
    root = make_runs(tmp, [("old-1", 45)], pad=20000)
    cfg = {"deliverables_dir": tmp, "archive": {"max_mb": 0, "compress_after_days": 30}}
    held = archive._Lock(root)
    held.__enter__()                     # 同进程再取一次也必须失败（OS 锁 + 进程内保险）
    try:
        res = archive.govern(cfg, apply=True)
        assert res["warnings"] and "锁" in res["warnings"][0], res["warnings"]
        assert os.path.isdir(os.path.join(root, "2026", "old-1")), "拿不到锁时不该动盘"
    finally:
        held.__exit__()
    res = archive.govern(cfg, apply=True)
    assert any(a["action"] == "pack" for a in res["actions"]), res["actions"]
    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 互斥锁：锁被占用时不动盘并告警；释放后正常治理")


def main():
    case_default_off()
    case_pack_and_query()
    case_cap_without_evict()
    case_evict()
    case_evict_requires_commit()
    case_evict_requires_identical_blob()
    case_partial_cleanup()
    case_cleanup_blocks_foreign_data()
    case_cleanup_blocks_corrupt_pack()
    case_restore_rejects_members()
    case_load_order_and_state()
    case_verify_and_corrupt()
    case_scope_guard()
    case_skip_incompressible()
    case_lock()
    print("\n✅ 归档体积治理用例全部通过")


main()
