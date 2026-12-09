"""统一能力与权限策略（P1-01）。

历史缺陷：`core/team.py` 的 `harness_for()` 在"没有任何在职执行器满足能力要求"时，
仍然 `return names[0]` —— 需要写文件的任务被派给纯文本模型、需要实证的任务被派给
不能执行命令的执行器，然后靠审计打回来。更糟的是审计员本身：`_fix()` 找不到配置的
审计执行器时会在**任意**执行器里挑一个，于是"只读审计员"可能落到能写能跑的执行器上
（等于没有独立性）。`_meets()` 的负向约束（`exec: False` / `write: False`）也只用于
角色重绑，不用于全局回退。

本模块把"能做什么"与"至少需要什么"收敛成一份策略：

  - 能力集合：`read / write / exec / search / fetch / think`（由 adapter 类型 + ACP
    allow_kinds 推出，未知类型一律无能力 = fail-closed）。
  - 选择：先看角色候选，再按 role_fallback 指定的专职岗位，最后按"能力"全局找；
    **都找不到就抛 `CAPABILITY_UNAVAILABLE`，绝不硬派**。
  - 负向约束（只读角色）同样是一等公民：`readonly()` 的执行器不允许被选为需要写/执行的活，
    也不允许需要只读的角色落到能写能跑的执行器上。
"""
from __future__ import annotations

CAPABILITY_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"

# 角色 → 能力最低要求（True=必须具备；False=必须**不具备**）
DEFAULT_ROLE_REQ = {
    "code":     {"exec": True, "write": True},
    "text":     {},
    "office":   {"write": True},
    "research": {},
    "shell":    {"exec": True},
    "audit":    {"exec": False, "write": False},
}


class CapabilityError(Exception):
    """选择不出满足能力要求的执行器。调用方必须拒绝执行（不得降级硬派）。"""

    def __init__(self, message: str, *, code: str = CAPABILITY_UNAVAILABLE, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}

    def __str__(self) -> str:                    # 日志/接口里带上机器可读码
        return f"[{self.code}] {super().__str__()}"


def adapter_caps(adapter) -> set:
    """推导一个执行器的能力集合。未知类型 → 空集（fail-closed）。"""
    cfg = getattr(adapter, "cfg", None) or {}
    typ = cfg.get("type")
    if typ == "cli":
        # CLI 既能写文件也能跑命令（历史上 codex/workbuddy 都靠这一条判定）
        return {"read", "write", "exec"}
    if typ == "acp":
        kinds = set((cfg.get("permission") or {}).get("allow_kinds") or [])
        caps = set()
        if kinds & {"read", "search", "think", "fetch"}:
            caps.add("read")
        if "search" in kinds:
            caps.add("search")
        if kinds & {"edit", "write", "delete", "move", "append", "patch"}:
            caps.add("write")
        if "execute" in kinds:
            caps.add("exec")
        return caps
    if typ == "http_openai":
        return {"text"}
    return set()


class CapabilityPolicy:
    """在给定 adapter 集合上做能力判定与选择。"""

    def __init__(self, adapters: dict, role_requirements: dict | None = None,
                 role_fallback: dict | None = None, workers: dict | None = None):
        self.adapters = adapters
        self.reqs = {**DEFAULT_ROLE_REQ, **(role_requirements or {})}
        self.role_fallback = role_fallback or {}
        self.workers = {k: list(v or []) for k, v in (workers or {}).items()}
        self._caps = {n: adapter_caps(a) for n, a in adapters.items()}

    # ---------------- 判定 ----------------
    def caps(self, name: str) -> set:
        return set(self._caps.get(name, set()))

    def can_execute(self, name: str) -> bool:
        return "exec" in self._caps.get(name, set())

    def can_write(self, name: str) -> bool:
        return "write" in self._caps.get(name, set())

    def meets(self, name: str, need: dict) -> bool:
        """need 里 True=必须具备，False=必须不具备。"""
        caps = self._caps.get(name)
        if caps is None:                       # 不在职 = 不满足
            return False
        for key, required in (need or {}).items():
            has = key in caps
            if required is True and not has:
                return False
            if required is False and has:
                return False
        return True

    def requirement(self, role: str) -> dict:
        return dict(self.reqs.get(role) or {})

    def pick(self, candidates, need: dict) -> str | None:
        return next((n for n in candidates if n in self.adapters and self.meets(n, need)), None)

    def readonly(self) -> list:
        """只读执行器：不能写、不能跑命令（审计员候选）。"""
        return [n for n in self.adapters
                if not self.can_write(n) and not self.can_execute(n)]

    # ---------------- 选择 ----------------
    def select(self, role: str, needs_exec: bool = False, needs_write: bool = False,
               extra_need: dict | None = None) -> tuple[str, str]:
        """按角色 + **任务**能力要求选执行器，返回 (harness, reason)。

        要求来自两处，语义不同：
          - 任务要求（needs_exec / needs_write）：硬约束，必须满足
          - 角色负向要求（如 audit 的 exec:False / write:False）：硬约束，不得越权
          - 角色**正向**要求（如 code 的 exec:True）：只作为"按能力找替代"的判据
            （见 `meets` / `_meets`）。若当成硬约束，会让"只写不跑"的 code 任务被迫
            落到必须能执行命令的慢执行器上——这是既有产品行为，不能因为加固而改变。

        顺序：角色候选 → role_fallback 专职岗位 → 全量按能力。全部不满足 →
        `CapabilityError(CAPABILITY_UNAVAILABLE)`。
        """
        need: dict = {k: v for k, v in self.requirement(role).items() if v is False}
        if needs_exec:
            need["exec"] = True
        if needs_write:
            need["write"] = True
        if extra_need:
            need.update(extra_need)

        hit = self.pick(self.workers.get(role) or [], need)
        if hit:
            return hit, "role"

        for required, key in ((needs_write, "needs_write"), (needs_exec, "needs_exec")):
            alt = self.role_fallback.get(key)
            if required and alt and alt != role:
                hit = self.pick(self.workers.get(alt) or [], need)
                if hit:
                    return hit, f"role_fallback:{alt}"

        hit = next((n for n in self.adapters if self.meets(n, need)), None)
        if hit:
            return hit, "global"
        raise CapabilityError(
            f"没有满足能力要求的执行器（角色 {role}，要求 {need}；在职 "
            f"{sorted(self._caps)}）",
            detail={"role": role, "requirement": need, "available": sorted(self._caps)})
