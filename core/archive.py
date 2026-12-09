"""交付物归档区（<deliverables_dir>/archive/）的体积治理。

为什么要治理（不是洁癖）：
  archive/<year>/<run_id>/ 是"完整保留"的，只增不减。而 deliverables 整体会被
  tools/backup_deliverables.py 推到私有仓库，那个脚本有硬闸门 max_mb（默认 100MB）——
  归档无限增长最终让每日备份直接 exit=2 失效（只打印一行 ⛔，没人盯得住）。

三段式（可逆优先，删载荷必须显式开启）：
  1. report  只读报表：总量 / 整体 deliverables 占比 / 年份分布 / 是否超限
  2. pack    mtime 超过 compress_after_days 的 run 目录 → <year>/<run_id>.tar.gz（可 restore 解回）；
             team.json 抽成旁挂 <year>/<run_id>.team.json，控制台无需解包仍能查到这条记录
  3. evict   压缩后仍超 max_mb → 按最老优先删 tar.gz（**只有 evict: true 才做**，且默认要求
             该包已在 deliverables 的 git 提交里 —— 删掉工作区文件后仍能从 .git 对象恢复）

配置（team.archive；不配 = 关闭，行为与旧版完全一致）：
    team:
      archive:
        max_mb: 60                 # 归档区上限；0 = 不设上限
        compress_after_days: 30    # mtime 老于 N 天就打包（0 = 不压缩）
        evict: false               # true 才允许「超上限删最老的包」
        min_pack_kb: 4             # 小于 N KB 不打包（小文本打包反而更大）
        evict_requires_commit: true  # 淘汰前要求包已在 git 提交里（本地对象库可恢复）

安全边界（2026-12 经 L1 审查修正；V0.2.1 补强"残留清理前校验"）：
  - 只处理 archive/<4 位年份>/<run_id>/ 与 <run_id>.tar.gz 两种结构，别的一律不碰
  - 打包事务顺序：写 .tmp → **逐成员解压核对字节数 + 逐文件内容哈希** → 原子 rename →
    写旁挂 → 记账 → 再比对目录与包的逐文件哈希 → 才删目录；目录删不干净时**保留包与账本**
    （下次只清理残留目录，不重打包覆盖完整包）
  - 清理残留目录前必须重新验证：账本字段齐全、包 sha256 与账本一致、包内成员数与字节数一致、
    残留目录里的**每个文件都在包内且内容哈希相同**；否则不删，写 _manifest.json 的
    `cleanup_blocked` 并进治理日志（人工处理）
  - restore 先在临时目录里按「成员必须在 <run_id>/ 下、且必须是普通文件/目录」校验并解包，
    校验通过才替换目标；--force 时先把旧目录改名保留，不直接删
  - 归档 / 备份 / 恢复共用同一把操作系统文件锁（Windows: msvcrt.locking / POSIX: flock），
    进程被杀由内核释放；备份脚本调 govern() 时也走这把锁
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime

MANIFEST = "_manifest.json"
GOVLOG = "_governance.log"
LOCKNAME = ".govern.lock"
SIDECAR_SUFFIX = ".team.json"
PACK_SUFFIX = ".tar.gz"
MB = 1024 * 1024


# ---------------------------------------------------------------- 配置与路径
def _team_cfg(cfg):
    """兼容两种入参：整份配置（含 team 段）或团队段本身（TeamRunner/测试都这么传）。"""
    if isinstance(cfg, dict) and isinstance(cfg.get("team"), dict):
        return cfg["team"]
    return cfg if isinstance(cfg, dict) else {}


def deliverables_base(cfg) -> str:
    d = _team_cfg(cfg).get("deliverables_dir") or "deliverables"
    return os.path.abspath(os.path.expanduser(str(d)))


def archive_root(cfg) -> str:
    return os.path.join(deliverables_base(cfg), "archive")


def policy(cfg) -> dict:
    a = _team_cfg(cfg).get("archive") or {}

    def _num(key, default, cast):
        v = a.get(key)
        if v is None:
            return default
        try:
            return cast(v)
        except (TypeError, ValueError):
            return default

    return {"max_mb": _num("max_mb", 0.0, float),
            "compress_after_days": _num("compress_after_days", 0, int),
            "evict": bool(a.get("evict", False)),
            "min_pack_kb": max(0.0, _num("min_pack_kb", 4.0, float)),
            "evict_requires_commit": bool(a.get("evict_requires_commit", True))}


def policy_enabled(p: dict) -> bool:
    return p["max_mb"] > 0 or p["compress_after_days"] > 0


# ---------------------------------------------------------------- 度量
def dir_bytes(path: str) -> int:
    """目录内所有文件的字节数（不存在 → 0）。"""
    total = 0
    if not os.path.isdir(path):
        return 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                continue
    return total


def _scan(path: str):
    """(文件数, 总字节数)：打包前后比对用。"""
    n = size = 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            try:
                size += os.path.getsize(os.path.join(dp, f))
                n += 1
            except OSError:
                continue
    return n, size


def _year_dirs(root: str):
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        if name.startswith("_") or name.startswith("."):
            continue
        p = os.path.join(root, name)
        if len(name) == 4 and name.isdigit() and os.path.isdir(p):
            out.append((name, p))
    return out


def list_runs(root: str) -> list[dict]:
    """未压缩的 run 目录：archive/<year>/<run_id>/"""
    runs = []
    for year, ydir in _year_dirs(root):
        for rid in sorted(os.listdir(ydir)):
            p = os.path.join(ydir, rid)
            if rid.startswith("_") or rid.startswith(".") or not os.path.isdir(p):
                continue
            runs.append({"year": year, "run_id": rid, "path": p,
                         "mtime": os.path.getmtime(p), "bytes": dir_bytes(p)})
    return runs


def list_packs(root: str) -> list[dict]:
    """已压缩的包：archive/<year>/<run_id>.tar.gz"""
    packs = []
    for year, ydir in _year_dirs(root):
        for name in sorted(os.listdir(ydir)):
            p = os.path.join(ydir, name)
            if not name.endswith(PACK_SUFFIX) or name.startswith(".") or not os.path.isfile(p):
                continue
            packs.append({"year": year, "run_id": name[:-len(PACK_SUFFIX)], "path": p,
                          "mtime": os.path.getmtime(p), "bytes": os.path.getsize(p),
                          "rel": f"{year}/{name}"})
    return packs


def find_pack(cfg, run_id: str) -> dict | None:
    for pk in list_packs(archive_root(cfg)):
        if pk["run_id"] == run_id:
            return pk
    return None


# ---------------------------------------------------------------- 账本
def load_manifest(root: str) -> dict:
    try:
        with open(os.path.join(root, MANIFEST), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_manifest(root: str, manifest: dict) -> None:
    os.makedirs(root, exist_ok=True)
    p = os.path.join(root, MANIFEST)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, p)                                   # 原子替换：写坏也不毁旧账


def _log(root: str, line: str) -> None:
    try:
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, GOVLOG), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(MB), b""):
            h.update(chunk)
    return h.hexdigest()


class _Lock:
    """OS 持有的排他锁：进程被杀由内核释放，不靠「锁文件多老」猜陈锁。"""

    _HELD: set = set()          # 同进程内的第二道保险（同一个文件重复加锁）

    def __init__(self, root: str):
        self.path = os.path.join(root, LOCKNAME)
        self.fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        if self.path in _Lock._HELD:
            raise RuntimeError(f"另一个归档治理正在进行（本进程已持锁 {self.path}）")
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
            raise RuntimeError(f"另一个归档治理正在进行（锁 {self.path}）")
        _Lock._HELD.add(self.path)
        try:
            self.fh.seek(0)
            self.fh.write(str(os.getpid()).encode()[:16])
            self.fh.truncate()
        except OSError:
            pass
        return self

    def __exit__(self, *_exc):
        if self.fh is not None:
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
        _Lock._HELD.discard(self.path)
        return False


# ---------------------------------------------------------------- 报表
def _snapshot(root: str, p: dict) -> dict:
    runs = list_runs(root)
    packs = list_packs(root)
    total = dir_bytes(root)
    cap = int(p["max_mb"] * MB)
    years: dict[str, dict] = {}
    for r in runs:
        y = years.setdefault(r["year"], {"runs": 0, "packs": 0, "bytes": 0})
        y["runs"] += 1
        y["bytes"] += r["bytes"]
    for pk in packs:
        y = years.setdefault(pk["year"], {"runs": 0, "packs": 0, "bytes": 0})
        y["packs"] += 1
        y["bytes"] += pk["bytes"]
    manifest = load_manifest(root)
    evicted = sorted(rid for rid, e in manifest.items() if e.get("status") == "evicted")
    return {"archive_root": root, "runs": len(runs), "packs": len(packs),
            "total_bytes": total, "total_mb": round(total / MB, 3),
            "cap_mb": p["max_mb"], "over_cap": bool(cap and total > cap),
            "pressure": round(total / cap, 3) if cap else None,
            "years": dict(sorted(years.items())), "evicted": evicted,
            "evicted_count": len(evicted)}


def report(cfg) -> dict:
    root = archive_root(cfg)
    p = policy(cfg)
    res = _snapshot(root, p)
    res.update({"enabled": policy_enabled(p), "policy": p})
    _add_meta(cfg, res)
    return res


def _add_meta(cfg, res: dict) -> None:
    """补上「整体 deliverables 体积」与备份闸门，避免 60MB 归档预算与 100MB 备份预算各说各话。"""
    tc = _team_cfg(cfg)
    try:
        res["deliverables_mb"] = round(dir_bytes(deliverables_base(cfg)) / MB, 3)
        res["backup_max_mb"] = float((tc.get("backup") or {}).get("max_mb") or 0)
    except (OSError, TypeError, ValueError):
        pass


def format_report(res: dict) -> str:
    if not res.get("enabled"):
        return "归档治理：未启用（config.yaml → team.archive.max_mb / compress_after_days 都为 0）"
    lines = [f"归档区：{res['archive_root']}",
             f"总量：{res['total_mb']:.3f} MB"
             + (f" / 上限 {res['cap_mb']:g} MB（{res['pressure'] * 100:.1f}%）" if res["cap_mb"] else "（未设上限）"),
             f"未压缩 {res['runs']} 个 / 已压缩 {res['packs']} 个 / 已淘汰 {res['evicted_count']} 个"]
    if res.get("deliverables_mb") is not None:
        bm = res.get("backup_max_mb") or 0
        tail = f"（备份闸门 {bm:g} MB）" if bm else ""
        lines.append(f"整体 deliverables：{res['deliverables_mb']:.3f} MB{tail}")
    for year, y in res["years"].items():
        lines.append(f"  {year}：目录 {y['runs']} 个、包 {y['packs']} 个、{y['bytes'] / MB:.3f} MB")
    if res["over_cap"]:
        lines.append("⚠ 已超上限：跑 --apply 压缩；仍超且需要硬上限时把 team.archive.evict 设为 true")
    if res.get("backup_max_mb") and res.get("deliverables_mb", 0) > res["backup_max_mb"]:
        lines.append("⚠ 整个 deliverables 已超备份闸门：备份会拒绝推送，先做归档治理")
    return "\n".join(lines)


# ---------------------------------------------------------------- 打包
def _verify_payload(tar_path: str, want_count: int, want_bytes: int) -> None:
    """逐成员真解压：读得到、字节数对得上，才算载荷完整（只看成员名不算）。"""
    got_count = got_bytes = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf:
            if m.isdir():
                continue
            if not m.isfile():
                raise tarfile.TarError(f"非常规成员 {m.name}")
            f = tf.extractfile(m)
            if f is None:
                raise tarfile.TarError(f"成员不可读 {m.name}")
            while True:
                chunk = f.read(MB)
                if not chunk:
                    break
                got_bytes += len(chunk)
            got_count += 1
    if got_count != want_count or got_bytes != want_bytes:
        raise tarfile.TarError(
            f"载荷核对不符：成员 {got_count}/{want_count}，字节 {got_bytes}/{want_bytes}")


def _write_sidecar(ydir: str, rid: str, raw: bytes) -> None:
    sidecar = os.path.join(ydir, rid + SIDECAR_SUFFIX)
    tmp = sidecar + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, sidecar)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _pack_run(root: str, run: dict, manifest: dict) -> dict:
    """打包一个 run 目录。成功返回 pack / partial；不划算返回 skip；出错返回 fail。"""
    year, rid, path = run["year"], run["run_id"], run["path"]
    ydir = os.path.join(root, year)
    tar_path = os.path.join(ydir, rid + PACK_SUFFIX)
    tmp = tar_path + ".tmp"
    tj = os.path.join(path, "team.json")
    team_json = None
    if os.path.isfile(tj):
        try:
            with open(tj, "rb") as f:
                team_json = f.read()
        except OSError:
            team_json = None

    src_count, src_bytes = _scan(path)
    try:
        with tarfile.open(tmp, "w:gz") as tf:
            tf.add(path, arcname=rid)
        _verify_payload(tmp, src_count, src_bytes)
    except (OSError, tarfile.TarError) as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        _log(root, f"PACK-FAIL {year}/{rid} {e}")
        return {"action": "fail", "run_id": rid, "error": str(e)}

    tar_bytes = os.path.getsize(tmp)
    if tar_bytes >= src_bytes:                            # 压不动（本身就是压缩数据）→ 别用包换目录
        try:
            os.remove(tmp)
        except OSError:
            pass
        _log(root, f"PACK-SKIP {year}/{rid} 压缩后更大 {tar_bytes}B ≥ {src_bytes}B")
        return {"action": "skip", "run_id": rid,
                "reason": f"压缩后更大（{tar_bytes}B ≥ {src_bytes}B）"}

    # 1) 包原子落地 → 2) 旁挂 → 3) 记账（这三步都在删目录之前；中途崩了最多留重复，不丢载荷）
    os.replace(tmp, tar_path)
    try:
        os.utime(tar_path, (run["mtime"], run["mtime"]))   # 保留原始年龄：淘汰按「老」排序靠它
    except OSError:
        pass
    if team_json is not None:
        _write_sidecar(ydir, rid, team_json)
    manifest[rid] = {"year": year, "run_id": rid, "tar": f"{year}/{rid}{PACK_SUFFIX}",
                     "sha256": _sha256(tar_path), "raw_bytes": src_bytes, "tar_bytes": tar_bytes,
                     "files": src_count,
                     "packed_at": datetime.now().isoformat(timespec="seconds"),
                     "status": "packed"}
    save_manifest(root, manifest)

    # 4) 最后删原目录；删不干净就保留包与账本，下次只清残留
    #    删前再核对一次逐文件内容哈希：打包与删除之间若有人写入，这些内容不在包里。
    try:
        packed = _tar_member_hashes(tar_path)
    except (OSError, tarfile.TarError, EOFError):
        packed = None
    on_disk = _dir_hashes(path, rid)
    unsafe = (packed is None or on_disk is None
              or bool(sorted(k for k in on_disk if k not in packed))
              or any(on_disk[k][0] != packed[k][0] for k in on_disk if k in packed))
    if unsafe:
        _log(root, f"PACK-KEEP {year}/{rid} 打包后目录内容变化，保留目录与包（转人工核对）")
        return {"action": "partial", "run_id": rid, "raw_bytes": src_bytes,
                "tar_bytes": tar_bytes, "leftover": len(on_disk or {}),
                "reason": "打包后目录内容变化，未删除原目录"}
    shutil.rmtree(path, ignore_errors=True)
    leftover = _scan(path)[0] if os.path.isdir(path) else 0
    if leftover:
        _log(root, f"PACK-PARTIAL {year}/{rid} 目录仍有 {leftover} 个文件未删掉（包与账本已保留）")
        return {"action": "partial", "run_id": rid, "raw_bytes": src_bytes,
                "tar_bytes": tar_bytes, "leftover": leftover}
    _log(root, f"PACK {year}/{rid} {src_bytes}B → {tar_bytes}B")
    return {"action": "pack", "run_id": rid, "raw_bytes": src_bytes, "tar_bytes": tar_bytes}


# ---------------------------------------------------------------- 淘汰前置条件
def _head_blob_sha256(base: str, rel: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", base, "cat-file", "blob", f"HEAD:{rel}"],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return hashlib.sha256(p.stdout).hexdigest() if p.returncode == 0 else None


def _committed_identical(base: str, rel: str, path: str) -> bool:
    """HEAD 里这份内容与本地包**逐字节一致**才算可恢复。

    只证明「同路径已提交」不够：包被重打过时 HEAD 里可能是旧版本，删了救不回来
    （L1 2026-12-08 第二轮指出）。
    """
    committed = _head_blob_sha256(base, rel)
    return bool(committed) and committed == _sha256(path)


def _remove_dir(path: str) -> int:
    """再删一次残留目录，返回剩余文件数。"""
    shutil.rmtree(path, ignore_errors=True)
    return _scan(path)[0] if os.path.isdir(path) else 0


def _dir_hashes(path: str, prefix: str) -> dict | None:
    """残留目录的 {包内成员名: (sha256, bytes)}；读不动返回 None（→ 禁止删除）。"""
    out = {}
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            full = os.path.join(dp, f)
            rel = os.path.relpath(full, path).replace(os.sep, "/")
            try:
                out[f"{prefix}/{rel}"] = (_sha256(full), os.path.getsize(full))
            except OSError:
                return None
    return out


def _tar_member_hashes(tar_path: str) -> dict:
    """逐个成员真读出内容并算 sha256（不只看名字）；非常规成员直接报错。"""
    out = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf:
            if m.isdir():
                continue
            if not m.isfile():
                raise tarfile.TarError(f"非常规成员 {m.name}")
            f = tf.extractfile(m)
            if f is None:
                raise tarfile.TarError(f"成员不可读 {m.name}")
            h = hashlib.sha256()
            while True:
                chunk = f.read(MB)
                if not chunk:
                    break
                h.update(chunk)
            out[m.name.replace("\\", "/")] = (h.hexdigest(), m.size)
    return out


def _cleanup_residual(root: str, run: dict, ent: dict) -> dict:
    """删除"已打包但目录还在"的残留目录 —— **先证明它已被完整、一致地打包**。

    历史实现（P0-04）只判断 `status == packed` 且包文件存在，就 `rmtree` 残留目录。
    两个真实风险：
      1. 包被外部重打/截断/替换后，账本里的 sha256 与盘上的包已不一致，删掉目录等于
         删掉唯一完好载荷；
      2. 目录在打包之后又写进了新文件（或文件被改），这些内容根本不在包里，删了就丢。
    因此这里逐项核对：账本字段 → 包 sha256 → 包内成员 → 残留目录逐文件内容哈希；
    任何一项对不上都**不删**，把异常写进账本与治理日志，转人工处理。
    """
    year, rid, path = run["year"], run["run_id"], run["path"]
    tar_path = os.path.join(root, year, rid + PACK_SUFFIX)

    def block(reason: str, detail: dict | None = None) -> dict:
        ent.update({"cleanup_blocked": {"at": datetime.now().isoformat(timespec="seconds"),
                                        "reason": reason}})
        entry = {"action": "cleanup-blocked", "run_id": rid, "reason": reason}
        if detail:
            entry["detail"] = detail
        _log(root, f"CLEANUP-BLOCKED {year}/{rid} {reason}")
        return entry

    if not os.path.isfile(tar_path):
        return block("包文件缺失，拒绝删除残留目录")
    want_sha = ent.get("sha256")
    if not want_sha or not ent.get("files") or ent.get("raw_bytes") is None:
        return block("账本缺少 sha256/files/raw_bytes，无法确认可恢复")
    if ent.get("tar") and ent["tar"] != f"{year}/{rid}{PACK_SUFFIX}":
        return block(f"账本 tar 路径与实际不符（{ent.get('tar')}）")
    got_sha = _sha256(tar_path)
    if got_sha != want_sha:
        return block("包 sha256 与账本不一致（包可能被截断或替换）")

    try:
        members = _tar_member_hashes(tar_path)
    except (OSError, tarfile.TarError, EOFError) as e:
        return block(f"包不可完整读取：{type(e).__name__}: {e}")
    if len(members) != int(ent["files"]):
        return block(f"包内成员数 {len(members)} 与账本 {ent['files']} 不一致")
    if sum(size for _h, size in members.values()) != int(ent["raw_bytes"]):
        return block("包内字节数与账本 raw_bytes 不一致")

    residual = _dir_hashes(path, rid)
    if residual is None:
        return block("残留目录不可完整读取")
    extra = sorted(k for k in residual if k not in members)
    changed = sorted(k for k in residual
                     if k in members and residual[k][0] != members[k][0])
    if extra or changed:
        return block("残留目录含包外内容（打包后被新增或修改），拒绝删除",
                     {"new": extra[:20], "modified": changed[:20]})

    leftover = _remove_dir(path)
    if leftover:
        _log(root, f"CLEANUP-PARTIAL {year}/{rid} 仍有 {leftover} 个文件未删掉")
        return {"action": "cleanup-partial", "run_id": rid, "leftover": leftover}
    ent.pop("cleanup_blocked", None)
    _log(root, f"CLEANUP {year}/{rid} 残留已核对（{len(residual)} 文件 / sha256 一致）后删除")
    return {"action": "cleanup", "run_id": rid, "leftover": 0, "checked_files": len(residual)}


# ---------------------------------------------------------------- 治理
def govern(cfg, apply: bool = False, now: float | None = None) -> dict:
    """归档区治理。apply=False 只出报表，不改盘。

    返回 dict：enabled / archive_root / policy / actions / warnings / + 快照字段
    """
    p = policy(cfg)
    root = archive_root(cfg)
    res = {"enabled": policy_enabled(p), "archive_root": root, "policy": p,
           "actions": [], "warnings": []}

    def _done():
        res.update(_snapshot(root, p))
        _add_meta(cfg, res)
        return res

    if not res["enabled"]:
        res["note"] = "未配置 team.archive（max_mb / compress_after_days 都为 0），不治理"
        return _done()
    if not os.path.isdir(root):
        res["note"] = "归档区不存在，无需治理"
        return _done()
    if not apply:
        return _done()

    try:
        lock = _Lock(root)
        lock.__enter__()
    except (RuntimeError, OSError) as e:
        res["warnings"].append(str(e))
        return _done()

    base = deliverables_base(cfg)
    try:
        manifest = load_manifest(root)
        now_ts = time.time() if now is None else now

        # ---- 1) 压缩：老的先打 ----
        if p["compress_after_days"] > 0:
            cutoff = now_ts - p["compress_after_days"] * 86400
            floor = int(p["min_pack_kb"] * 1024)
            for run in sorted(list_runs(root), key=lambda r: r["mtime"]):
                rid = run["run_id"]
                ent = manifest.get(rid) or {}
                status = ent.get("status")
                tar_path = os.path.join(root, run["year"], rid + PACK_SUFFIX)
                # 上次已打包但目录残留 → 只清残留（P0-04：先逐项核对，绝不再无条件删除）
                if status == "packed" and os.path.isfile(tar_path):
                    act = _cleanup_residual(root, run, ent)
                    manifest[rid] = ent
                    save_manifest(root, manifest)
                    res["actions"].append(act)
                    if act["action"] in ("cleanup-blocked", "cleanup-partial"):
                        res["warnings"].append(
                            f"{run['year']}/{rid} 残留目录未清理（{act.get('reason') or '未删干净'}），"
                            f"已记录并转人工处理")
                    continue
                # 有包但账本没记录/状态不明（外部干预、半途崩溃）→ 不动，交给人看
                if os.path.isfile(tar_path) and status not in ("packed", "restored"):
                    res["warnings"].append(
                        f"{run['year']}/{rid} 同时存在目录与未记账的包，已跳过（人工确认后再处理）")
                    continue
                if run["mtime"] > cutoff:
                    continue
                if run["bytes"] < floor:   # 小交付物打包只会更大（tar/gzip 开销 > 文本压缩收益）
                    continue
                act = _pack_run(root, run, manifest)
                res["actions"].append(act)
                if act["action"] in ("pack", "skip", "fail", "partial"):
                    save_manifest(root, manifest)

        # ---- 2) 超限淘汰：只删压缩包，按最老优先，且必须显式开 evict ----
        cap = int(p["max_mb"] * MB)
        if cap > 0:
            sec = (cfg.get("security") or {}) if isinstance(cfg, dict) else {}
            approval_required = str(sec.get("approval") or "").lower() == "required"
            store = None
            if approval_required:
                try:                                    # R2-SEC-01：删除必须人工审批
                    from core.approval import ApprovalStore
                    store = ApprovalStore(cfg)
                except Exception as e:                  # 审批链不可用 → 不允许删除
                    res["warnings"].append(f"审批链不可用（{type(e).__name__}），禁止淘汰")
            while dir_bytes(root) > cap:
                packs = list_packs(root)
                if not packs:
                    res["warnings"].append(
                        f"没有可淘汰的压缩包，归档区仍超上限（{dir_bytes(root) / MB:.2f}MB）——"
                        f"剩下的都是未压缩目录，检查 compress_after_days 是否过大")
                    break
                if not p["evict"]:
                    res["warnings"].append(
                        f"超上限（{dir_bytes(root) / MB:.2f}MB > {p['max_mb']:g}MB），"
                        f"但 archive.evict=false，未删除任何包")
                    break
                victim = min(packs, key=lambda x: x["mtime"])
                if store is not None:
                    # 一次审批只授权一次删除；token 由 security.approval_token 提供
                    from core.approval import ApprovalDenied, ApprovalRequired
                    try:
                        store.require(sec.get("approval_token"),
                                      action_type="delete_data",
                                      target=f"archive/{victim['rel']}",
                                      scope="archive-evict")
                    except (ApprovalRequired, ApprovalDenied) as e:
                        res["warnings"].append(
                            f"淘汰 {victim['rel']} 需要人工审批（{e}）；"
                            f"先 POST /api/approvals/request 获批后把 token 配到 "
                            f"security.approval_token 再跑")
                        break
                if p["evict_requires_commit"] and not _committed_identical(
                        base, f"archive/{victim['rel']}", victim["path"]):
                    res["warnings"].append(
                        f"超上限，但 {victim['rel']} 在 git 提交里不存在或内容不一致（无法保证可恢复），"
                        f"停止淘汰；先跑 tools/backup_deliverables.py 提交后再治理")
                    break
                try:
                    os.remove(victim["path"])
                except OSError as e:
                    res["warnings"].append(f"淘汰 {victim['rel']} 失败：{e}")
                    break
                ent = manifest.get(victim["run_id"]) or {}
                ent.update({"status": "evicted",
                            "evicted_at": datetime.now().isoformat(timespec="seconds")})
                manifest[victim["run_id"]] = ent
                save_manifest(root, manifest)
                _log(root, f"EVICT {victim['rel']} {victim['bytes']}B "
                           f"(超上限 {p['max_mb']:g}MB；可从 git 提交 archive/{victim['rel']} 恢复)")
                res["actions"].append({"action": "evict", "run_id": victim["run_id"],
                                       "bytes": victim["bytes"]})
    finally:
        lock.__exit__()

    res.update(_snapshot(root, p))
    _add_meta(cfg, res)
    return res


# ---------------------------------------------------------------- 解回
def _bad_member(name: str, run_id: str) -> str | None:
    n = name.replace("\\", "/")
    if n.startswith("/") or (len(n) > 1 and n[1] == ":"):
        return f"绝对路径 {name}"
    parts = [x for x in n.split("/") if x not in ("", ".")]
    if not parts or parts[0] != run_id or ".." in parts:
        return f"成员不在 {run_id}/ 下（{name}）"
    return None


def restore(cfg, run_id: str, force: bool = False) -> dict:
    """把 <year>/<run_id>.tar.gz 解回 <year>/<run_id>/（包保留，不删）。

    先在临时目录里校验 + 解包，验证通过才替换目标；--force 时旧目录改名保留而非直接删。
    """
    root = archive_root(cfg)
    pk = find_pack(cfg, run_id)
    if not pk:
        ent = load_manifest(root).get(run_id) or {}
        if ent.get("status") == "evicted":
            return {"ok": False,
                    "error": f"{run_id} 的压缩包已被淘汰（只留了记录），可从 git 提交 "
                             f"archive/{ent.get('tar') or run_id + PACK_SUFFIX} 找回"}
        return {"ok": False, "error": f"找不到 {run_id} 的归档包"}
    ent = load_manifest(root).get(run_id) or {}
    want = ent.get("sha256")
    if want and _sha256(pk["path"]) != want:
        return {"ok": False, "error": f"{run_id} 的包 sha256 与账本不一致（可能损坏），拒绝解出"}

    dst_year = os.path.join(root, pk["year"])
    target = os.path.join(dst_year, run_id)
    try:
        lock = _Lock(root)
        lock.__enter__()
    except (RuntimeError, OSError) as e:
        return {"ok": False, "error": f"归档治理正在进行，稍后再试（{e}）"}
    try:
        staging = tempfile.mkdtemp(prefix=".restore-", dir=dst_year)
        try:
            with tarfile.open(pk["path"], "r:gz") as tf:
                for m in tf.getmembers():
                    bad = _bad_member(m.name, run_id)
                    if bad:
                        return {"ok": False, "error": f"包内含可疑成员，拒绝解出：{bad}"}
                    if not (m.isfile() or m.isdir()):
                        return {"ok": False, "error": f"包内含链接/特殊成员，拒绝解出：{m.name}"}
                try:
                    tf.extractall(staging, filter="data")   # 3.12+
                except TypeError:
                    tf.extractall(staging)
            staged = os.path.join(staging, run_id)
            if not os.path.isdir(staged):
                return {"ok": False, "error": f"包内没有 {run_id}/ 目录，拒绝解出"}
            if os.path.exists(target):
                if not force:
                    return {"ok": False, "error": f"{target} 已存在，未覆盖（要覆盖请加 --force）"}
                keep = f"{target}.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                os.replace(target, keep)               # 先改名保留旧副本，不直接删
                _log(root, f"RESTORE-KEEP {pk['year']}/{run_id} 旧目录 → {keep}")
            os.replace(staged, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        lock.__exit__()

    try:                                               # 解回的是「现用副本」：mtime 归现在
        os.utime(target, None)
    except OSError:
        pass
    # 账本改记 restored：目录成为现行副本，下次治理不会把它当「残留」删掉
    m = load_manifest(root)
    ent = m.get(run_id) or {}
    ent.update({"status": "restored",
                "restored_at": datetime.now().isoformat(timespec="seconds")})
    m[run_id] = ent
    save_manifest(root, m)
    _log(root, f"RESTORE {pk['rel']} → {pk['year']}/{run_id}/")
    return {"ok": True, "path": target}


def verify(cfg) -> dict:
    """校验每个包与账本一致；账本说 packed 但盘上缺失也算问题。"""
    root = archive_root(cfg)
    manifest = load_manifest(root)
    items = []
    seen = set()
    for pk in list_packs(root):
        seen.add(pk["run_id"])
        ent = manifest.get(pk["run_id"]) or {}
        want = ent.get("sha256")
        if not want:
            status = "unmanaged"
        elif _sha256(pk["path"]) == want:
            status = "ok"
        else:
            status = "mismatch"
        items.append({"run_id": pk["run_id"], "rel": pk["rel"], "bytes": pk["bytes"],
                      "status": status})
    for rid, ent in manifest.items():
        if rid not in seen and ent.get("status") == "packed":
            items.append({"run_id": rid, "rel": ent.get("tar"), "bytes": 0, "status": "missing"})
    bad = [x for x in items if x["status"] != "ok"]
    return {"archive_root": root, "items": items, "bad": bad}
