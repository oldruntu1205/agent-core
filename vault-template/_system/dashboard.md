# 🧠 Agent Core 看板
> 需要安装 Dataview 插件

## 待审核的记忆提议
```dataview
TABLE source AS 来源, confidence AS 置信度, key, created AS 时间
FROM "proposals"
WHERE status = "pending"
SORT confidence DESC
```

## 最近 20 次运行
```dataview
TABLE source AS 执行器, status AS 状态, seconds AS 秒, project AS 项目
FROM "agents"
WHERE type = "run"
SORT created DESC
LIMIT 20
```

## 失败任务
```dataview
LIST FROM "agents" WHERE type = "run" AND status = "failed" SORT created DESC LIMIT 10
```

## 30 天未更新的 facts（考虑标记 stale）
```dataview
TABLE updated, sources
FROM "shared/facts"
WHERE status = "active" AND date(updated) < date(today) - dur(30 days)
```
