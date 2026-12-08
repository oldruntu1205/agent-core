---
type: decision
id: "0001"
status: accepted
created: 2026-11-24
source: human
tags: [architecture]
---
# 用 Obsidian 作为各 harness 的共享记忆

## 背景
多个 harness 各自有记忆，信息割裂。

## 决定
以 Vault 为唯一事实来源；harness 只写自己的目录，长期知识经提议审核后进入 shared/facts/。

## 影响
新增记忆需要审核，换来可追溯、不互相污染。
