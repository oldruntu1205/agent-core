"""交付物归档区的体积治理 CLI

    python tools/archivectl.py                  # 报表（只读，不改盘）
    python tools/archivectl.py --apply          # 治理：压缩老的 + 超上限淘汰（按 config.yaml）
    python tools/archivectl.py --restore <id>   # 把某个归档包解回 archive/<year>/<id>/
    python tools/archivectl.py --verify         # 校验每个包与账本 sha256 一致
    python tools/archivectl.py --json           # 机器可读输出（可与上面任一动作组合）

策略在 config.yaml → team.archive：
    max_mb              归档区上限（0 = 不限）
    compress_after_days mtime 老于 N 天就打包成 <year>/<id>.tar.gz（0 = 不压缩）
    evict               true 才允许「超上限删最老的包」（默认 false）

退出码：0 正常；2 有坏包 / 被拒绝（包已淘汰、sha 不一致、目标已存在）；1 其它失败
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.stdio import utf8_stdio        # noqa: E402
from core import archive                          # noqa: E402
from core.orchestrator import load_config         # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="deliverables/archive 体积治理")
    ap.add_argument("--apply", action="store_true", help="执行治理（压缩老目录 + 按策略淘汰）")
    ap.add_argument("--restore", metavar="RUN_ID", help="把某个归档包解回目录")
    ap.add_argument("--force", action="store_true", help="restore 时覆盖已存在的同名目录")
    ap.add_argument("--verify", action="store_true", help="校验包与账本一致性")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args()

    cfg = load_config()

    if a.restore:
        r = archive.restore(cfg, a.restore, force=a.force)
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        elif r.get("ok"):
            print(f"已解出 → {r['path']}（包保留，治理时会重新打包）")
        else:
            print(f"⛔ {r.get('error')}")
        return 0 if r.get("ok") else 2

    if a.verify:
        r = archive.verify(cfg)
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(f"归档区：{r['archive_root']}")
            for it in r["items"]:
                print(f"  {it['status']:<10} {it['rel']}  {it['bytes']}B")
            print("✅ 全部一致" if not r["bad"] else f"⛔ {len(r['bad'])} 个包有问题")
        return 0 if not r["bad"] else 2

    res = archive.govern(cfg, apply=a.apply)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(archive.format_report(res))
        if a.apply:
            for act in res["actions"]:
                if act["action"] == "pack":
                    print(f"  打包 {act['run_id']}  {act['raw_bytes']}B → {act['tar_bytes']}B")
                elif act["action"] == "evict":
                    print(f"  淘汰 {act['run_id']}  {act['bytes']}B（已记入 _manifest.json）")
                elif act["action"] == "skip":
                    print(f"  跳过 {act['run_id']}  {act.get('reason', '')}")
                else:
                    print(f"  失败 {act['run_id']}  {act.get('error', '')}")
            if not res["actions"]:
                print("  无需动作")
        for w in res.get("warnings") or []:
            print(f"⚠ {w}")
        if res.get("note"):
            print(res["note"])
    return 0


if __name__ == "__main__":
    utf8_stdio()
    sys.exit(main())
