"""Vault 记忆管理
  python memctl.py lint                      校验所有笔记的 frontmatter
  python memctl.py pending                   列出待审核的记忆提议
  python memctl.py approve <文件名>           通过，合并进 shared/facts/
  python memctl.py reject <文件名> [原因]      拒绝
  python memctl.py reindex                   重建向量索引（换了 embedding 模型后用）
  python memctl.py search "查询内容"           看某个任务会注入哪些事实，以及各自的得分
"""
import asyncio, sys
from datetime import date, timedelta
from pathlib import Path
from core.orchestrator import load_config
from core.vault import Vault, dump_fm, looks_like_run_record

def _rel(name: str) -> str:
    name = name if name.endswith(".md") else name + ".md"
    return name if name.startswith("proposals/") else "proposals/" + name

async def main(argv):
    v = Vault(load_config()["vault"])
    cmd = argv[0] if argv else "pending"
    if cmd == "lint":
        issues = await v.lint()
        for rel, msg in issues:
            print(f"❌ {rel}: {msg}")
        print("✅ 全部通过" if not issues else f"\n共 {len(issues)} 个问题")
    elif cmd == "expire":
        ttl = int(v.cfg.get("ephemeral_ttl_days", 0) or 0)
        if ttl <= 0:
            print("vault.ephemeral_ttl_days 未启用（=0），跳过")
            return
        n = 0
        for rel in await v.list_notes("shared/facts"):
            meta, body = await v.read_note(rel)
            if not meta or meta.get("expires"):
                continue
            key = meta.get("key") or Path(rel).stem
            if looks_like_run_record(key, body):
                meta["expires"] = (date.today() + timedelta(days=ttl)).isoformat()
                await v.write(rel, dump_fm(meta, body), actor="core")
                n += 1
                print(f"⏳ {key} → expires={meta['expires']}")
        print(f"共标注 {n} 条运行记录型事实（TTL {ttl} 天）")
    elif cmd == "pending":
        n = 0
        for rel in await v.list_notes("proposals"):
            meta, body = await v.read_note(rel)
            if meta and meta.get("status") == "pending":
                n += 1
                print(f"[{meta.get('confidence')}] {rel.split('/')[-1][:-3]}  ({meta.get('source')})\n    {body.strip()[:120]}")
        print(f"\n{n} 条待审核" if n else "没有待审核的提议")
    elif cmd == "approve" and len(argv) > 1:
        print("已合并 →", await v.approve(_rel(argv[1])))
    elif cmd == "reject" and len(argv) > 1:
        await v.reject(_rel(argv[1]), " ".join(argv[2:]))
        print("已拒绝")
    elif cmd == "reindex":
        if not v.index:
            print("未启用向量检索（vault.retrieval.mode 不是 hybrid）"); return
        s = await v.index.sync(await v._load_facts(), force=True)
        print(s, "｜", f"失败原因: {v.index.last_error}" if s["failed"] else "完成")
    elif cmd == "search" and len(argv) > 1:
        from core.models import Task
        rows = await v.rank_facts(Task(prompt=" ".join(argv[1:])), top_k=15)
        mode = "混合（向量+关键词）" if v.index and v.index.available and v.index.items else "仅关键词"
        print(f"检索模式：{mode}" + (f"｜向量不可用: {v.index.last_error}" if v.index and v.index.last_error else ""))
        for r in rows:
            sim = "-" if r["sim"] is None else f"{r['sim']:.2f}"
            print(f"{r['score']:.2f}  向量 {sim}  关键词 {r['kw']}  {r['key']}{'  [global]' if r['global'] else ''}")
        print("（没有命中）" if not rows else "")
    else:
        print(__doc__)

asyncio.run(main(sys.argv[1:]))
