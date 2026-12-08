# Agent Core MVP

```
agent-core/
├── config.yaml            # harness / vault / 路由配置
├── main.py                # CLI 入口；serve 启动 Web 控制台
├── web/index.html         # 控制台前端（单文件，适配手机）
├── tests/             # fake_acp_agent.py + test_acp.py
└── core/
    ├── models.py          # Task / Result
    ├── orchestrator.py    # 队列、并发、重试、兜底
    ├── planner.py         # 任务拆解：DAG 规划 → 并行执行 → 汇总
    ├── router.py          # 规则路由 → LLM 路由 → default
    ├── console.py         # 控制台 REST API + 鉴权
    ├── usage.py           # 用量账本、峰谷计价、预算
    ├── embeddings.py      # 向量检索：embedding 客户端 + facts 索引
    ├── vault.py           # Obsidian 共享记忆：权限 / 原子写 / 注入 / 记忆沉淀 / lint
    └── adapters/
        ├── metered.py     # 包在所有 adapter 外：查预算 + 记账
        ├── base.py        # 统一接口 run(task) -> Result
        ├── cli.py         # 通用无头 CLI（Codex/OpenClaw/Hermes…）
        ├── acp.py         # ACP：会话 / 流式 / 权限 / fs 沙箱
        └── http_openai.py # OpenAI 兼容 API（DeepSeek…）
```

> 第一次安装请看 **[INSTALL.md](INSTALL.md)**（4 步装完，含体检/配置生成/排错）。

## 跑起来
```bash
pip install -r requirements.txt
python tests/run_all.py                          # 一键门禁：全部用例 + 归档账本 + 备份闸门自检
export DEEPSEEK_API_KEY=sk-...
python main.py "总结一下 Agent 编排的要点" --to deepseek
python main.py "给 utils.py 补单元测试"        # 命中 code → codex
python main.py "调研 X 并写 demo 和报告" --plan   # 拆解并行
python main.py serve                            # Web 控制台 http://127.0.0.1:8787/
python main.py --team "写一份周报并保存为 weekly.md"  # 团队模式：指挥官→分派→审计→交付
```

## Obsidian 共享记忆
完整规范：`docs/obsidian-memory-spec.md`
1. 把 `vault-template/` 里的内容复制进你的 Vault，填好 `shared/profile.md`
2. 装 Dataview 插件，打开 `_system/dashboard.md` 看待审核提议和运行记录
3. 日常：`python memctl.py pending` → `approve <文件名>` / `reject <文件名> 原因`
4. 每周：`python memctl.py lint`

## 接入新 harness
1. 有 CLI：在 config.yaml 加一段 `type: cli`，填 cmd，完成。
2. 有 HTTP/ACP/MCP：在 `core/adapters/` 新建类继承 `Adapter`，实现 `run()`，注册到 `REGISTRY`。

## 待办（MVP 之后）
- [ ] 沙箱与目录白名单

## ACP 适配器
- 启用：`config.yaml` 里 `codex_acp.enabled: true`（需要 Node，自动用 npx 拉 `@zed-industries/codex-acp`），同时把 cli 版 `codex` 关掉
- 权限策略：`allow_kinds` 里的工具类型 **且** 涉及路径都在 `allow_roots` 内才放行，其余一律拒绝（execute/delete 默认拒）
- fs 沙箱：agent 读写文件只能在 `allow_roots` 内
- 超时自动发 `session/cancel`；`reuse_session: true` 可让多任务共享上下文
- 本地自测：`python tests/test_acp.py`（用模拟 agent，不需要真实 harness）

## 任务拆解（--plan）
1. **规划**：default harness 把任务拆成 ≤6 个子任务，输出 JSON（id / prompt / harness / deps）
2. **校验**：id 唯一、依赖存在、无环；不合格重试 1 次，仍失败退化为单任务
3. **执行**：无依赖的并行跑；前置结果自动拼进后续子任务的 prompt；前置失败 → 下游标记 skipped
4. **限流**：全局并行 `max_parallel=4`，每个 harness 用 `max_concurrency`（codex 默认 1，避免同仓库冲突）
5. **汇总**：default harness 合并所有子结果，说明失败项的影响
6. **记录**：`plans/<id>.md` 实时更新，带 mermaid 依赖图和状态表，双链到每个子任务产出

HTTP：`POST /api/plans {"prompt": "..."}` 立即返回 id，`GET /api/plans/<id>` 查进度。

## 团队模式（指挥官 → 分派 → 审计 → 交付）

一条业务进来，交给指挥官拆解、按岗位分派、由**独立审计员**验收，最后指挥官汇总交付。

