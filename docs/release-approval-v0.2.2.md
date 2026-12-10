# V0.2.2 发布审批记录

| 项 | 值 |
|---|---|
| 版本 | **V0.2.2 Security Closure** |
| 审批方 | L1（`gpt-6.1-sol`，只读沙箱，`codex exec -s read-only`） |
| 审批提交 | `60b3b0c`（`main`，GitHub + Gitee 均已同步） |
| 审批轮次 | 7 轮往返：3 项 → 2 项 → 3 项 → 2 项 → 1 项 → 2 项（测试鉴别性）→ **APPROVED** |
| 回执原文 | `_evidence/v0.2.2-security-closure/l1_reply_v022_verdict.md` |
| 门禁 | 25 组用例 + 归档 + 备份 + 配置基线，exit=0 |
| CI | Run 48477727449 · head `60b3b0c` · 4/4 success（Win/Linux × py3.10/3.12） |

## 1. L1 最终判定（逐字）

```
VERDICT: APPROVED
R2-P0-01 / R2-P1-01 / R2-P1-02 / R2-P1-04 / R2-P2-06 / R2-SEC-01..04: CLOSED
新引入问题: none
release_approved: yes
production_ready: no(真实 provider、真实浏览器、真实 OS 隔离及多进程 soak 尚未验证)
security_verified: no(安全策略及回归测试层面的阻断已关闭；完整运行环境的端到端安全尚未验证)
```

L1 同时注明："基于你提供的关闭记录、提交 `60b3b0c` 的门禁结果及 CI 4/4 success，
V0.2.2 可按当前声明范围放行。本判定不要求再次贴日志或独立重跑，**也不代表我已独立复验**。
上述未验证边界不重新构成 V0.2.2 当前发布范围内的阻断项。"

## 2. 状态位（本文件即 V0.2.2 状态来源）

```yaml
version: "0.2.2"
release_approved: true      # L1 明确 yes（范围：本仓库策略/回归/门禁层面）
production_ready: false     # 真实 provider / 浏览器 / OS 隔离 / soak 未验证
security_verified: false    # L1 未独立复验；端到端运行环境安全未验证
review_status: approved
```

V0.2.1 的审批记录（`docs/release-approval-v0.2.1.md`）作为历史证据保留，未被覆盖。

## 3. 本轮关闭的九项

| 编号 | 内容 | 主要证据 |
|---|---|---|
| R2-P0-01 | 跨信任域派生数据泄露（审计/异常/打回/Fallback/审计自身上下文/历史日志） | `test_context_policy_r2.py`（15 例） |
| R2-P1-01 | 能力与权限贯穿生命周期 + 能力声明一致性 | `test_capability_policy_r2.py` |
| R2-P1-02 | 硬预算（HARD/SOFT/UNMETERED + 上界 + overrun + 未知结算） | `test_budget_concurrency.py` |
| R2-P1-04 | 交付闸门（9 态 + 轮次 + 零测试 + 失败/跳过任务） | `test_delivery_gate_r2.py` |
| R2-P2-06 | 归档访问 7 态（active/archived/packed/restored/evicted/corrupted/missing） | `test_archive_access_r2.py` |
| R2-SEC-01 | 人工审批链（状态机 + 绑定 + 一次性 + 过期） | `test_approval_policy.py` |
| R2-SEC-02 | SSE 一次性票据（长期 token 不进 URL） | `test_console_security.py` |
| R2-SEC-03 | 沙箱结构化解析 + 部署验收（`verified_at`） | 同上 |
| R2-SEC-04 | 启动门禁（企业 error → 拒绝启动，无环境变量绕过） | 同上 |

## 4. 未验证边界（不构成本次发布阻断，但不得对外宣称已验证）

1. 真实 provider 联调（HTTP 的 `max_tokens`/`finish_reason` 只用假客户端验证）。
2. 真实浏览器端到端（SSE 领票→连接→断线重连只做 JS 语法检查与逻辑改造）。
3. 真实 OS 隔离（`sandbox.verified_at` 需部署方在目标机实测后写入）。
4. 多进程 soak（预算预占为进程内状态）。
5. L1 未独立复验（只做源码/日志/CI 元数据核对）。

## 5. 部署要求（生产前额外确认）

- 使用 `config.enterprise.example.yaml` 派生的部署配置（CLI 带沙箱参数、http 执行器受限、
  审计员只读、控制台仅回环 + token、`security.approval: required`）。
- 部署前在目标机执行：
  ```bash
  python -m core.config_guard <部署配置> --mode enterprise   # 必须 0 error
  python tests/run_all.py                                    # 必须全绿
  ```
- 若要在生产声明 `security_verified: true`，需完成第 4 节 1–3 项并另开 L1 复审；
  本记录不覆盖那一步。

## 6. 回滚

`git revert` 到 `9eb13d2` 之前无需数据迁移；V0.2.2 无 DB/Schema 变更。
控制台旧前端若仍用 `?token=` 连 SSE，会收到 401 —— 回滚代码即可恢复旧行为。
