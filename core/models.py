from dataclasses import dataclass, field
from datetime import datetime
import uuid


@dataclass
class ExecutionConstraints:
    """任务的执行约束：贯穿路由、重试、回退、团队分派（R2-P1-01）。

    - required_capabilities：必须全部具备，如 {"write"}、{"exec"}
    - forbidden_capabilities：必须一个都不具备，如审计员 {"write","exec"}
    - allowed_harnesses / allowed_trust_domains：为 None 表示不限制
    - allow_fallback：False 时失败即失败，不得回退到 default 执行器
    """
    required_capabilities: set = field(default_factory=set)
    forbidden_capabilities: set = field(default_factory=set)
    allowed_harnesses: set | None = None
    allowed_trust_domains: set | None = None
    allow_fallback: bool = True

    def conflicts(self) -> set:
        """同一能力同时被要求与被禁止（调用方必须视为配置错误）。"""
        return set(self.required_capabilities) & set(self.forbidden_capabilities)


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
    # —— V0.2.2：派生数据的敏感级与来源（R2-P0-01）与执行约束（R2-P1-01） ——
    sensitivity: str | None = None    # prompt 本身包含的最高数据级；None = public
    derived_from: list[str] = field(default_factory=list)    # 内容来源标签（依赖/审计/打回…）
    constraints: ExecutionConstraints | None = None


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
    # 产出内容的敏感级（= 输入上下文与 prompt 的较高级别；R2-P0-01）
    sensitivity: str | None = None
    # 来源标签：哪个执行器、从什么派生（审计/依赖/打回…），用于追溯
    derived_from: list[str] = field(default_factory=list)