```bash
python main.py --team "写一份周报并保存为 weekly.md"
# 或 Web 控制台「👥 团队」页提交
```

### 角色与配置

```yaml
team:
  commander: deepseek        # 规划 / 汇总 / 交付（纯文本，不需要工具）
  auditor: audit_ro          # 审计：只读执行器，能读文件核对、不能改不能跑
  workers:                   # 岗位 → 执行器优先级
    code:     [kiro_acp, codex]
    text:     [deepseek]
    office:   [workbuddy]
    research: [hermes]
    shell:    [dsh_headless]
  role_hints:                # 给指挥官看的岗位说明（不给它就会按名字瞎猜）
    code: "改代码/跑测试（能写文件、能执行命令）"
    office: "产出文档类文件，适合周报、方案"
  role_fallback:             # 能力不匹配时的确定性改派
    needs_write: office      # 要落文件但岗位只会说 → 改派 office
    needs_exec:  code        # 要跑命令但岗位不能执行 → 改派 code
  audit: { max_rework: 1 }
```

### 能力校验（确定性，不靠模型自觉）

| 判据 | 触发条件 | 效果 |
|---|---|---|
| `needs_exec` | 验收项出现"运行/测试/语法/编译/通过/unittest/pytest…" | 派给**能执行命令**的执行器，否则审计必然因拿不到运行证据而打回 |
| `needs_write` | 任务或验收项出现"保存/写入/输出到/.md/.docx/文件…" | 派给**能写文件**的执行器（`http` 类纯文本模型会被排除） |

能力表：`cli` = 可写可执行；`acp` = 看 `permission.allow_kinds`（有 `edit` 才能写、有 `execute` 才能跑）；`http_openai` = 都不能。

### 审计契约（只认证据，不认口供）

审计员输出 JSON：`verdict` + `checklist[{item,status,evidence}]` + `findings[]`。
规则：**每项验收都要有第一手证据**（亲自读到的文件内容 / 行号 / 流水线复核退出码），拿不出证据一律 fail；审计输出不可解析时**重试审计**，仍失败则记 blocker 并如实交付（不拿 worker 顶罪）。

### 流水线外部复核（不依赖任何模型的诚实）

需要自验证的任务完成后，**系统自己**在产物目录执行检测到的测试命令，把真实退出码写进审计输入：

- 检测：存在 `test_*.py` / `*_test.py` → `python -m unittest discover -v`；存在 `package.json` 且有 `scripts.test` → `npm test --silent`
- 命令由**系统写死**，不接受模型生成的任意命令（避免把"验证"变成任意代码执行后门）
- 审计规则：`"测试通过"只认复核退出码`，exit≠0 或缺失 → 相关验收项必须 fail

### 实时进度与推送（SSE）

团队页不再靠轮询猜进度，服务端**推**过来：

```
GET /api/events        text/event-stream
data: {"type":"team","items":[{id,state,tasks:[{id,role,harness,status}],...}]}
```

- 服务端每秒比对一次团队快照，**变了才推**（没变化就只发心跳 `: ping`，15s 一次防代理断流）
- 前端 `EventSource` 收到即重绘；连接失败自动回落到 3 秒轮询（`S.es` 标记当前是否在线）
- 鉴权：`EventSource` 不能自定义请求头 → 这个只读流允许 `?token=xxx`（其它接口仍只认 `Authorization`）

实测（真实任务）推送序列：

```
state=running  任务数=0                        ← 指挥官拆解中
state=running  任务数=1  任务状态=[running]     ← 子任务开始
state=auditing 任务数=1  任务状态=[done]        ← 进入审计
state=delivered 任务数=1 任务状态=[done]        ← 交付完成
```

### 交付契约（交付物 ≠ 交付说明）

指挥官最终输出固定为三段，避免"报告代替产物"：

```
<交付物正文本身>        ← 用户拿到就能用，不加标题、不复述过程
---
验收：<逐项结果>
缺陷：<没有就写"无">
```

规划侧也约束：`DELIVER:` 描述的是**用户最终拿到的东西**，是文本就写"一段 N 字正文"，
用户没要文件就不要擅自加"报告/清单/自报行"这类附加结构。

### 交付物保留与归档（不丢历史）

```yaml
team:
  deliverables_keep: 20     # 工作区只留最近 20 条（备份更快）
  archive_pruned: true      # 超出部分归档到 archive/<year>/，不是删除
```

