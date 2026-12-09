"""R2-P2-06 归档交付物访问 7 态核验：python tests/test_archive_access_r2.py

L1 要求（阶段 E）覆盖：active / archived / packed / restored / evicted / corrupted / missing。
同时验证：
  - 用 Manifest + Run ID 解析路径（持久化的旧绝对路径失效也能找到）
  - 解析后路径必须在 deliverables 根内（恶意路径/符号链接越界拒绝）
  - 读取交付物**不触发**自动解压或写入
  - 重启后（新 ConsoleAPI 实例）仍能恢复记录与访问路径
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import archive                       # noqa: E402
from core.console import APIError, ConsoleAPI  # noqa: E402

DAY = 86400


class O:
    adapters = {}
    jobs = {}
    queue = None
    router = type("R", (), {"cfg": {"default": "x"}})()


def make_run(base, rid, age_days=0, pad=12000):
    d = os.path.join(base, rid)
    os.makedirs(os.path.join(d, "tasks"), exist_ok=True)
    with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
        f.write(f"# 交付 {rid}\n" + "正文" * (pad // 6))
    with open(os.path.join(d, "report.md"), "w", encoding="utf-8") as f:
        f.write(f"# 报告 {rid}\n")
    if age_days:
        ts = __import__("time").time() - age_days * DAY
        os.utime(d, (ts, ts))
    return d


def team_json(path, rid):
    with open(os.path.join(path, "team.json"), "w", encoding="utf-8") as f:
        json.dump({"id": rid, "goal": f"目标 {rid}", "state": "delivered",
                   "created": "2026-01-01T00:00:00", "error": None, "cost": 0.01,
                   "acceptance": ["x"], "tasks": [{"id": "t1", "status": "done"}],
                   "audit": {"verdict": "pass"}, "cost_by_role": {}, "cost_by_harness": {},
                   "deliverable_path": path, "deliverable": "d", "final": "f"},
                  f, ensure_ascii=False)


def api_for(base):
    return ConsoleAPI(O(), cfg={"team": {"deliverables_dir": base}})


def case_active_and_restart():
    base = tempfile.mkdtemp(prefix="r2e_active_")
    try:
        d = make_run(base, "run-active")
        team_json(d, "run-active")
        api = api_for(base)
        v = api.get_team_deliverable("run-active")
        assert v["state"] == "active" and "deliverable.md" in v["texts"], v
        # 重启：新实例只从磁盘恢复
        api2 = api_for(base)
        team = api2.get_team("run-active")
        assert team["id"] == "run-active"
        v2 = api2.get_team_deliverable("run-active")
        assert v2["state"] == "active" and v2["texts"], v2
        print("✅ active：可读；重启后记录与访问路径都能恢复")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_archived_dir():
    """archive/<year>/<id>/（未压缩）→ archived，不依赖记录里的旧路径。"""
    base = tempfile.mkdtemp(prefix="r2e_arch_")
    try:
        d = os.path.join(base, "archive", "2026", "run-arch")
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("归档目录正文")
        team_json(d, "run-arch")
        # 记录里的绝对路径故意写成失效的旧机器路径
        api = api_for(base)
        api.teams["run-arch"] = {"id": "run-arch", "goal": "g", "state": "delivered",
                                 "created": "2026-01-01T00:00:00", "run": None,
                                 "persisted": {"id": "run-arch",
                                               "deliverable_path": "/old/machine/run-arch"}}
        v = api.get_team_deliverable("run-arch")
        assert v["state"] == "archived" and "归档目录正文" in v["texts"]["deliverable.md"], v
        print("✅ archived（未压缩归档目录）：按 Run ID 解析，不依赖过期绝对路径")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_packed_and_no_auto_extract():
    base = tempfile.mkdtemp(prefix="r2e_pack_")
    try:
        root = os.path.join(base, "archive")
        d = os.path.join(root, "2026", "run-pack")
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("待压缩正文" * 500)
        team_json(d, "run-pack")
        ts = __import__("time").time() - 45 * DAY
        os.utime(d, (ts, ts))
        cfg = {"deliverables_dir": base, "archive": {"max_mb": 0, "compress_after_days": 30}}
        archive.govern(cfg, apply=True)
        assert not os.path.isdir(d), "前置：目录应已被压缩"
        api = api_for(base)
        v = api.get_team_deliverable("run-pack")
        assert v["state"] == "packed", v
        assert v["files"] == [] and v["texts"] == {}, "压缩后不应返回正文"
        assert "archivectl.py --restore run-pack" in v["hint"], v
        assert not os.path.isdir(d), "读取交付物不得自动解压（禁止隐式写入）"
        print("✅ packed：返回归档状态与恢复方式；读取不触发解压")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_restored():
    base = tempfile.mkdtemp(prefix="r2e_restore_")
    try:
        root = os.path.join(base, "archive")
        d = os.path.join(root, "2026", "run-restore")
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("恢复后的正文" * 500)
        team_json(d, "run-restore")
        ts = __import__("time").time() - 45 * DAY
        os.utime(d, (ts, ts))
        cfg = {"deliverables_dir": base, "archive": {"max_mb": 0, "compress_after_days": 30}}
        archive.govern(cfg, apply=True)
        r = archive.restore(cfg, "run-restore")
        assert r["ok"], r
        api = api_for(base)
        v = api.get_team_deliverable("run-restore")
        assert v["state"] == "restored", v
        assert "恢复后的正文" in v["texts"]["deliverable.md"], v
        print("✅ restored：解回后可正常访问（状态 restored）")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_evicted():
    base = tempfile.mkdtemp(prefix="r2e_evict_")
    try:
        root = os.path.join(base, "archive")
        d = os.path.join(root, "2026", "run-evict")
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("将被淘汰" * 500)
        team_json(d, "run-evict")
        ts = __import__("time").time() - 50 * DAY
        os.utime(d, (ts, ts))
        cfg = {"deliverables_dir": base, "archive": {"max_mb": 0, "compress_after_days": 30}}
        archive.govern(cfg, apply=True)
        total = archive.dir_bytes(root)
        cfg2 = {"deliverables_dir": base,
                "archive": {"max_mb": (total - 1) / (1024 * 1024), "compress_after_days": 30,
                            "evict": True, "evict_requires_commit": False}}
        archive.govern(cfg2, apply=True)
        api = api_for(base)
        v = api.get_team_deliverable("run-evict")
        assert v["state"] == "evicted", v
        assert "淘汰" in v["hint"] and v["archive"].get("tar"), v
        print("✅ evicted：明确淘汰状态 + 可用恢复信息")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_corrupted():
    base = tempfile.mkdtemp(prefix="r2e_bad_")
    try:
        root = os.path.join(base, "archive")
        d = os.path.join(root, "2026", "run-bad")
        os.makedirs(d)
        with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
            f.write("原始正文" * 500)
        team_json(d, "run-bad")
        ts = __import__("time").time() - 45 * DAY
        os.utime(d, (ts, ts))
        cfg = {"deliverables_dir": base, "archive": {"max_mb": 0, "compress_after_days": 30}}
        archive.govern(cfg, apply=True)
        pack = os.path.join(root, "2026", "run-bad.tar.gz")
        with open(pack, "ab") as f:
            f.write(b"tampered")          # 破坏包内容 → 与账本 sha256 不符
        api = api_for(base)
        v = api.get_team_deliverable("run-bad")
        assert v["state"] == "corrupted", v
        assert "完整性" in v["hint"] or "sha256" in v["hint"], v
        assert not os.path.isdir(d), "损坏包不得被自动解压"
        r = archive.restore(cfg, "run-bad")
        assert not r["ok"] and "sha256" in r["error"], r
        print("✅ corrupted：报告完整性错误、禁止自动解压、restore 拒绝")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def case_missing_and_escape():
    base = tempfile.mkdtemp(prefix="r2e_miss_")
    outside = tempfile.mkdtemp(prefix="r2e_out_")
    try:
        api = api_for(base)
        api.teams["run-missing"] = {"id": "run-missing", "goal": "g", "state": "delivered",
                                    "created": "2026-01-01T00:00:00", "run": None}
        try:
            api.get_team_deliverable("run-missing")
        except APIError as e:
            assert e.status == 404, e.status
        else:
            raise AssertionError("缺失必须 404")
        # 越界路径（指向 deliverables 之外）必须被忽略 → 最终 404
        api.teams["run-escape"] = {"id": "run-escape", "goal": "g", "state": "delivered",
                                   "created": "2026-01-01T00:00:00", "run": None,
                                   "persisted": {"id": "run-escape",
                                                 "deliverable_path": outside}}
        try:
            api.get_team_deliverable("run-escape")
        except APIError as e:
            assert e.status == 404, e.status
        else:
            raise AssertionError("越界路径必须被忽略")
        # 符号链接越界（有权限时验证）
        link = os.path.join(base, "run-link")
        made = False
        try:
            os.symlink(outside, link, target_is_directory=True)
            made = True
        except (OSError, NotImplementedError):
            made = False
        if made:
            api.teams["run-link"] = {"id": "run-link", "goal": "g", "state": "delivered",
                                     "created": "2026-01-01T00:00:00", "run": None,
                                     "persisted": {"id": "run-link", "deliverable_path": link}}
            try:
                api.get_team_deliverable("run-link")
            except APIError as e:
                assert e.status == 404, e.status
            else:
                raise AssertionError("符号链接越界必须被拒绝")
        print("✅ missing：404；恶意路径与符号链接越界被拒绝")
    finally:
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(outside, ignore_errors=True)


def main():
    case_active_and_restart()
    case_archived_dir()
    case_packed_and_no_auto_extract()
    case_restored()
    case_evicted()
    case_corrupted()
    case_missing_and_escape()
    print("\n✅ R2-P2-06 归档访问 7 态用例全部通过")


main()
