# V0.2.1 发布审批记录

| 项 | 值 |
|---|---|
| 版本 | **V0.2.1 Security & Runtime Hardening** |
| 审批方 | L1（`gpt-6.1-sol`，只读沙箱，`codex exec -s read-only`） |
| 审批提交 | `df72a7e`（`main`，已 push） |
| 审批轮次 | 共 3 轮：`APPROVED_WITH_FIXES` → 两项必改收口 → **`APPROVED(releasable=yes)`** |
| 回执原文 | `_evidence/v0.2.1-hardening/l1_reply_v021_release.md` |
| 托管 CI | Run 48333723753，4/4 success（Win+Linux × py3.10/3.12） |
| 门禁 | 个人模式 + 企业模式均 exit=0（19 组用例 + 归档 + 备份 + 配置基线） |

## 1. L1 最终判定（逐字）

```
VERDICT: APPROVED(releasable=yes)
P0-01/P1-06: CLOSED
新引入问题: none（依据所贴送审内容，未经独立复核）
releasable: yes（企业受控配置与托管 CI 两项前置已满足；无新增必补项，四项已知边界继续登记）
```

## 2. 状态位（本文件即状态来源）

```
release_approved = true      # L1 releasable=yes（提交 df72a7e）
production_ready = true      # 代码与证据达到发布门禁；部署必须使用企业受控配置
security_verified = false    # L1 未独立复核实现（只审送审包）；真实 provider/浏览器/soak 未测
```

说明：
- `release_approved` 与 `production_ready` 的成立**绑定在 `df72a7e` + 企业受控配置**上，
  不是"任意配置下的通行证"。本机个人配置里的 `danger-full-access` 不适用于对外部署。
- `security_verified=false` 是诚实标注：L1 明确"未经独立复核"，本仓库也没有第三方安全测试报告。

## 3. 已关闭的整改项

P0-01～P0-04、P1-01～P1-07、P2-01～P2-09 全部关闭，逐项映射见
`_evidence/v0.2.1-hardening/01-findings-traceability.md`。

## 4. 继续登记的已知边界（L1 明确要求继续挂账）

1. ACP 客户端授权 ≠ OS 沙箱；测试隔离 = 环境变量白名单 + cwd；进程回收只管"结束后无残留"。
2. 硬预算需配 `budget.per_harness.<h>.max_cost_per_call`，否则账本标 `soft`（不得宣称硬限额）。
3. 备份密钥扫描只覆盖文本后缀与 `.tar.gz`；待推送历史对象上限 3000（超限即拒绝推送）。
4. 未实测：真实 provider、真实浏览器、多进程 soak。

## 5. 部署要求（生产）

- 使用 `config.enterprise.example.yaml` 派生的部署配置（CLI 带沙箱参数、http 执行器受限、
  审计员只读、控制台仅回环 + token）。
- 部署前在目标机执行：
  ```bash
  python -m core.config_guard <部署配置> --mode enterprise   # 必须 0 error
  python tests/run_all.py                                    # 必须全绿
  ```
- 回滚：`git revert` 到 `df72a7e` 之前的提交；无数据库/Schema 迁移；本机 `config.yaml` 不入库，
  不随回滚变化。

## 6. 与本次审批相关的 CI 事实

CI 首两轮**红**，暴露 4 个本地测不出的跨平台缺陷（Windows 控制台编码、POSIX 反斜杠语义、
POSIX `getpgid` 导致进程组漏杀、异步用例里再 `asyncio.run`）；全部修复后才绿。
详见 `_evidence/v0.2.1-hardening/07-ci-results.md`。