- 工作区：`deliverables/<run_id>/`（最近 20 条，仪表盘直接可查）
- 归档区：`deliverables/archive/<年份>/<run_id>/`（完整保留，`git log` 可追溯）
- **历史记录可查**：`load_teams()` 同时扫描 `*/team.json` 与 `archive/*/*/team.json`，
  所以归档后的运行仍能在 `/api/team` 里看到（前提是当初落过 `team.json`）
- 设 `archive_pruned: false` 则退回"直接删除"行为

### 归档区体积治理（别让归档撑爆备份闸门）

归档区是"完整保留"的，只增不减；而 `deliverables/` 会被整体推到私有仓库，
`backup.max_mb` 是硬闸门 —— 归档无限长，最终会让每日备份直接 `exit=2` 失效（而且只打印一行 ⛔）。
所以归档区自己要有上限：

```yaml
team:
  archive:
    max_mb: 60                # 治理目标（不是硬保证：小交付物与压不动的内容不会被压走）
    compress_after_days: 30   # mtime 老于 N 天就打包成 <年份>/<id>.tar.gz
    evict: false              # true 才允许「压缩后仍超上限就删最老的包」
    evict_requires_commit: true  # 淘汰前要求「HEAD 里的内容与本地包逐字节一致」
    # min_pack_kb: 4          # 小于 N KB 不打包（小文本打包反而更大）
```

> `max_mb` 的语义是**治理目标**：超限时尽量压缩/淘汰并**如实告警**；超过 `min_pack_kb` 的小交付物、
> 以及压不动的二进制不会因此消失。真正「拒绝推送」的硬闸门仍是 `backup.max_mb`（默认 100MB）。

三段式，可逆优先：

| 阶段 | 做什么 | 可逆性 |
|---|---|---|
| pack | 老目录 → `<年份>/<id>.tar.gz`；`team.json` 抽成旁挂 `<年份>/<id>.team.json` | 可 `--restore` 解回；实测 21KB → 1.0KB |
| evict | 压缩后仍超 `max_mb` → 删最老的包，降回上限内即停 | **要求该包已在 git 提交里**（删了也能从 `.git` 对象恢复），旁挂记录保留 |
| 账本 | 动作写 `archive/_manifest.json`（sha256 / 原始字节 / 时间）与 `archive/_governance.log` | `--verify` 可校验、可追溯 |

事务顺序（2026-12 经 L1 审查后修正）：先写 `.tar.gz.tmp` → **逐成员真解压核对文件数与字节数** →
原子 `rename` → 写旁挂 → 记账 → **最后才删原目录**；目录删不干净时保留包与账本，下次只清残留、
不重打包覆盖完整包。`restore` 先在临时目录里校验「成员必须在 `<id>/` 下且是普通文件/目录」
再替换目标，`--force` 时旧目录改名保留而不直接删。

```bash
python tools/archivectl.py                 # 报表（只读：总量 / 上限占比 / 年份分布）
python tools/archivectl.py --apply         # 治理（每次团队交付后也会自动跑一次）
python tools/archivectl.py --verify        # 校验每个包与账本的 sha256
python tools/archivectl.py --restore <id>  # 解回 archive/<年份>/<id>/（包保留）
```

行为约定：

- **控制台不受影响**：`load_teams()` 也扫旁挂 `<id>.team.json`，压缩/淘汰后 `/api/team` 里照样看得到；
  同 id **目录形态优先于旁挂**，排序按记录里的 `created`（不是文件 mtime，否则旁挂会把老任务排成新的），
  淘汰过的记录带 `archive_state: evicted`
- 交付物接口在目录被压缩后返回 404 + `archivectl.py --restore <id>` 的提示；被淘汰的则说明「可从 git 提交恢复」（不 500、不静默空）
- **不配 `team.archive` = 关闭**，行为与旧版完全一致
- 小交付物（< `min_pack_kb`）和压不动的内容（打包后更大）**保持原样**，不留半套包
- 互斥用操作系统持有的文件锁（Windows `msvcrt.locking` / POSIX `flock`），进程被杀由内核释放，不靠「锁文件多老」猜
- `restore` 出来的目录记为 `restored`、mtime 归为当前时间；下次治理把它当现行副本，不会立刻又打包走
- 报表同时给出「整体 deliverables 体积 vs 备份闸门」，避免 60MB 归档预算与 100MB 备份预算各说各话；
  备份被 `max_mb` 拦下时也会提示先跑 `archivectl.py --apply`

### 团队记录持久化（重启不丢）

### 运行产物自动备份（私有仓库）

每次团队跑完，`deliverables/` 会自动 commit + push 到私有仓库（异步，不阻塞交付）：

```
team:
  backup:
    enabled: true
    remote: https://github.com/<你>/agent-core-deliverables.git
    branch: main
    max_mb: 100
```

