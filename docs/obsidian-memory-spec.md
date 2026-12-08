# Obsidian 共享记忆规范 v1

> 目标：让多个 harness 共用一份记忆，同时**不互相污染、可追溯、人能看懂**。
> 本规范由 `core/vault.py` 强制执行，`python memctl.py lint` 可随时校验。

## 1. 核心原则

1. **Vault 是唯一事实来源**：各 harness 自带的记忆只当缓存，长期知识以 Vault 为准。
2. **谁写谁负责，分区隔离**：harness 只能写自己的目录，共享区只能经"提议 → 审核"进入。
3. **人工优先**：`source: human` 的笔记任何 agent 都不能覆盖。
4. **一事一文件**：一条事实一个文件，文件名就是 key，便于去重、更新和双链。
5. **注入要有预算**：上下文按相关度挑选，有字数上限，不整库塞给模型。

## 2. 目录结构

```
MyVault/
├── inbox/                 人工随手记          人工写 · agent 只读
├── shared/                共享知识区          只能经审核写入
│   ├── profile.md         用户画像（每个任务都注入）   人工维护
│   ├── facts/<key>.md     已确认的事实，一事一文件
│   └── decisions/         决策记录（ADR）
├── projects/<name>/
│   └── index.md           项目页（任务带 project 时注入）
├── agents/<harness>/
│   ├── runs/YYYY-MM-DD-<id>.md   每次运行的完整记录
│   └── memory.md          该 harness 的私有笔记（可选）
├── tasks/<id>.md          任务索引，双链到 run
├── plans/<id>.md          任务拆解计划（mermaid 依赖图 + 状态表）
├── proposals/             agent 提出的记忆候选，等待审核
└── _system/               看板、模板（不参与校验）
```

## 3. 写入权限

| 目录 | 人工 | Core 调度器 | Harness |
|---|---|---|---|
| `inbox/` | ✅ | ❌ | ❌ |
| `shared/` | ✅ | ✅（只在审核通过时） | ❌ |
| `projects/` | ✅ | ✅ | ❌ |
| `agents/<自己>/` | ✅ | ✅ | ✅ |
| `agents/<别人>/` | ✅ | ✅ | ❌ |
| `tasks/` `plans/` `proposals/` | ✅ | ✅ | ❌（通过 memory 块间接提议） |
| 任意 `source: human` 笔记 | ✅ | ❌ | ❌ |

两道防线：
- **Core 写入**：`Vault.check()` 按上表校验，违规抛出 `PolicyError`。
- **ACP harness 直接读写文件**：`permission.write_roots` 只放行 `~/Obsidian/MyVault/agents/<自己>`，读取可以覆盖整个 Vault。

所有写入都是**原子替换**（先写 `.tmp` 再 rename）并加**单文件锁**，Obsidian 不会读到写了一半的文件。

## 4. Frontmatter 规范

通用字段：`type`（必填）、`source`（`human` 或 harness 名）、`created`、`updated`、`tags`。

| type | 位置 | 必填字段 | status 取值 |
|---|---|---|---|
| `profile` | shared/profile.md | type, source | — |
| `fact` | shared/facts/ | type, key, source, status, updated, tags | active / stale / superseded |
| `decision` | shared/decisions/ | type, id, status, created | proposed / accepted / superseded |
| `project` | projects/\*/index.md | type, project, status | active / paused / archived |
| `run` | agents/\*/runs/ | type, id, source, status, created | done / failed |
| `task` | tasks/ | type, id, status | — |
| `plan` | plans/ | type, plan_id, status | — |
| `proposal` | proposals/ | type, key, source, status, created, confidence | pending / approved / rejected |

可选字段：`expires`（过期后不再注入）、`confidence`（0–1）、`sources`（所有贡献者）、`history`（最近 5 次旧值）、`project`。

**fact 示例**

```yaml
---
type: fact
key: project-x-test-cmd
source: codex
sources: [codex, hermes]
status: active
confidence: 0.9
tags: [project-x, test]
created: 2026-11-24T14:30:00
updated: 2026-11-24T15:02:00
---
project-x 的测试命令是 pytest -q
```

## 5. 记忆沉淀流程

```
harness 输出末尾 ```memory 块
        │  core 解析（YAML，过滤疑似密钥）
        ▼
proposals/<日期>-<key>-<任务id>.md   status: pending
        │  人工 memctl approve / Obsidian 看板审阅
        │  （或 confidence ≥ auto_merge_confidence 自动合并）
        ▼
shared/facts/<key>.md   同 key 合并：更新正文，旧值进 history，sources 累加
```

harness 不需要知道 Vault 的存在，每次任务的上下文末尾都会附上下面这段协议：

````
```memory
- key: project-x-test-cmd
  text: project-x 的测试命令是 pytest -q
  tags: [project-x, test]
  confidence: 0.9
```
````

**哪些内容该写**：用户偏好、项目约定、常用命令、验证过的结论。
**不写**：一次性信息、猜测、密钥和密码（命中 `sk-…`、`password:`、`密码：`、`token=` 这类模式的直接丢弃）。

## 6. 上下文注入顺序

1. `shared/profile.md`：全部注入
2. `projects/<project>/index.md`：任务带 `project` 时注入
3. `shared/facts/`：只选 `status: active` 且未过期的，按以下规则打分，取前 `facts_top_k`（默认 8）条：
   - 每个 tag 与任务 tags 或 project 重合：+3
   - tag 出现在任务描述里：+1
   - key 出现在任务描述里：+2
   - 带 `global` tag：+5
4. `context_notes` 里显式指定的笔记
5. 超过 `context_budget`（默认 6000 字）就截断，最后附上记忆协议

## 7. 维护

| 频率 | 动作 |
|---|---|
| 每天 | `python memctl.py pending` 处理提议，或看 `_system/dashboard.md` |
| 每周 | `python memctl.py lint`；30 天没更新的 fact 酌情改成 `stale` |
| 冲突时 | 同一 key 被不同 harness 写成不同值：看 `history`，人工定稿后把 `source` 改成 `human` 锁定 |
| 归档 | `agents/*/runs/` 超过 90 天的移到 `_archive/`，不影响 facts |

## 8. 已知限制

- 文件锁只在单个 core 进程内有效。如果多开 core，或者 harness 绕过 core 直接写 Vault，需要另加文件锁，例如 `_system/locks/`。
- REST 模式下列目录只列一层，所以 facts 目录要保持扁平。
- 打分用的是关键词匹配，facts 超过几百条以后，建议换成向量检索（接口不用变）。
