# 安全模式：个人开发 vs 企业生产（V0.2.1）

> 目标：把"安全"变成可验证的配置差异，而不是文档里的形容词。
> 自检命令：`python -m core.config_guard <config> --mode personal|enterprise`

## 1. 两种模式

| 维度 | 个人开发（默认） | 企业生产 |
|---|---|---|
| 数据分级 | `vault.inject.restricted_harnesses`（只有 hermes 受限） | `context_policy.mode: enterprise`，`http_openai` 一律受限 |
| 跨域数据 | 受限执行器拿 public | 同左，且派生载荷（任务产出/审计材料）也按级别过滤 |
| 执行器沙箱 | 允许 `danger-full-access`（本机稳定性原因，**只告警**） | 必须有可识别沙箱参数，否则 `config_guard` 判 **error** |
| 控制台 | 回环 + 可选 token | 回环 + token ≥16，对外经鉴权反代 |
| 审计员 | 建议只读（只告警） | 必须只读，否则 **error** |
| 人工审批 | 不强制 | `security.approval: required` |
| 归档淘汰 | `evict: false` 默认 | 同样默认 false；要删必须先有备份提交 |

两种模式的差别**只在配置**，代码路径相同；这样不会出现"企业版另有一套逻辑"的漂移。

## 2. 迁移（个人 → 企业）

1. 复制 `config.enterprise.example.yaml` 为部署配置，按需改路径/远端。
2. `python -m core.config_guard <新配置> --mode enterprise` 必须 0 error。
3. 凭据全部走环境变量（`DEEPSEEK_API_KEY` / `CONSOLE_TOKEN` / `BACKUP_REMOTE`），配置里只留 `${VAR}`。
4. `python tests/run_all.py` 必须全绿（19 组用例 + 归档 + 备份 + 配置基线）。

## 3. 回退

- 把 `context_policy.mode` 改回 `personal`（或删掉整段 `context_policy`）即回到旧行为：
  受限集合退回 `vault.inject.restricted_harnesses`，`danger-full-access` 只告警不拦。
- 没有数据库迁移、没有改文件格式，回退不需要数据操作。
- 归档/备份/预算的开关都在原配置段里，单独关掉即可（`team.archive.*` / `team.backup.enabled` /
  `usage.budget.per_harness.*`）。

## 4. 边界声明（不要误读为"已安全"）

1. **ACP 客户端授权 ≠ 操作系统沙箱**：`core/adapters/acp.py` 的读/写/执行检查约束的是
   "agent 通过 ACP 请求我们允许它做什么"。agent 自己 fork 的进程仍以当前用户身份运行，
   可以直接读写磁盘。真正的隔离需要 OS 层（容器 / 受限用户 / 文件 ACL）。
2. **测试隔离 = 环境变量白名单 + cwd**，不是沙箱：`TeamRunner._verify_env()` 只剔除密钥类
   环境变量，不限制进程能访问的路径。
3. **进程回收**保证"任务结束后没有后代残留"，不保证"任务运行期间的行为可控"。
4. **预算硬约束**只在配置了 `budget.per_harness.<h>.max_cost_per_call` 时成立；否则账本标记
   `budget_mode: soft`，只能事后统计，不得对外宣称硬限额。
5. **本地词表/估算**：token 拿不到时按字符估算并标 `estimated`，成本报表不因此变成"精确值"。
6. **备份密钥扫描的范围**：工作区文本文件、`.tar.gz` 包内文本成员、以及待推送历史对象里
   同样后缀的文件。**二进制文件不在扫描范围内**——不能宣称"任意格式都已覆盖"
   （见 `_evidence/v0.2.1-hardening/08-known-limitations.md`）。