手动/首次：

```bash
python tools/backup_deliverables.py --init      # 首次：git init + 关联远端 + 首推
python tools/backup_deliverables.py             # 平时：有变化才 commit+push
python tools/backup_deliverables.py --dry-run   # 预览
python tools/backup_deliverables.py --check     # 只做密钥扫描 + 体积检查
curl -X POST http://127.0.0.1:8787/api/backup   # 从控制台触发
```

**两道安全闸门（命中即拒绝推送，exit=2）**：

| 闸门 | 规则 |
|---|---|
| 密钥扫描 | `sk-…` / `ghp_…` / `AKIA…` / `-----BEGIN … PRIVATE KEY-----` / `xox…` / `WEIXIN_TOKEN=…`；只报文件名与类型，**不回显密钥值** |
| 体积上限 | 仓库总量 > `max_mb`（默认 100MB） |

另外 `deliverables/.gitignore` 排除 `*.tmp` / `*.log` / `__pycache__`；备份失败只记日志，不影响交付结果。


每次团队运行结束，把完整快照写到 `deliverables/<run_id>/team.json`；
控制台启动时读回最近 30 条，`GET /api/team` 与 `/api/team/{id}` 照常可查（只是没有 `run` 对象，
交付物仍通过 `/api/team/{id}/deliverable` 读取）。

### 规划输出格式（行式，抗坏）

指挥官同样不再输出 JSON：

```
SUBTASK: t1 | code | 写 calc.py 与 test_calc.py | deps=无 | exec=yes | write=yes
SUBTASK: t2 | text | 写一段使用说明 | deps=t1 | exec=no | write=no
ACCEPT: 正文不超过 40 字
ACCEPT: 全文不含花括号
DELIVER: 可运行的 calc.py
```

- `exec` / `write` 取代原来的 `needs_exec` / `needs_write`，直接决定派给谁能执行/能写文件的执行器
- 解析器 `parse_plan()`：有 `{` 先按 JSON 试，否则按行解析
- **验收项清洗** `sanitize_acceptance()`：剔除"逐条列出/给出/检查是否"这类**指令型**条目
  （实测规划会写给审计员下命令，审计照做，越审越长并打回自己），单项 >60 字截断，最多 5 条；
  清洗后不足 2 条则退回原列表，避免验收标准被清空

### 审计输出格式（行式，抗坏）

审计员**不再要求输出 JSON**（模型经常把引号/换行写坏，导致"审计侧故障"）。现在约定：

```
VERDICT: pass 或 reject
CHECK: ok | <验收项原文> | <证据>
CHECK: fail | <验收项原文> | <证据>
FINDING: <blocker|major|minor> | <问题> | <修法>
```

解析器 `parse_audit()`：输出里有 `{` 就先按 JSON 试（兼容旧输出），失败或本来就不是 JSON 就按行解析。
另有**一致性闸门**：`VERDICT: pass` 但存在 fail 项或 blocker/major 发现时，强制改为 `reject`。

### 产出与接口

- 报告：`~/Obsidian/MyVault/plans/<run_id>.md`（含角色分工、验收项、审计明细、流水线复核、最终交付、成本）
- API：`GET/POST /api/team`、`GET /api/team/{id}`、`GET /api/team/{id}/deliverable`（列文件 + 返回正文）
- 交付物目录：`deliverables/<run_id>/`（`deliverable.md` / `report.md` / `tasks/*.md`），默认只保留最近 20 条
- 成本口径：worker + 审计 + **指挥官规划/交付** 全部计入

## 换一台机器 / 别人安装怎么办

