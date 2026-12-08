# INSTALL · Agent-core 装机指南

> 一页装完。全程 4 步，约 10 分钟。**没有列出的步骤就不要做**——这套系统的不变量只有三条：
> ① 配置是本机的（不随代码走）② 角色按「能力」绑定（不是按名字）③ 审计只认证据（不是模型自述）。

---

## 0. 前置条件

| 项 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10+ / Linux / macOS | Windows 已验证（PowerShell） |
| Python | **3.10+** | `python --version` |
| 执行器 | **至少 1 个** | 最少可用集见第 3 节 |
| 网络 | 能访问你选的模型 API | DeepSeek / OpenRouter 等 |

```bash
git clone <本仓库> && cd Agent-core
python -m pip install -r requirements.txt
```

---

## 1. 装执行器（harness）

系统本身不带模型能力，能力来自外部 harness。**装哪个由你决定**，常见组合：

| harness | 安装方式 | 类型 | 能执行命令 | 能写文件 |
|---|---|---|---|---|
| `codex` | 官方 CLI，`codex login` | cli | ✅ | ✅ |
| `kiro-cli` | `kiro-cli`（ACP 模式） | acp | ❌（只读/写） | ✅ |
| `codebuddy`（WorkBuddy） | `npm i -g @tencent-ai/codebuddy-code` | cli | ✅ | ✅ |
| `dsh`（headless） | 已装 DSH 就有 | cli | ✅ | ✅ |
| `deepseek` | 不需要装，填 API key | http | ❌ | ❌ |
| `hermes` | 官方安装器 | acp | ❌ | ❌ |

> **能力列是硬事实**：系统就按这两列做分派与审计隔离，见第 3 节。

---

## 2. 配置密钥

```bash
cp .env.example .env      # 若没有该文件，直接新建 .env
```

`.env` 只放密钥，**不要写进 config.yaml**：

```ini
DEEPSEEK_API_KEY=sk-xxxx
# OPENROUTER_API_KEY=sk-or-xxxx
# CONSOLE_TOKEN=            # 给控制台加访问口令（多人共用时建议填）
```

config.yaml 里一律写 `${VAR}` 占位符，加载时替换；环境变量优先于 `.env`。

---

## 3. 生成本机配置（关键一步）

```bash
cp config.example.yaml config.yaml         # 模板：无绝对路径、无密钥
python tools/doctor.py                     # 体检：谁能用、登录了没、能力是什么
python tools/doctor.py --dry-run           # 预览会改哪些行
python tools/doctor.py --apply             # 合并进 config.yaml（自动备份）
```

`doctor` 会打印一张表：

```
harness      type        启用  健康  可执行  可写  命令来源    登录态
codex        cli         True  True  True   True  PATH       已登录（Logged in using ChatGPT）
deepseek     http_openai True  True  False  False 未配置 cmd
...
可用执行器：2 / 启用 2 / 总数 13

=== team 装配 ===
  code      配置=['codex'] → 可用=['codex']
  ✅ 这台机器上 team 装配成立
```

### 最少可用集

| 岗位 | 要求 | 没有会怎样 |
|---|---|---|
| 指挥官 `commander` | 任意可用执行器 | 无法拆解/交付 |
| 审计员 `auditor` | **只读**（不能执行、不能写） | 会退化为普通文本执行器，审计可信度下降 |
| `office` | 能写文件 | 需要落盘的任务失败 |
| `code` | 能执行 + 能写 | 无法自验证（跑测试/构建） |

**只有一个 `codex` 也能跑**：它同时满足指挥官、审计（退化为只读提示词）、office、code 四个位置——`doctor` 会自动把缺的岗位补上。

### `--apply` 的保证

- 先备份 `config.yaml.bak_<时间戳>`，回滚 = 复制回去
- 只改 `enabled` / `cmd` / `team` 三处，**注释与其它段原样保留**
- **最小变更**：原来的角色列表只要能跑就不动，只替换本机缺失的
- 保留原文件换行符（CRLF/LF）

---

## 4. 启动与验证

```bash
python main.py serve                       # Web 控制台 + API，默认 127.0.0.1:8787
```

打开 <http://127.0.0.1:8787/>，**先看「状态」页：8 个灯亮 = 装配成立**。

跑第一个团队任务（命令行或网页「团队」页）：

```bash
python main.py --team "把 README 的 harness 清单整理成一页对外说明，不超过 200 字"
```

**验收标准**（缺一不可）：

1. 状态页所有执行器 `健康`，`team 装配成立`
2. 团队任务最终 `已交付` + 审计 `通过`
3. `deliverables/<run_id>/` 下有三个文件：`deliverable.md` / `report.md` / `tasks/*.md`
4. `~/Obsidian/MyVault/plans/<run_id>.md` 有报告（若启用 Vault）

---

## 4.5 可选：运行产物自动备份（私有仓库）

```bash
gh repo create <你的账号>/agent-core-deliverables --private    # 或网页上建空仓库
python tools/backup_deliverables.py --init                     # 关联远端并首推
```

然后在 `config.yaml` 的 `team` 段确认：

```yaml
  backup:
    enabled: true
    remote: https://github.com/<你的账号>/agent-core-deliverables.git
    branch: main
    max_mb: 100
```

之后每次团队任务结束会自动推送。**密钥扫描命中会拒绝推送**（`exit=2`），
不会把密钥推上远端——先清掉命中的文件再重试。

## 5. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `未找到命令` | 该 harness 不在 PATH | 写绝对路径进 `cmd`，或把它加进 PATH |
| `登录态: 未登录` | harness 没登录 | `codex login` / 对应产品的 login |
| `角色 X 没有可用执行器` | 没人满足该岗位能力 | 装一个能写/能执行的 harness，或改 `role_requirements` |
| `team.auditor 具备执行能力` 警告 | 审计员能动手，可能替工人重做 | 换纯文本执行器当审计 |
| 端口 8787 被占 | 已有实例在跑 | 先 `kill` 旧进程，或改 `console.port` |
| `Doctor` 报 `绝对路径` | 配置里写了本机路径 | 正常；换机器时重新 `--apply` |
| YAML 解析失败 | 手工编辑缩进错 | `python -c "import yaml;yaml.safe_load(open('config.yaml'))"` 定位行号 |

---

## 6. 回滚与卸载

```bash
# 回滚配置（--apply 都会留备份）
cp config.yaml.bak_<时间戳> config.yaml

# 卸载：删除本目录即可；另外清理这些运行产物
rm -rf deliverables/ plans/ __pycache__/
# Vault（可选）：~/Obsidian/MyVault
```

---

## 附：目录职责

| 路径 | 是否入库 | 作用 |
|---|---|---|
| `core/` `tools/` `tests/` | ✅ | 代码 |
| `config.example.yaml` | ✅ | 配置模板 |
| `config.yaml` | ❌ | 本机配置（doctor 生成） |
| `.env` | ❌ | 密钥 |
| `deliverables/` `plans/` | ❌ | 运行产物 |
| `~/Obsidian/MyVault` | 独立 git 仓库 | 共享记忆 |
