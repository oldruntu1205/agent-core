"""运行记录型事实的过期规则：python tests/test_vault_expire.py

三条断言：
1. "审计结论：…验收通过" 这类运行记录合并后自动带 expires（≈ 今天 + TTL）
2. 规则/命令类事实不加 expires（不能被误判成一次性的）
3. 过期事实不再进入注入（_load_facts 过滤）
"""
import asyncio
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.vault import Vault, looks_like_run_record   # noqa: E402

ROOT = tempfile.mkdtemp(prefix="vault_expire_")


def write(rel, content):
    p = os.path.join(ROOT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)


def proposal(key, text, conf=0.9):
    write(f"proposals/2026-12-07-{key}.md",
          f"---\ntype: proposal\nkey: {key}\nsource: deepseek\nstatus: pending\n"
          f"created: 2026-12-07T10:00:00\nconfidence: {conf}\ntags: [probe]\n---\n{text}\n")


def vault():
    return Vault({"mode": "fs", "path": ROOT, "context_budget": 6000, "facts_top_k": 8,
                  "ephemeral_ttl_days": 7})


async def main():
    v = vault()

    # 1) 运行记录型 → 应带 expires
    proposal("kiro-audit-calc", "审计结论：calc.py 与 test_calc.py 验收通过，tests ok")
    fact = await v.approve("proposals/2026-12-07-kiro-audit-calc.md", reviewer="test")
    meta, _ = await v.read_note(fact)
    assert meta.get("expires"), f"运行记录型事实应有过期时间: {meta}"
    want = (date.today() + timedelta(days=7)).isoformat()
    assert str(meta["expires"]) == want, f"expires={meta['expires']} 期望 {want}"
    print(f"✅ 运行记录型 → expires={meta['expires']}")

    # 2) 规则/命令型 → 不加 expires
    proposal("team-bench-test-cmd", "team_bench 的测试命令是 python -m unittest -v")
    fact2 = await v.approve("proposals/2026-12-07-team-bench-test-cmd.md", reviewer="test")
    meta2, _ = await v.read_note(fact2)
    assert not meta2.get("expires"), f"规则/命令型不应过期: {meta2}"
    print("✅ 规则/命令型 → 不加 expires")

    # 3) 过期事实不再注入
    write("shared/facts/expired-one.md",
          f"---\ntype: fact\nkey: expired-one\nsource: deepseek\nstatus: active\n"
          f"updated: 2026-12-01\ntags: [global]\nexpires: {(date.today() - timedelta(days=1)).isoformat()}\n"
          f"---\n这条已经过期\n")
    facts = await v._load_facts()
    keys = [m.get("key") for m, _ in facts]
    assert "expired-one" not in keys, f"过期事实仍被加载: {keys}"
    print("✅ 过期事实不再进入注入")

    # 4) 判据本身的边界
    assert looks_like_run_record("k", "审计结论：本次验收通过")
    assert not looks_like_run_record("k", "项目测试命令是 pytest -q")
    assert not looks_like_run_record("k", "vault 位于 ~/Obsidian/MyVault")
    print("✅ 判据边界：运行记录识别正确，规则/路径不误判")


asyncio.run(main())
shutil.rmtree(ROOT, ignore_errors=True)
print("\n✅ 过期规则用例全部通过")