**前提：`config.yaml` 是"本机配置"，不是代码。** 里面写着本机执行器的命令与路径（例如 Kiro 装在
`%LOCALAPPDATA%\kiro-cli\`），不可能对所有机器通用。正确做法是**代码与配置分离**：

| 谁 | 带走什么 | 不带走什么 |
|---|---|---|
| 源码仓库 | `core/`、`tools/`、`tests/`、`README.md`、`config.example.yaml` | `config.yaml`、`.env`、`deliverables/`、`plans/` |
| 每台机器 | 自己的 `config.yaml`（由 doctor 生成/校验）+ `.env` | — |

### 1. 先体检，再谈装配

```bash
python tools/doctor.py                                  # 人看（含登录态）
python tools/doctor.py --no-login                        # 跳过登录探测，更快
python tools/doctor.py --json machine.json               # 机器可读，给安装向导用
python tools/doctor.py --write-config config.generated.yaml   # 生成一份本机能跑的配置
```

体检表列：`harness / type / 启用 / 健康 / 可执行 / 可写 / 命令来源 / 登录态`。
命令来源区分 **PATH**（可移植）与 **绝对路径**（本机专用，换机器会失效）。
登录态目前自动探测 `codex login status` 与 `gh auth status`（Windows 上的 `.ps1` 已做 PowerShell 包装）。

输出三件事：**哪些执行器真的能用**（命令可达 + `health()` 通过）、**它们具备什么能力**
（能不能执行命令 / 能不能写文件）、**当前 team 装配在这台机上是否成立**，不成立时给出替代建议。

### 2. 角色按"能力"绑定，不按名字

`team.workers` 里的名字是**偏好**，不是硬依赖。`TeamRunner` 在启动时做三件事：

- 配置里的执行器在本机不存在 → 按角色的能力要求（`role_requirements`）另找替代，并记进 `rebound`
- 角色一个可用的都没有 → 明确 `log.error`，该角色任务会失败而不是静默跳过
- 审计员/指挥官缺失 → 自动换成"纯文本执行器"（不能执行、不能写文件），避免审计员越权干活

默认能力要求（可在 `team.role_requirements` 覆盖）：

```yaml
role_requirements:
  code:     {exec: true, write: true}    # 要能跑测试、能写代码
  office:   {write: true}                # 要能写文件
  shell:    {exec: true}
  audit:    {exec: false, write: false}  # 审计只读，不许动手
```

### 3. 换机器时的典型结果

| 现象 | 系统行为 |
|---|---|
| 只装了 deepseek（http） | `code` 角色无人可用 → 任务失败并写明"需要 执行+写文件 能力的执行器" |
| 装了 codex 但没装 workbuddy | `office` 角色自动改用 codex（能写文件） |
| 没有 `audit_ro` | 审计员改用纯文本执行器，并在报告里记下这次替代 |
| 命令不在 PATH | doctor 标红"未找到"；建议把 `cmd` 的第一项改成命令名（靠 PATH），或让用户显式给路径 |

### 4. 生成配置（别人装机的实际路径）

```bash
cp config.example.yaml config.yaml                       # 模板：无绝对路径、无密钥
python tools/doctor.py                                   # 看本机哪些能用
python tools/doctor.py --write-config config.generated.yaml   # 只生成，不动 config.yaml
python tools/doctor.py --dry-run                         # 预览要改哪些
python tools/doctor.py --apply                           # 合并进 config.yaml（自动备份）
```

`--apply` 的保证（实测）：

| 保证 | 实现方式 |
|---|---|
| **先备份** | `config.yaml.bak_YYYYmmdd-HHMMSS`，回滚就是把备份复制回去 |
| **只改三处** | 每个 harness 的 `enabled` / `cmd`、`team` 段；`vault/console/usage/router` 与所有注释原样保留 |
| **最小变更** | 原配置里的角色列表**只要能跑就保持原样**（不会因为"更聪明"就换掉你选定的执行器）；只有本机缺失的才替换 |
| **保留换行符** | 原文件是 CRLF 就写回 CRLF（按行处理，不按 `\n` 切） |
| **不碰密钥** | 只处理结构与命令，`${ENV}` 占位符不动 |

生成规则（尊重人的选择，不只是"能跑就行"）：

- 原配置里点过名的执行器优先（`text: [deepseek]` 仍会选 deepseek）
- 然后按"副作用小的优先"：纯文本岗挑不能执行、不能写的
- 再按类型：`http_openai` < `cli` < `acp`（文本岗用 http 更快更便宜）
- `enabled` 只保留 health 通过的执行器；顶层 `vault/console/usage/router` 段原样带过去

模板与真实配置的分工：

| 文件 | 是否入库 | 内容 |
|---|---|---|
| `config.example.yaml` | ✅ 入库 | 无绝对路径、无密钥、可读的模板 |
| `config.yaml` | ❌ 不入库 | 本机真实配置（由 doctor 生成或手改） |
| `config.generated.yaml` | ❌ 不入库 | doctor 体检后生成的候选配置 |
| `.env` | ❌ 不入库 | 密钥 |

### 5. 不要把绝对路径写进要分发的配置

`cmd` 第一项优先用**命令名**（`codex`、`kiro-cli`、`codebuddy`），让 PATH 解析；
只有确实不在 PATH 的才写绝对路径，并且**那句注释里写清"本机专用"**。

## 记忆治理（Vault = 唯一事实来源）

三条护栏，缺一条这套记忆就会烂：

### 1. 版本控制（可回滚）
Vault 本身是个 git 仓库（`git init` 于 2026-12-07）：

```bash
cd ~/Obsidian/MyVault
git log --oneline          # 每次审核合并/自动合并都有提交
git diff HEAD~1            # 看清楚这次合并改了什么
```
`.gitignore` 已排除 `.obsidian/workspace*.json`（Obsidian 的窗口状态）与临时文件。

### 2. 审核分级（不让人成为瓶颈）
```yaml
vault:
  auto_merge_confidence: 0.9   # ≥0.9 自动合并；低于阈值留人工（null = 全人工）
