"""注入敏感度测试：python tests/test_vault_inject.py

受限执行器（如 hermes，会把上下文发给第三方模型）只应拿到：
  - 带 public 标签的 facts
  - 不拿 shared/profile.md、不拿 context_notes
其余执行器（codex 等）照常拿全量。
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.models import Task          # noqa: E402
from core.vault import Vault          # noqa: E402

ROOT = tempfile.mkdtemp(prefix="vault_inject_")


def write(rel, content):
    p = os.path.join(ROOT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)


def build_vault():
    write("shared/profile.md", "---\ntype: profile\nsource: human\n---\n- 称呼：阿杰\n- 禁区：不要动 prod\n")
    write("shared/facts/env-public.md",
          "---\ntype: fact\nkey: env-public\nsource: human\nstatus: active\n"
          "updated: 2026-12-07\ntags: [public, env, global]\n---\n项目根在 H:/MyWork/Agent-core\n")
    write("shared/facts/secret-private.md",
          "---\ntype: fact\nkey: secret-private\nsource: human\nstatus: active\n"
          "updated: 2026-12-07\ntags: [private, billing, global]\n---\n生产数据库口令在 vault 里\n")
    write("notes/private-note.md", "内部笔记：不该外发\n")
    return Vault({"mode": "fs", "path": ROOT, "context_budget": 6000, "facts_top_k": 8,
                  "inject": {"restricted_harnesses": ["hermes"],
                             "restricted_tags": ["public"],
                             "restricted_profile": False}})


async def main():
    v = build_vault()
    task = Task(prompt="检查环境公开信息", context_notes=["notes/private-note.md"])

    open_ctx = await v.build_context(task, harness="codex")
    assert "阿杰" in open_ctx, "普通执行器应拿到用户画像"
    assert "secret-private" in open_ctx or "生产数据库口令" in open_ctx, "普通执行器应拿到私有事实"
    assert "内部笔记" in open_ctx, "普通执行器应拿到显式笔记"
    print("✅ 普通执行器（codex）：画像 / 私有事实 / 笔记 全部可见")

    res_ctx = await v.build_context(task, harness="hermes")
    assert "阿杰" not in res_ctx, "受限执行器不应拿到用户画像"
    assert "生产数据库口令" not in res_ctx, "受限执行器不应拿到非 public 事实"
    assert "内部笔记" not in res_ctx, "受限执行器不应拿到显式笔记"
    assert "env-public" in res_ctx or "Agent-core" in res_ctx, "受限执行器应拿到 public 事实"
    print("✅ 受限执行器（hermes）：只见 public 事实，画像/私有/笔记均被过滤")

    # 不带 harness 参数时按"全部可见"处理（兼容旧调用）
    legacy = await v.build_context(task)
    assert "阿杰" in legacy, "未指定 harness 时应保持旧行为"
    print("✅ 未指定 harness：保持旧的全量注入行为")


asyncio.run(main())
shutil.rmtree(ROOT, ignore_errors=True)
print("\n✅ 注入敏感度用例全部通过")
