from dataclasses import dataclass, field
from datetime import datetime
import uuid

@dataclass
class Task:
    prompt: str
    harness: str | None = None        # 手动指定则跳过路由
    project: str | None = None        # 关联 projects/<project>/，用于注入项目上下文
    tags: list[str] = field(default_factory=list)            # 用于匹配 shared/facts
    context_notes: list[str] = field(default_factory=list)   # 额外注入的 Vault 笔记路径
    purpose: str = "task"             # task / route / plan / merge —— 用于成本拆分
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

@dataclass
class Result:
    task_id: str
    harness: str
    ok: bool
    output: str
    seconds: float
    error: str | None = None
    # {"input": 未命中缓存的输入, "cached": 命中缓存的输入, "output": 输出, "estimated": bool}
    usage: dict | None = None
    cost: float = 0.0
    # 本次调用注入的上下文的最高敏感级别（public/internal/private/secret）；
    # 用于判断"这份产出能否交给跨信任域的消费者"（P0-01）
    context_level: str | None = None
    # 输出被截断（如 ACP stopReason=max_tokens）≠ 完整成功（P2-03）
    truncated: bool = False