```
阈值之下仍是人工：`python memctl.py pending` 看灰区，`approve/reject` 处理。
审核历史留在 proposals 的 `reviewed_by/reviewed_at/merged_into` 里；自动合并的记为 `auto(conf>=0.9)`。

### 3. 远端备份（私有仓库）
Vault 已推送到私有仓库：`github.com/oldruntu1205/agent-core-memory`（分支 `master`，private）。

```bash
cd ~/Obsidian/MyVault
git add -A && git commit -m "memory: <说明>" && git push    # 日常同步
git log --oneline                                           # 变更历史
```
认证用本机 `gh` 的 keyring（`gh auth status` 可查），无需在仓库里放 token。

### 4. 运行记录型事实自动过期
"某次验收通过""已创建文件"这类内容一周后就过时，会稀释检索质量。它们合并进 facts 时自动带 `expires`：

```yaml
vault:
  ephemeral_ttl_days: 7     # 0 = 关闭
```
- 判据在 `vault.looks_like_run_record()`：命中运行记录特征（`审计结论/已创建/验收通过/tests ok…`）加分，命中规则特征（`必须/约定/命令是/位于…`）减分，净分 ≥1 才标记——**规则类事实不会被误判**
- 过期后 `_load_facts()` 自动跳过，不会进入任何注入
- 回填已有事实：`python memctl.py expire`

### 5. 注入敏感度（谁有资格看什么）
```yaml
vault:
  inject:
    restricted_harnesses: [hermes]   # 会把上下文发给第三方模型（OpenRouter 免费档）
    restricted_tags: [public]        # 受限执行器只能收到带 public 标签的事实
    restricted_profile: false        # 不给受限执行器注入 shared/profile.md
