"""统一 PlanValidator：计划 Schema / 数量 / ID / 依赖 / 环 / 能力字段（P1-03）。

历史缺陷：TeamRunner 只在 `_plan()` 里检查"subtasks 非空"，然后把模型给的 id / deps
原样交给调度；`_run_task()` 对未完成的前置最多**空等 900 秒**（`deadline = time.time()+900`）
才发现它永远不会完成。planner 与 team 各有一套校验（planner 有环检测，team 完全没有），
于是同一份坏计划在两条路径上表现不一致。

本模块是唯一校验入口，被 `core/planner.py` 与 `core/team.py` 共用：

  1. Schema：必须是 dict、`subtasks` 非空、每条是 dict、`prompt` 非空字符串
  2. 数量：≤ max_n（且不超过硬上限，防止配置写错）
  3. ID：唯一、严格格式（复用 `core.paths.validate_id`，含 Windows 保留名/父目录引用）
  4. 依赖：存在、非自依赖、无环（Kahn 拓扑排序）
  5. 能力字段：`needs_exec` / `needs_write` 必须是可解释的布尔（yes/no/true/false/是/否）
  6. 角色：给了 `known_roles` 时，角色必须在内（或 `*`）

校验失败统一抛 `PlanValidationError`，调用方必须在**启动任何 Worker 之前**拒绝。
"""
from __future__ import annotations

from core.paths import PathSecurityError, validate_id

PLAN_INVALID = "PLAN_INVALID"
MAX_SUBTASKS_HARD = 32


class PlanValidationError(Exception):
    code = PLAN_INVALID

    def __init__(self, message: str, *, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {}

    def __str__(self) -> str:
        return f"[{self.code}] {super().__str__()}"


def _bool_field(value, field: str, sid: str) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("yes", "y", "true", "1", "是", "必须"):
        return True
    if s in ("", "no", "n", "false", "0", "否", "不需要"):
        return False
    raise PlanValidationError(f"子任务 {sid} 的 {field}={value!r} 无法解释为布尔值",
                              detail={"subtask": sid, "field": field})


def _tid(raw, index: int) -> str:
    """模型给了 id 就严格校验；没给才由系统生成（系统生成的一定合法）。"""
    if raw is None or str(raw).strip() == "":
        return f"t{index + 1}"
    try:
        return validate_id(raw, field="子任务 id")
    except PathSecurityError as e:
        raise PlanValidationError(str(e), detail={"subtask": str(raw)}) from e


def validate_plan(data, *, max_n: int = 6, known_roles=None,
                  require_acceptance: bool = False, source: str = "plan") -> dict:
    """校验并归一化计划，返回 {"subtasks":[...], "acceptance":[...], "deliverable": str}。"""
    if not isinstance(data, dict):
        raise PlanValidationError(f"{source}: 计划必须是对象，实际 {type(data).__name__}")
    raw = data.get("subtasks")
    if not isinstance(raw, list) or not raw:
        raise PlanValidationError(f"{source}: subtasks 为空或不是数组")
    limit = max(1, min(int(max_n or 6), MAX_SUBTASKS_HARD))
    if len(raw) > limit:
        raise PlanValidationError(f"{source}: 子任务过多 {len(raw)} > {limit}")

    roles = {str(r) for r in (known_roles or [])}
    subs, seen = [], set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise PlanValidationError(f"{source}: 第 {i + 1} 条子任务不是对象")
        sid = _tid(item.get("id"), i)
        if sid in seen:
            raise PlanValidationError(f"{source}: 重复 id {sid}")
        seen.add(sid)
        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise PlanValidationError(f"{source}: 子任务 {sid} 的 prompt 为空",
                                      detail={"subtask": sid})
        role = str(item.get("role") or "*").strip() or "*"
        if roles and role not in roles and role != "*":
            raise PlanValidationError(f"{source}: 子任务 {sid} 的角色 {role!r} 不在可用角色里 "
                                      f"{sorted(roles)}", detail={"subtask": sid, "role": role})
        deps_raw = item.get("deps") or []
        if isinstance(deps_raw, str):
            deps_raw = [d for d in deps_raw.replace("，", ",").split(",") if d.strip()]
        if not isinstance(deps_raw, list):
            raise PlanValidationError(f"{source}: 子任务 {sid} 的 deps 不是数组")
        deps = []
        for d in deps_raw:
            try:
                deps.append(validate_id(d, field=f"子任务 {sid} 的依赖 id"))
            except PathSecurityError as e:
                raise PlanValidationError(str(e), detail={"subtask": sid}) from e
        subs.append({"id": sid, "role": role, "prompt": prompt.strip(), "deps": deps,
                     "needs_exec": _bool_field(item.get("needs_exec"), "needs_exec", sid),
                     "needs_write": _bool_field(item.get("needs_write"), "needs_write", sid),
                     "harness": item.get("harness") or None})

    # 依赖存在性 + 自依赖
    ids = [s["id"] for s in subs]
    for s in subs:
        for d in s["deps"]:
            if d == s["id"]:
                raise PlanValidationError(f"{source}: 子任务 {s['id']} 依赖自身")
            if d not in ids:
                raise PlanValidationError(
                    f"{source}: 子任务 {s['id']} 依赖不存在的 {d}",
                    detail={"subtask": s["id"], "missing": d})

    # 环检测（Kahn）
    indeg = {s["id"]: len(s["deps"]) for s in subs}
    queue = [k for k, n in indeg.items() if n == 0]
    seen_n = 0
    while queue:
        k = queue.pop()
        seen_n += 1
        for s in subs:
            if k in s["deps"]:
                indeg[s["id"]] -= 1
                if indeg[s["id"]] == 0:
                    queue.append(s["id"])
    if seen_n != len(subs):
        stuck = [k for k, v in indeg.items() if v > 0]
        raise PlanValidationError(f"{source}: 依赖存在环（涉及 {stuck}）", detail={"cycle": stuck})

    acceptance = [str(a).strip() for a in (data.get("acceptance") or []) if str(a).strip()]
    if require_acceptance and not acceptance:
        raise PlanValidationError(f"{source}: 缺少验收项（acceptance）")
    deliverable = data.get("deliverable")
    return {"subtasks": subs, "acceptance": acceptance,
            "deliverable": "" if deliverable is None else str(deliverable)}