```
- 普通执行器（codex/kiro/workbuddy/deepseek）：画像 + 全部相关事实 + 显式笔记
- 受限执行器（hermes 等走第三方 API 的）：**只有 `public` 标签的事实**，无画像、无 `context_notes`
- 想让某个事实对受限执行器可见：在它的 frontmatter `tags` 里加 `public`
- 自测：`python tests/test_vault_inject.py`

> 注意：只有**相关**的事实才会被注入（按 tag/key 命中与 `global` 标签打分），不是全库塞进去。

## 各 harness 接入方式（已核实）
| Harness | 接入 | 命令 | 前提 |
|---|---|---|---|
| Codex | ACP / CLI | `npx -y @zed-industries/codex-acp` 或 `codex exec` | Node |
| OpenClaw | ACP | `openclaw acp` | Gateway 在运行 |
| Hermes | ACP | `hermes acp` | 装 ACP extra，`hermes acp --check` |
| DeepSeek Harness | ACP / headless | `dsh --profile acp` / `dsh --profile headless "..."` | — |
| Kiro | CLI | `%LOCALAPPDATA%\kiro-cli\kiro-cli.exe chat --no-interactive --trust-tools=fs_read "..."` | 已登录（`kiro-cli whoami`）；不在 PATH；**会自更新并迁移安装目录** |
| WorkBuddy | CLI 已跑通，差登录 | `node ...\cli\dist\codebuddy-lite-wb.mjs -p "..."` | 首次需交互 `/login`；`bin\codebuddy` 单独跑会 MODULE_NOT_FOUND |
| AWS Quick | ❌ 不是执行器 | 无（它是 ACP **客户端**） | 它的编码 agent 就是 `kiro-cli acp`（见 `~/.quickwork/profiles/*/acp_agents.json`）；本地 8780 仅 `/health` 开放，其余全 401 |

> 状态说明：**codebuddy 命令行入口已移除**——本机实测它只是 WorkBuddy 5.12.3 Electron 包内的 Node 脚本（无 `.cmd`/`.exe`、不在 PATH），当外部 CLI 调不通；**WorkBuddy 作为 harness 保留**，等官方提供 CLI/ACP 后再接。
> **Claude Code 已移除**：本机 `claude -p` 返回 `Not logged in`，无法当执行器。
> **Muse 不进 harness 表**：本机的 “Muse” 是 Chrome 安装的网页应用（`chrome_proxy.exe --app-id=hichoggbhebpgpgcbcgfpkjmohpcflhh`），没有本地进程/二进制/API，不可能被调度成执行器。

自检：`python tools/check_harness.py`

## 本机已装 agent 产品全清单（2026-12-07 实测，防止再漏报）
> 判定口径：**能被 `run(task)` 调度成执行器**才算 harness。桌面客户端 / 网页应用 / 纯模型服务都不算，即使装了也不进 config。

| 产品 | 版本 | 能当执行器？ | 入口 | 实测/备注 |
|---|---|---|---|---|
| Codex CLI | 0.162.1 | ✅ 已启用 | `codex exec` | 真实调用 17.1s → `OK` |
| DeepSeek Harness | 0.2.3-alpha.2 | ✅ 可用 | `dsh --profile acp` / `headless` | 握手 1.2s + session/new OK；headless 5.0s → `OK` |
| Kiro CLI | 3.8.2.0 | ✅ 可用（两种形态） | `kiro-cli acp`（推荐，权限可控）/ `kiro-cli chat --no-interactive` | ACP 实测 1.0s 握手 + 5.0s 出 `OK`；CLI 实测 8.5s；**自更新会迁移安装目录** |
| OpenClaw | 2026.11.3（+Companion 2026.11.2-alpha.10） | ⚠️ 握手 OK，跑不出结果 | `openclaw acp` | 缺模型凭据（`auth_profile_store` 0 条）→ `Couldn't connect to the AI service` |
| Hermes Agent | 0.22.5 | ✅ 可用（免费模型） | `hermes acp` | 已切 OpenRouter `nvidia/nemotron-3.5-lightning:free`；实测 8.5s → `OK` |
| deepseek_pro | deepseek-v4-pro | ✅ 可用（纯文本） | `POST /chat/completions` | 无工具，专用于审计/终审角色 |
| audit_ro | kiro-cli 3.8.2 | ✅ 可用（只读） | `kiro-cli acp` + `allow_kinds: [read, search, think]`、`write_roots: []` | 团队审计员：能读文件核对，不能改不能跑 |
| AWS Quick | 1.2.4759 | ❌ 不是执行器 | 无 | 它是 ACP 客户端，内部启动 `kiro-cli acp`；本地 OutpostServer 除 `/health` 外全 401（兜底鉴权，无法枚举 API） |
| WorkBuddy | 5.12.3 | ⏳ 差登录 | `node <cli>\dist\codebuddy-lite-wb.mjs -p "..."` | 实测 5s 返回 `Authentication required. Please use /login` |
| Claude Code | 2.1.215 | ❌ 不可用 | `claude -p` | `Not logged in`；已从 config 移除 |
| Gemini（桌面版） | 1.24.1 | ❌ 不适用 | 无 | Chromium 打包客户端；无监听端口、无 CLI 参数、无 `~/.gemini`；pip/uv/npm 均无 Gemini CLI |
| Muse | 1.0 | ❌ 不适用 | 无 | Chrome PWA（`--app-id=hichoggbhebpgpgcbcgfpkjmohpcflhh`），无本地进程/二进制/API |
| Kiro Crew | 0.14.2 | ❌ 不适用 | 无 | 桌面客户端 |
| Codex Web GPT | 6.2.0 | ❌ 不适用 | 无 | 桌面客户端 |
| DeepSeek Harness（旧） | 0.1.0-rc.12 | ❌ 残留 | — | 注册表里仍有条目，可清理 |
| Ollama | 0.40.21 | ❌ 非 harness | `127.0.0.1:11434` | 本地模型服务，可当 provider 用，不是执行器 |

## 用量与成本
- 每次调用都会经过 `Metered`，包括路由、规划和汇总时的调用，记录写到 `data/usage.jsonl`
- **真实 token**：DeepSeek API 返回 usage，区分缓存命中和未命中；ACP 的 agent 如果返回 usage 也会读取
- **估算**：CLI 类和不返回 usage 的 harness 按字符估算，报表里标为"估算次数"
- **计价**：`harnesses.<名>.pricing`，单位是元/百万 tokens，支持高峰倍率和节假日；订阅制写 `billing: subscription`，只计 token 不计费
- **预算**：`usage.budget` 可设全局日/月上限，也可以给单个 harness 设日/月上限和每日调用次数；`on_exceed: block` 时超限任务直接拒绝，自动回退给 default
- 查看：`python usagectl.py`（今日）/ `month` / `report`（写 Vault 的 `_system/usage.md`）；HTTP 接口：`GET /api/usage`

## Web 控制台
`python main.py serve`，浏览器打开 http://127.0.0.1:8787/

五个页面：**任务**（提交、选执行器、看输出）· **计划**（拆解进度和子任务结果）· **记忆**（审核提议）· **费用**（预算进度、各执行器明细、14 天趋势）· **状态**（各 harness 是否可用、并发）

### 访问方式（默认仅本机；对外只是可选项，不绑定任何软件）

默认 `console.host: 127.0.0.1` → 只有本机能开 `http://127.0.0.1:8787/`。
要手机/别的设备用，一条命令切换（**不改配置文件**，环境变量驱动，随时可回退）：

```powershell
powershell -ExecutionPolicy Bypass -File tools\expose.ps1                # 仅本机（默认 / 回退）
powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Mode lan      # 局域网：手机同一 Wi-Fi
powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Mode lan -OpenFirewall   # 顺带放行防火墙（管理员）
powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Mode tailscale           # 可选：Tailscale 私有网
powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Stop          # 收起，回到仅本机
powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Rotate        # 轮换口令（旧口令立即失效）
```

| 方式 | 需要什么 | 适合 |
|---|---|---|
| 本机 | 无 | 自己在这台机器用（默认） |
| 局域网 | 无（同一 Wi-Fi） | 手机 / 平板；首次可能要放行防火墙 |
| 自建反代 | nginx / caddy + 你自己的证书 | 有域名、要 HTTPS、要对公网 |
| Tailscale | 装 Tailscale 并登录（**可选**） | 不在同一网络，又不想暴露公网 |

- 口令：`.env` 的 `CONSOLE_TOKEN`（脚本生成，不回显）。非本机访问必须 ≥16 位，否则**拒绝启动**（两条入口同一把锁）。
- 手动起服务：`tools\serve.cmd`（幂等：已在监听就什么都不做）；日志 `%TEMP%\agent_core_serve.log`。
- 环境变量覆盖：`CONSOLE_HOST=0.0.0.0`、`CONSOLE_PORT=9000`（优先于 `config.yaml`），用完删掉即回默认。
- 反代示例（caddy，自带证书）：

```
console.example.com {
    reverse_proxy 127.0.0.1:8787
}
```

- ⚠️ 这个控制台能提交「在本机执行命令」的任务：别把 8787 直接映射到公网；要对公网就走反代 + 口令 + 反代层鉴权/白名单。

### API
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/status | 运行状态、harness 列表、今日费用、待审核数 |
| GET/POST | /api/tasks | 任务列表 / 提交 `{prompt, harness?, project?, tags?}` |
| GET | /api/tasks/{id} | 任务详情和完整输出 |
| GET/POST | /api/plans | 计划列表 / 提交 `{prompt}` |
| GET | /api/plans/{id} | 计划详情 |
| GET | /api/proposals | 待审核记忆 |
| POST | /api/proposals/{name}/approve, /reject | 审核（reject 可带 `{reason}`） |
| GET | /api/usage?period= | 用量与费用 |

所有 `/api/*` 在设置 token 后需要 `Authorization: Bearer <token>`。任务和计划只保存在内存里，重启后会清空（运行记录在 Vault 里有完整存档）。

## 向量检索（可选）
默认是关键词匹配；facts 变多、或者任务描述和事实用词不一致时（"上线"对不上"发布流程"），可以打开混合检索。

1. 装 [Ollama](https://ollama.com)，运行 `ollama pull bge-m3`（多语言模型，约 1.2GB，中文可用）
2. `config.yaml` 里 `vault.retrieval.mode` 改成 `hybrid`
3. 首次任务会自动建索引（存 `data/facts_index.json`），之后只对新增或改动的事实重新计算；在 Obsidian 里手工改事实也会被发现（最迟 `facts_cache_ttl` 秒）

**行为**
- 混合得分 = 0.7 × 向量相似度 + 0.3 × 关键词得分；`global` 标签的事实仍然优先注入
- 向量和关键词都不沾边的事实不会注入，所以无关任务不会被塞一堆东西
- embedding 服务没开、超时、返回异常：自动退回关键词模式，任务不受影响；连续失败 3 次后暂停 5 分钟再试
- 换 embedding 模型：索引自动重建；也可以手动 `python memctl.py reindex`

**调参**：`python memctl.py search "你的任务描述"` 会列出每条事实的向量分、关键词分和总分。该注入的没进来就调低 `min_similarity`，不相关的混进来就调高。不同模型的相似度分布差别很大，换模型后需要重新调。

用其他服务（云端 embedding API 等）：`protocol: openai`，填 `base_url` 和 `api_key`，需要服务提供 `/embeddings` 接口。
