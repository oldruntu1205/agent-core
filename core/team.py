"""团队模式：指挥官拆解 → 按角色分派 → 独立审计 → 打回/交付

流程（与 config.yaml 的 team 段配套）:
    intake  业务目标进来
    plan    指挥官出 JSON：子任务(DAG) + 验收项 + 交付说明
    run     按 role 映射到具体 harness，依赖满足即并行
    audit   审计 harness 逐条核对验收项，必须给证据；有 fail/blocker 即 reject
    rework  reject 时只重派失败项，最多 max_rework 轮
    deliver 指挥官汇总成最终交付（含未达标项，不准编造）

与现有结构的关系：复用 Planner 的 DAG 校验思路、Orchestrator._run_one 的执行与记账、
Vault 的上下文/落盘；不引入新的执行层。
"""
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime

from core.models import ExecutionConstraints, Task, Result
from core.planner import fill
from core.archive import govern
from core.capability import CapabilityError, CapabilityPolicy, DEFAULT_ROLE_REQ
from core.context_policy import ContextPolicy, combine
from core import paths as pathsec
from core.plan_validator import PlanValidationError, validate_plan
from core.supervisor import ProcessSupervisor

log = logging.getLogger("team")

PLAN_PROMPT = """你是团队指挥官。把用户业务目标拆成 1~{max_n} 个可独立执行的子任务。

可用角色（每个角色背后绑定具体执行器）: {roles}

规则:
- 每个子任务自包含，一个人拿到就能做完
- **SUBTASK 的任务描述必须是一条可直接执行的中文指令**（对执行者说"做什么"），
  不能写成给用户看的标题或规格说明（如"…说明（≤40字）"这种）；否则执行者会把规格当产出交回来
- 有先后依赖的用 deps 填前置子任务 id；无依赖的会并行
- role 必须是上面列出的角色之一
- exec 表示这个子任务**是否必须跑命令来验证**（跑测试、构建、运行脚本、读文件核对）
  exec=yes = 需要执行能力（会被派给能跑命令的执行器）
  exec=no  = 只写不跑（会派给更快的执行器）
- write 表示这个子任务**是否必须落地文件**（写代码/文档/表格）
  write=yes = 需要写文件能力（纯文本执行器做不到）
  ⚠️ 一致性要求：如果 acceptance 里有任何一条需要**运行/跑测试/检查语法**才能确认，
     那么产生该产物的子任务必须标 exec=yes；否则会被派给不能执行命令的执行器，
     审计必然因为"拿不出运行证据"而打回。
- acceptance 写 3~6 条可逐项核对的验收项（别人拿产出能打勾/打叉，不要写"做好一点"这种）
  ⚠️ 每条 ACCEPT 必须是**产出的可核对属性**（如"正文不超过 40 字""文件含 add 函数"），
  **不能写成给审计员的指令**（不要出现"检查/核对/给出结论/验证是否"这类祈使句），
  否则审计会去执行这些指令、越审越长，最后打回自己
- 任务简单就只出 1 个子任务

**只输出下面这种「行式」格式**（不要 JSON、不要代码块、不要解释，每行一个字段）：

SUBTASK: <id> | <role> | <一句话任务描述> | deps=<无 或 t1,t2> | exec=<yes 或 no> | write=<yes 或 no>
ACCEPT: <验收项>
ACCEPT: <验收项>
DELIVER: <用户最终拿到的东西，一句话；是文本就写"一段 N 字正文"，是文件才写文件名>

DELIVER 硬规则：
- 描述的是**产物本身**，不是给审计员的任务清单
- 用户没要文件就不要擅自加"报告/清单/表格/自报行"这类附加结构
- 简单目标（写一句话、解释一个概念）：交付物就是那段正文

格式硬规则：
- SUBTASK 行必须按依赖顺序书写（先写的先执行）
- 字段之间只用 ` | ` 分隔；**任务描述里如果出现 `|`，请改写成「／」**
- 任务描述里禁止换行；一条写完就结束
- deps 没有依赖写 `deps=无`；exec/write 必须写 yes 或 no（不能省略）
- ACCEPT 写 3~6 行，每行一条可逐项核对的验收项
- DELIVER 只能出现一次
- 不要写表头、不要写序号、不要写"以上"之类的收尾

业务目标: {goal}"""

AUDIT_PROMPT = """你是独立审计员。

**你可以用只读工具核实**：读文件、列目录、搜索都可以（工作目录已给你）。
**你不能**：编辑文件、删除文件、运行命令、安装依赖。也不要"帮它补上"——缺什么就在 findings 里写缺什么。

核对要求：
- 产出里提到文件路径的，**打开文件核对**，evidence 引用你亲自读到的关键内容（函数签名、断言语句、行号等）
- **"测试通过/构建成功"这类结论，只认下面「流水线复核」里的退出码**；退出码非 0 或缺失，相关验收项必须 fail
- 只用产出自述、你无法独立核实的项，必须判 fail，并在 findings 说明"无法只读核实"
- 不要因为"看起来合理"就给 pass

业务目标: {goal}
验收项: {acceptance}
交付说明: {deliverable}

各子任务产出:
{parts}

流水线复核（系统实际执行，非模型自述）:
{verify}

**只输出下面这种「行式」格式**（不要 JSON、不要代码块、不要表头、不要多余解释，每行一个字段）：

VERDICT: pass 或 reject
CHECK: ok | <验收项原文> | <证据：你亲自读到的内容 / 复核退出码 / 产出原文>
CHECK: fail | <验收项原文> | <证据或"无法只读核实">
FINDING: <blocker|major|minor> | <问题> | <修法>

格式硬规则：
- 每个验收项**必须**恰好占一行 CHECK，顺序与验收项一致
- 字段之间只用 ` | ` 分隔；**证据里如果出现 `|`，请改写成「／」**，否则会被截断
- 证据里禁止使用换行；一条证据写不完就截断，不要续行
- 没有 findings 就不写 FINDING 行
- 第一行必须是 VERDICT（写在最后也行，但只能出现一次）

判定规则（严格执行）:
- 每个验收项都要出现在 checklist 里
- **拿不出第一手证据的项一律 fail**
- 任何一项 fail，或存在 blocker，verdict 就是 reject"""

DELIVER_PROMPT = """你是团队指挥官，现在向用户交付。

业务目标: {goal}
交付物: {deliverable}
子任务产出:
{parts}

审计结论:
{audit}

输出格式（严格遵守，不要加"交付说明"之类的大标题）：

1) **第一段直接给出交付物正文本身** —— 用户拿到就能用。不要写"我做了什么"、不要复述验收过程、
   不要用 `##` 标题、不要写"以下是……"这种前言。
2) 空一行，写一行 `---`
3) 之后最多 3 行：
   - `验收：<逐个通过/不通过，可用顿号分隔>`
   - `缺陷：<没有就写"无">`

审计有 fail 项时：正文照给（可以是半成品），并在缺陷行点明哪条没达标。不准包装、不准编造。"""


# 角色对能力的最低要求：换机器时用来"按能力找替代执行器"
# （实现已收敛到 core/capability.py，这里保留同名常量供外部引用）
DEFAULT_ROLE_REQ = DEFAULT_ROLE_REQ


class TeamError(Exception):
    pass


# 交付状态机（P1-05）：执行状态 / 质量验收状态 / 产物持久化状态**分开**记录，
# 只有三者都 ok 才是 DELIVERED，否则是 REVIEW_REQUIRED（允许带缺陷交付，但不算通过验收）
STATE_PLANNING = "planning"
STATE_RUNNING = "running"
STATE_VERIFYING = "verifying"
STATE_AUDITING = "auditing"
STATE_REWORK = "rework"
STATE_REVIEW_REQUIRED = "review_required"
STATE_DELIVERED = "delivered"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"

QUALITY_PENDING = "pending"       # 还没审
QUALITY_PASS = "pass"
QUALITY_REJECT = "reject"
QUALITY_NOT_RUN = "not_audited"   # 审计侧故障，未形成有效结论

ARTIFACT_NONE = "none"
ARTIFACT_OK = "ok"
ARTIFACT_FAILED = "failed"

# 外部验证状态（R2-P1-04 D2）：执行成功 ≠ 验证成功
V_NOT_REQUIRED = "not_required"
V_NOT_RUN = "not_run"
V_RUNNING = "running"
V_PASSED = "passed"
V_FAILED = "failed"
V_NO_TESTS = "no_tests"
V_TIMEOUT = "timeout"
V_CANCELLED = "cancelled"
V_ERROR = "error"
VERIFY_STATES = (V_NOT_REQUIRED, V_NOT_RUN, V_RUNNING, V_PASSED, V_FAILED,
                 V_NO_TESTS, V_TIMEOUT, V_CANCELLED, V_ERROR)


@dataclass
class TeamTask:
    id: str
    role: str
    prompt: str
    deps: list = field(default_factory=list)
    needs_exec: bool = False     # 子任务是否必须跑命令自验证（决定派给谁）
    needs_write: bool = False    # 子任务是否必须落地文件（纯文本执行器做不到）
    harness: str | None = None
    status: str = "pending"      # pending/running/done/failed/skipped/rework
    result: Result | None = None
    rounds: int = 0
    can_exec: bool = False       # 被派到的执行器是否真的有执行能力
    can_write: bool = False      # 被派到的执行器是否能写文件
    verify: list = field(default_factory=list)   # 流水线外部复核结果（系统执行，非模型自述）
    cost_history: list = field(default_factory=list)   # 被重做覆盖掉的历次花费（P2-02）
    last_error: str | None = None

    @property
    def cost_total(self) -> float:
        return round(sum(self.cost_history) + (self.result.cost if self.result else 0.0), 6)

    @property
    def verify_failed(self) -> bool:
        return any(not v.get("ok") for v in self.verify)

    def verify_state(self, required: bool | None = None) -> str:
        """**当前轮次**的验证状态（R2-P1-04 D2/D4）。

        `required`：外部（确定性闸门）判定"这次是否必须提供实证"。验收项要求实证时，
        即使任务本身没标 needs_exec、执行器也没有执行能力，也不能返回 NOT_REQUIRED ——
        否则就是 L1 指出的"全局要求实证 → NOT_REQUIRED 漏过闸门"。
        历史轮次的失败记录保留在 `self.verify` 里，但不参与当前判定。
        """
        need = (self.needs_exec or self.can_exec) if required is None else bool(required)
        if not need:
            return V_NOT_REQUIRED
        cur = [v for v in self.verify if int(v.get("round", 0)) == int(self.rounds)]
        if not cur:
            return V_NOT_RUN
        states = {v.get("state") for v in cur}
        for bad in (V_TIMEOUT, V_CANCELLED, V_ERROR, V_FAILED):
            if bad in states:
                return bad
        if V_NO_TESTS in states:
            return V_NO_TESTS
        if V_PASSED in states:
            return V_PASSED
        return V_NOT_RUN


@dataclass
class TeamRun:
    goal: str
    tasks: dict
    acceptance: list = field(default_factory=list)
    deliverable: str = ""
    audit: dict | None = None
    final: str = ""
    state: str = STATE_PLANNING   # 见 STATE_* 常量
    id: str = field(default_factory=lambda: Task(prompt="").id)
    cost: float = 0.0
    extra_cost: float = 0.0      # 规划/交付等"团队级"调用的花费（不计在某个子任务上）
    extra_cost_by: dict = field(default_factory=dict)   # {执行器: 团队级花费}
    deliverable_path: str = ""   # 交付物目录（deliverables/<run_id>/）
    created: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    # —— P1-05：三个独立状态 ——
    quality_state: str = QUALITY_PENDING      # pending/pass/reject/not_audited
    artifact_state: str = ARTIFACT_NONE       # none/ok/failed
    audit_history: list = field(default_factory=list)   # 每轮审计（含被覆盖的重做轮）
    delivery_blockers: list = field(default_factory=list)  # 确定性闸门记录的阻断原因
    audit_level: str = "internal"      # 审计材料的最高敏感级（R2-P0-01）
    gate_blockers: list = field(default_factory=list)   # 确定性闸门（每轮重算，不累积历史）

    @property
    def total_cost(self) -> float:
        c = sum(t.cost_total for t in self.tasks.values())
        auds = self.audit_history or ([self.audit] if self.audit else [])
        return round(c + sum(float((a or {}).get("cost") or 0.0) for a in auds)
                     + self.extra_cost, 6)

    def delivery_state(self) -> str:
        """由三个状态推出最终交付状态：任一项不达标都不是 DELIVERED。"""
        if self.state in (STATE_FAILED, STATE_CANCELLED):
            return self.state
        if self.quality_state != QUALITY_PASS or self.artifact_state == ARTIFACT_FAILED:
            return STATE_REVIEW_REQUIRED
        if self.delivery_blockers or self.gate_blockers:
            return STATE_REVIEW_REQUIRED
        return STATE_DELIVERED

    def all_blockers(self) -> list:
        """对外展示用的阻断项：持久性阻断 + 当前轮次重算出的确定性闸门。"""
        return list(self.delivery_blockers) + [b for b in self.gate_blockers
                                               if b not in self.delivery_blockers]

    def cost_by_role(self) -> dict:
        """按岗位拆成本（更适合回答"这周 code 岗花了多少"）"""
        rows: dict = {}
        for t in self.tasks.values():
            if t.cost_total:
                rows[t.role] = round(rows.get(t.role, 0.0) + t.cost_total, 6)
        for a in (self.audit_history or ([self.audit] if self.audit else [])):
            if a and a.get("cost"):
                rows["audit"] = round(rows.get("audit", 0.0) + a["cost"], 6)
        if self.extra_cost:
            rows["commander"] = round(rows.get("commander", 0.0) + self.extra_cost, 6)
        return rows

    def cost_by_harness(self) -> dict:
        """按执行器/岗位拆成本：子任务 + 各轮审计 + 规划与交付"""
        rows: dict = {}
        for t in self.tasks.values():
            if t.cost_total:
                key = t.harness or "-"
                rows[key] = round(rows.get(key, 0.0) + t.cost_total, 6)
        for a in (self.audit_history or ([self.audit] if self.audit else [])):
            if a and a.get("harness") and a.get("cost"):
                rows[a["harness"]] = round(rows.get(a["harness"], 0.0) + a["cost"], 6)
        for name, c in (self.extra_cost_by or {}).items():
            if c:
                rows[name] = round(rows.get(name, 0.0) + c, 6)
        return rows

    def to_markdown(self) -> str:
        icon = {"pending": "⏳", "running": "🔄", "done": "✅", "failed": "❌",
                "skipped": "⏭️", "rework": "♻️"}
        lines = [f"---\ntype: team_run\nteam_id: {self.id}\nstatus: {self.delivery_state()}\n"
                 f"quality_state: {self.quality_state}\nartifact_state: {self.artifact_state}\n"
                 f"created: {self.created}\nupdated: {datetime.now().isoformat(timespec='seconds')}\n---",
                 f"# 团队交付: {self.goal[:60]}", "",
                 f"**成本**: ¥{self.total_cost:.4f} · **交付物**: {self.deliverable or '-'} · "
                 f"**状态**: {self.delivery_state()}（质量 {self.quality_state} / 产物 {self.artifact_state}）", ""]
        blockers = self.all_blockers()
        if blockers:
            lines += ["## 未达标/阻断项（系统确定性判定）"] + [f"- ⛔ {b}" for b in blockers] + [""]
        lines += ["## 角色分工", "| 状态 | ID | 角色 | 执行器 | 需实证 | 需写文件 | 可执行 | 可写 | 轮次 | 子任务 |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for t in self.tasks.values():
            lines.append(f"| {icon.get(t.status, '?')} | {t.id} | {t.role} | {t.harness or '-'} | "
                         f"{'是' if t.needs_exec else '否'} | {'是' if t.needs_write else '否'} | "
                         f"{'是' if t.can_exec else '否'} | {'是' if t.can_write else '否'} | "
                         f"{t.rounds} | {t.prompt[:50].replace('|', '/')} |")
        if self.acceptance:
            lines += ["", "## 验收项"] + [f"- [ ] {a}" for a in self.acceptance]
        by_h = self.cost_by_harness()
        by_r = self.cost_by_role()
        if by_r:
            lines += ["", "## 成本（按岗位）", "| 岗位 | 花费 (CNY) |", "|---|---|"]
            for name, c in sorted(by_r.items(), key=lambda x: -x[1]):
                lines.append(f"| {name} | {c:.6f} |")
            lines.append(f"| **合计** | **{self.total_cost:.6f}** |")
        if by_h:
            lines += ["", "## 成本（按执行器）", "| 执行器 | 花费 (CNY) |", "|---|---|"]
            for name, c in sorted(by_h.items(), key=lambda x: -x[1]):
                lines.append(f"| {name} | {c:.6f} |")
            lines.append(f"| **合计** | **{self.total_cost:.6f}** |")
        verify_rows = _fmt_verify(self.tasks)
        if not verify_rows.startswith("（本次没有"):
            lines += ["", "## 流水线复核（系统实际执行）", verify_rows]
        if self.audit:
            a = self.audit
            lines += ["", f"## 审计结论: **{a.get('verdict', '?')}**（{a.get('harness', '-')}）", ""]
            for c in a.get("checklist") or []:
                mark = "✅" if c.get("status") == "pass" else "❌"
                lines.append(f"- {mark} {c.get('item', '')} — 证据: {c.get('evidence', '（无）')}")
            for f in a.get("findings") or []:
                lines.append(f"- ⚠️ [{f.get('severity')}] {f.get('problem')} → 修法: {f.get('fix')}")
        if self.final:
            lines += ["", "## 最终交付", self.final]
        return "\n".join(lines)


EXEC_HINTS = ("运行", "跑", "测试", "执行", "语法", "编译", "通过", "验证",
              "unittest", "pytest", "lint", "build", "test", "run ")
WRITE_HINTS = ("保存", "存到", "写入", "写到", "输出到", "生成文件", "落盘",
               ".md", ".docx", ".xlsx", ".pptx", ".csv", ".json", ".py", "文件")


def acceptance_needs_exec(acceptance: list) -> bool:
    """验收项里只要有一条需要"跑起来才能确认"，就必须派给能执行命令的执行器。
    这是确定性的兜底：不指望指挥官每次都把 needs_exec 标对。"""
    text = "\n".join(str(a) for a in acceptance).lower()
    return any(h in text for h in EXEC_HINTS)


def text_needs_write(*chunks) -> bool:
    """任务或验收项提到"保存/写入/某个文件扩展名"时，执行器必须能写文件。
    纯文本执行器（http 类）做不到，会让审计必然 fail。"""
    text = "\n".join(str(c) for c in chunks if c).lower()
    return any(h in text for h in WRITE_HINTS)


def detect_verify_cmds(workdir: str) -> list:
    """在产物目录里找可执行的复核命令。**命令由系统写死**，不接受模型生成的任意命令，
    避免"让模型自己声明验证命令"变成任意代码执行的后门。返回 argv 列表。"""
    import glob
    cmds = []
    if glob.glob(os.path.join(workdir, "test_*.py")) or glob.glob(os.path.join(workdir, "*_test.py")):
        cmds.append([sys.executable, "-m", "unittest", "discover", "-v"])
    pkg = os.path.join(workdir, "package.json")
    if os.path.isfile(pkg):
        try:
            with open(pkg, encoding="utf-8") as f:
                if ((json.load(f).get("scripts") or {}).get("test") or "").strip():
                    cmds.append(["npm", "test", "--silent"])
        except Exception:
            pass
    return cmds


def _extract_json(text: str) -> dict:
    """尽量把模型输出解析成 dict：标准 JSON → Python 字面量 → 轻量修复（裸键/单引号/尾逗号）。"""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise TeamError("模型没有输出 JSON")
    raw = m.group(0)

    def _literal(s):
        import ast
        return ast.literal_eval(s)

    def _repair(s):
        s = re.sub(r"```(?:json)?|```", "", s)
        s = re.sub(r"(?<![\"\w])([A-Za-z_][A-Za-z0-9_]*)\s*:", r'"\1":', s)   # 裸键 → 带引号
        s = s.replace("'", '"')                                              # 单引号 → 双引号
        s = re.sub(r",\s*([}\]])", r"\1", s)                                 # 尾逗号
        return json.loads(s)

    def _escape_inner(s):
        """修复字符串内部未转义的英文双引号（实测审计员输出中文引号常写成 "）"""
        out, in_str, esc = [], False, False
        n = len(s)
        for i, ch in enumerate(s):
            if esc:
                out.append(ch); esc = False; continue
            if ch == "\\":
                out.append(ch); esc = True; continue
            if ch == '"':
                if not in_str:
                    in_str = True; out.append(ch); continue
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                nxt = s[j] if j < n else ""
                if nxt in ",}]:":          # 后面是结构符号 → 这是字符串结束
                    in_str = False; out.append(ch); continue
                out.append('\\"'); continue     # 否则是内容里的引号 → 转义
            out.append(ch)
        return "".join(out)

    last = None
    for loader in (json.loads, _literal, _repair,
                   lambda t: json.loads(_escape_inner(t))):
        try:
            data = loader(raw)
            if isinstance(data, dict):
                return data
        except Exception as e:
            last = e
    log.warning("JSON 解析失败，原始输出前 400 字：%r", raw[:400])
    raise TeamError(f"JSON 解析失败: {last}")


_AUDIT_LINE_RE = re.compile(r"(?i)^\s*[-*>•#\s]*(VERDICT|CHECK|FINDING)\s*[:：]\s*(.+?)\s*$")


_PLAN_LINE_RE = re.compile(r"(?i)^\s*[-*>•#\s]*(SUBTASK|ACCEPT|DELIVER)\s*[:：]\s*(.+?)\s*$")


_IMPERATIVE_RE = re.compile(
    r"(逐条|检查|核对|核实|验证|给出|列出|说明是否|确认是否|判断是否|统计|清点|重算|报告一下)")
_PROPERTY_MAX = 60


def sanitize_acceptance(items: list) -> list:
    """验收项必须是"产出的可核对属性"，不能是"给审计员的指令"。

    实测：规划常写"逐条列出核对结果/给出两个数值"这类祈使句，
    审计会真的去执行它们，越审越长，最后打回自己。这里做确定性清洗：
      ① 去掉明显是指令的项（含祈使动词）
      ② 单项过长（>60 字）截断到 60 字
      ③ 最多保留 5 条
    清洗后若少于 2 条，退回原列表（宁可不完美，也不要没有验收标准）。
    """
    kept = []
    for it in items or []:
        t = str(it).strip()
        if not t:
            continue
        if _IMPERATIVE_RE.search(t):
            continue
        if len(t) > _PROPERTY_MAX:
            t = t[:_PROPERTY_MAX]
        if t not in kept:
            kept.append(t)
    if len(kept) < 2:
        return [str(x).strip() for x in (items or [])][:5]
    return kept[:5]


def _parse_plan_lines(text: str) -> dict:
    """解析"行式"规划输出。

    SUBTASK: t1 | code | 写 calc.py | deps=无 | exec=yes | write=yes
    ACCEPT: 产出文件存在
    DELIVER: 可运行的 calc.py
    """
    subs, acc, deliverable = [], [], ""
    for raw in (text or "").splitlines():
        m = _PLAN_LINE_RE.match(raw)
        if not m:
            continue
        kind, rest = m.group(1).upper(), m.group(2)
        if kind == "ACCEPT":
            acc.append(rest.strip())
            continue
        if kind == "DELIVER":
            deliverable = rest.strip()
            continue
        parts = [p.strip() for p in rest.split("|")]
        if len(parts) < 3:
            continue
        sid, role, prompt = parts[0], parts[1], parts[2]
        flags = {}
        for extra in parts[3:]:
            if "=" in extra:
                k, v = extra.split("=", 1)
                flags[k.strip().lower()] = v.strip().lower()
        deps_raw = flags.get("deps", "无")
        deps = [] if deps_raw in ("", "无", "none", "-", "[]") else \
            [d.strip() for d in re.split(r"[,，/、]", deps_raw) if d.strip()]
        subs.append({"id": sid, "role": role or "*", "prompt": prompt, "deps": deps,
                     "needs_exec": flags.get("exec", "no").startswith(("y", "true", "是")),
                     "needs_write": flags.get("write", "no").startswith(("y", "true", "是"))})
    if not subs:
        raise TeamError("规划输出里没有 SUBTASK 行")
    return {"subtasks": subs, "acceptance": acc, "deliverable": deliverable}


def parse_plan(text: str) -> dict:
    """优先 JSON（兼容旧输出/测试），失败则按行式解析。"""
    t = text or ""
    if "{" in t:
        try:
            return _extract_json(t)
        except Exception:
            pass
    return _parse_plan_lines(t)


def _parse_audit_lines(text: str) -> dict:
    """解析"行式"审计输出。比 JSON 稳：模型不会因为引号/换行把结构弄坏。

    支持:
      VERDICT: pass|reject
      CHECK: ok|fail | <验收项> | <证据>
      FINDING: <severity> | <问题> | <修法>
    """
    verdict, ck, fd = None, [], []
    for raw in (text or "").splitlines():
        m = _AUDIT_LINE_RE.match(raw)
        if not m:
            continue
        kind, rest = m.group(1).upper(), m.group(2)
        parts = [p.strip() for p in rest.split("|")]
        if kind == "VERDICT":
            v = (parts[0] or "").strip().lower()
            verdict = "pass" if v.startswith(("pass", "通过", "ok", "approve")) else "reject"
        elif kind == "CHECK":
            status = (parts[0] or "").strip().lower()
            ok = status.startswith(("ok", "pass", "通过", "yes", "true"))
            ck.append({"item": parts[1] if len(parts) > 1 else "",
                       "status": "pass" if ok else "fail",
                       "evidence": " | ".join(parts[2:]).strip() if len(parts) > 2 else ""})
        else:
            fd.append({"severity": (parts[0] or "major").strip().lower(),
                       "problem": parts[1] if len(parts) > 1 else "",
                       "fix": " | ".join(parts[2:]).strip() if len(parts) > 2 else ""})
    if verdict is None:
        if not (ck or fd):
            raise TeamError("审计输出里既没有 JSON 也没有 VERDICT/CHECK 行")
        verdict = "reject" if (fd or any(c["status"] == "fail" for c in ck)) else "pass"
    return {"verdict": verdict, "checklist": ck, "findings": fd}


def parse_audit(text: str) -> dict:
    """优先 JSON（兼容旧输出/测试），失败则按行式解析。"""
    t = text or ""
    if "{" in t:
        try:
            return _extract_json(t)
        except Exception:
            pass
    return _parse_audit_lines(t)


def _render_verify(tasks: dict, limit: int = 700, policy=None,
                   consumer=None) -> tuple[str, str]:
    """渲染复核结果，返回 (文本, **保留内容的最高级**)。

    L1 提出的"混合等级"风险：如果只按"过滤前的最高级"给整段定级，私有段被脱敏、
    内部段仍保留时，整体会被算成 private → 对"只允许 internal"的消费者整段被丢；
    反过来若按 public 算，保留的 internal 段就会被非法发出去。
    所以逐段记录等级，用 `effective_level()` 计算**实际留下的内容**的等级。
    """
    rows, chunks = [], []
    for t in tasks.values():
        fallback_level = policy.classify_result(t.result) if (policy is not None and t.result) else "internal"
        for v in t.verify:
            state = "通过" if v.get("ok") else "失败"
            tail = (v.get("tail") or "")[-limit:]
            # 逐条用**记录时固化的等级**；缺失/非法 → secret（保守，不能按当前结果重定级）
            level = v.get("level") or "secret"
            if policy is not None:
                tail = policy.filter_text(tail, level, consumer, f"复核输出 {t.id}", derived=True)
                chunks.append((tail, level))
            else:
                level = fallback_level
            counts = ""
            if v.get("tests_run") is not None:
                counts = f" tests={v.get('tests_run')} failed={v.get('tests_failed')}"
            rows.append(f"- [{t.id}] `{v.get('cmd')}` → exit={v.get('exit')}（{state}）"
                        f"{v.get('seconds')}s{counts}\n  输出尾部:\n{tail}")
    text = "\n".join(rows) if rows else \
        "（本次没有触发外部复核：未检测到测试文件，或该任务不需要自验证）"
    level_out = policy.effective_level(chunks, consumer) if policy is not None else "internal"
    return text, level_out


def _fmt_verify(tasks: dict, limit: int = 700, policy=None, consumer=None) -> str:
    return _render_verify(tasks, limit=limit, policy=policy, consumer=consumer)[0]


def _render_parts(tasks: dict, limit: int = 3000, policy=None,
                  consumer=None) -> tuple[str, str]:
    """渲染各任务产出，返回 (文本, 保留内容的最高级)（理由同 `_render_verify`）。"""
    out, chunks = [], []
    for t in tasks.values():
        body = (t.result.output if t.result and t.result.ok else
                (t.result.error if t.result else "未执行")) or ""
        body = body[:limit]
        level = "internal"
        if policy is not None:
            level = policy.classify_result(t.result) if t.result else "internal"
            body = policy.filter_text(body, level, consumer, f"子任务 {t.id} 产出", derived=True)
            chunks.append((body, level))
        out.append(f"### {t.id}（角色 {t.role} / {t.harness or '-'} / {t.status}）\n{t.prompt}\n\n产出:\n{body}")
    text = "\n\n".join(out)
    level_out = policy.effective_level(chunks, consumer) if policy is not None else "internal"
    return text, level_out


def _fmt_parts(tasks: dict, limit: int = 3000, policy=None, consumer=None) -> str:
    """兼容旧调用：只要文本。需要定级请用 `_render_parts`。"""
    return _render_parts(tasks, limit=limit, policy=policy, consumer=consumer)[0]


def _norm_text(s) -> str:
    """归一化：去掉空白与标点（含全角引号/括号），只留字母数字与汉字，转小写"""
    return re.sub(r"[\s\W_]+", "", str(s or "").lower(), flags=re.UNICODE)


def _similar(a: str, b: str, thresh: float = 0.6) -> bool:
    """字符二元组重合度，用于判断"同一句话被改写了措辞" """
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= thresh


class TeamRunner:
    def __init__(self, orch, team_cfg: dict, max_parallel: int = 3):
        self.o = orch
        self.cfg = team_cfg or {}
        self.commander = self.cfg.get("commander")
        self.auditor = self.cfg.get("auditor")
        # 必须拷贝：下面会按本机可用性改写列表，不能污染调用方的配置对象
        self.workers = {k: list(v or []) for k, v in (self.cfg.get("workers") or {}).items()}
        self.max_n = int(self.cfg.get("max_subtasks", 6))
        self.max_rework = int((self.cfg.get("audit") or {}).get("max_rework", 1))
        self.sem = asyncio.Semaphore(max_parallel)
        self.policy = getattr(orch, "policy", None) or ContextPolicy()
        self.supervisor = getattr(orch, "supervisor", None) or ProcessSupervisor()
        self.verify_timeout = float((self.cfg.get("audit") or {}).get("verify_timeout", 180))
        self.caps = CapabilityPolicy(
            orch.adapters,
            role_requirements=self.cfg.get("role_requirements") or {},
            role_fallback=self.cfg.get("role_fallback") or {},
            workers=self.workers)
        # —— 跨机器自愈：配置里写了但本机没有的执行器，按能力找替代 ——
        self.rebound: dict = {}
        for role, names in list(self.workers.items()):
            avail = [n for n in (names or []) if n in orch.adapters]
            if avail:
                self.workers[role] = avail
                continue
            req = self.caps.requirement(role)
            cand = [n for n in orch.adapters if self.caps.meets(n, req)]
            self.workers[role] = cand[:2]
            if cand:
                self.rebound[role] = {"from": list(names or []), "to": cand[:2]}
                log.warning("角色 %s 配置的执行器 %s 本机不可用 → 按能力改用 %s",
                            role, names, cand[:2])
            else:
                log.error("角色 %s 没有任何满足能力要求的执行器（要求 %s）", role, req)
        self.caps.workers = self.workers

        def _fix(slot, who, *, readonly_required: bool):
            if who in orch.adapters:
                return who
            # 回退也必须守住负向约束：审计员只能是"不能写、不能跑命令"的执行器，
            # 否则等于吊销了审计独立性（P0-02 验收：审计员只读权限不可通过回退绕过）
            if readonly_required:
                cand = self.caps.readonly()
                if not cand:
                    raise CapabilityError(
                        f"team.{slot}={who} 本机不可用，且没有任何只读执行器可替代"
                        f"（候选 {sorted(orch.adapters)}）")
            else:
                cand = self.caps.readonly() or list(orch.adapters)
            if not cand:
                raise TeamError(f"team.{slot} 未配置，且没有任何可用执行器")
            log.warning("team.%s=%s 本机不可用 → 改用 %s（只读要求=%s）",
                        slot, who, cand[0], readonly_required)
            self.rebound[slot] = {"from": [who], "to": [cand[0]], "readonly_required": readonly_required}
            return cand[0]

        if not self.commander or not self.auditor:
            raise TeamError("team.commander / team.auditor 未配置")
        self.commander = _fix("commander", self.commander, readonly_required=False)
        self.auditor = _fix("auditor", self.auditor, readonly_required=True)
        if self.caps.can_execute(self.auditor) or self.caps.can_write(self.auditor):
            msg = (f"team.auditor={self.auditor} 具备写/执行能力：审计员能改文件/跑命令，"
                   f"可能在审计阶段替工人重做（实测过）")
            # 企业模式：不是"记个告警继续跑"——审计独立性是硬门槛（R2-P1-01 B3）
            if self.policy.mode == "enterprise":
                raise CapabilityError(
                    msg + "；企业模式要求审计员只读，请改配置后再启动",
                    detail={"auditor": self.auditor, "caps": sorted(self.caps.caps(self.auditor))})
            log.warning(msg + "；建议换成只读执行器")

    # ---------- 角色 → 执行器 ----------
    @staticmethod
    def can_execute(adapter) -> bool:
        """该执行器能否跑命令（兼容旧调用点；判定逻辑统一在 core/capability.py）。"""
        from core.capability import adapter_caps
        return "exec" in adapter_caps(adapter)

    @staticmethod
    def can_write(adapter) -> bool:
        """该执行器能否落地文件（兼容旧调用点）。"""
        from core.capability import adapter_caps
        return "write" in adapter_caps(adapter)

    def _meets(self, name: str, req: dict) -> bool:
        return self.caps.meets(name, req)

    def _role_names(self, role: str) -> list:
        return [n for n in (self.workers.get(role) or []) if n in self.o.adapters]

    def harness_for(self, role: str, needs_exec: bool = False, needs_write: bool = False) -> str:
        """按角色 + 能力要求取执行器；**选不出来就抛 CAPABILITY_UNAVAILABLE**，不硬派。

        历史实现最后一步会 `return names[0]`：需要写文件的任务被派给纯文本模型、
        需要实证的任务被派给不能执行的执行器，然后靠审计打回（P1-01）。
        """
        hit, reason = self.caps.select(role, needs_exec=needs_exec, needs_write=needs_write)
        if reason != "role":
            log.warning("角色 %s 不满足能力要求（执行=%s 写文件=%s），按 %s 改派到 %s",
                        role, needs_exec, needs_write, reason, hit)
        return hit

    def roles_menu(self) -> str:
        hints = self.cfg.get("role_hints") or {}
        rows = []
        for r, names in self.workers.items():
            tags = f"{','.join(names)}"
            hint = hints.get(r)
            rows.append(f"{r}(执行器 {tags})：{hint}" if hint else f"{r}(执行器 {tags})")
        return "；".join(rows)

    # ---------- 单步执行 ----------
    async def _call(self, harness: str, prompt: str, purpose: str,
                    sensitivity: str = "public", derived_from: list | None = None,
                    constraints=None) -> Result:
        """团队级调用统一入口：把内容等级/来源/约束一起交给编排层做安全出口检查。"""
        task = Task(prompt=prompt, harness=harness, purpose=purpose,
                    sensitivity=sensitivity, derived_from=list(derived_from or []),
                    constraints=constraints)
        async with self.sem:
            return await self.o._run_one(task)

    def _audit_level(self, run: TeamRun) -> str:
        """审计报告可能引用私有文件/内部结果/测试日志 → 取所有产出的最高级别。"""
        from core.context_policy import combine
        return combine("internal",
                       *(self.policy.classify_result(t.result)
                         for t in run.tasks.values() if t.result))

    def _constraints_for(self, t: TeamTask):
        """把角色负向约束 + 任务能力要求固化成 ExecutionConstraints（R2-P1-01）。"""
        req = self.caps.requirement(t.role)
        required = {k for k, v in req.items() if v is True}
        forbidden = {k for k, v in req.items() if v is False}
        if t.needs_exec:
            required.add("exec")
        if t.needs_write:
            required.add("write")
        return ExecutionConstraints(required_capabilities=required,
                                    forbidden_capabilities=forbidden,
                                    allow_fallback=True)

    async def _plan(self, goal: str) -> tuple[dict, float]:
        q = fill(PLAN_PROMPT, max_n=self.max_n, roles=self.roles_menu(), goal=goal)
        spent = 0.0
        for attempt in range(2):
            r = await self._call(self.commander, q, "team_plan")
            spent += r.cost
            if not r.ok:
                log.warning("指挥官规划失败: %s", r.error)
                continue
            try:
                data = parse_plan(r.output)       # JSON 或行式，两种都认
                data["acceptance"] = sanitize_acceptance(data.get("acceptance") or [])
                # 统一校验（P1-03）：非法 DAG / 非法 ID / 未知角色 / 越界依赖，在启动任何
                # Worker 之前就拒绝；历史实现要等 _run_task 空等 900 秒才发现前置永远不就绪
                return validate_plan(data, max_n=self.max_n, known_roles=set(self.workers),
                                     source="team"), spent
            except (TeamError, PlanValidationError, CapabilityError) as e:
                log.warning("计划无效（第 %d 次）: %s", attempt + 1, e)
                q += ("\n\n上次输出无效（%s）。严格按行式格式重出：\n"
          "SUBTASK: id | role | 任务描述 | deps=无 | exec=yes|no | write=yes|no\n"
          "ACCEPT: 验收项\n"
          "DELIVER: 交付物" % e)
        raise TeamError("指挥官两次都没给出可用计划")

    def _workdir_of(self, harness: str) -> str:
        cfg = getattr(self.o.adapters[harness], "cfg", {}) or {}
        return os.path.expanduser(cfg.get("workdir") or "~")

    @staticmethod
    def _verify_env() -> dict:
        """隔离环境：只保留运行测试必需的环境变量，**剔除一切密钥类变量**。

        这不是 OS 沙箱（边界见 docs/v0.2.1-hardening）：模型的代码仍以当前用户身份运行；
        这里保证的是"复核进程拿不到 API key/token，也不会被父进程的代理/凭据配置影响"。
        """
        keep = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP",
                "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "COMSPEC", "OS",
                "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL"}
        env = {k: v for k, v in os.environ.items() if k.upper() in keep}
        env.update({"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1"})
        return env

    @staticmethod
    def _parse_test_counts(text: str) -> tuple[int | None, int | None]:
        """从 unittest/pytest 输出里取"实际跑了多少条、失败/错误多少条"（与退出码分开记录）。"""
        ran = failures = None
        m = re.search(r"Ran\s+(\d+)\s+tests?", text or "", re.I)
        if m:
            ran = int(m.group(1))
        m = re.search(r"FAILED\s*\(([^)]*)\)", text or "")
        if m:
            failures = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", m.group(1)))
        else:
            m = re.search(r"(\d+)\s+failed", text or "")
            if m:
                failures = int(m.group(1))
        return ran, failures

    @staticmethod
    def _parse_report(text: str):
        """从**全部**测试报告段解析 (执行数, 失败数)；认不出来返回 (None, None)。

        必须扫描所有匹配（多段 cargo / 多行摘要），任一段出现失败就取到失败数；
        零数量必须解析成 0（"0 passing" 不能被当成"有报告"就通过）。
        """
        t = text or ""
        ran_vals, failed_vals = [], []

        def _collect(pattern, target):
            for m in re.finditer(pattern, t, re.I):
                try:
                    target.append(int(m.group(1)))
                except (TypeError, ValueError):
                    continue

        _collect(r"Ran\s+(\d+)\s+tests?", ran_vals)
        _collect(r"(\d+)\s+passed", ran_vals)
        _collect(r"(\d+)\s+passing", ran_vals)
        _collect(r"Tests:\s*(\d+)\s+total", ran_vals)
        # unittest 的 FAILED (failures=1, errors=0)
        for m in re.finditer(r"FAILED\s*\(([^)]*)\)", t):
            for v in re.findall(r"(?:failures|errors)=(\d+)", m.group(1)):
                failed_vals.append(int(v))
        _collect(r"(\d+)\s+failed", failed_vals)
        _collect(r"(\d+)\s+failing", failed_vals)
        # pytest 的 "1 error in 0.1s"（与 failed 并列统计，不能漏）
        _collect(r"(\d+)\s+errors?\b", failed_vals)
        # cargo：可能有多段（每个测试二进制一段）
        for m in re.finditer(r"test result:\s*\w+\.\s*(\d+)\s+passed;\s*(\d+)\s+failed", t, re.I):
            ran_vals.append(int(m.group(1)))
            failed_vals.append(int(m.group(2)))
        ran = max(ran_vals) if ran_vals else None
        failed = max(failed_vals) if failed_vals else None
        return ran, failed

    @staticmethod
    def _classify_verify(rec, text: str, ran, failed) -> str:
        """把一次复核结果映射为验证状态（纯函数，便于单测）。

        R2-P1-04 加严（L1 第三/四轮反例）：
        - 退出码缺失（None）→ ERROR；
        - **失败证据优先且取最大值**：文本里出现任何失败的迹象都判 FAILED，
          即使调用方传入的 failed=0、退出码=0；
        - 零测试（含 exit=5、mocha "0 passing"、jest "Tests: 0 total"）→ NO_TESTS；
        - 无法解析执行数量 → NO_TESTS。
        """
        if getattr(rec, "timed_out", False):
            return V_TIMEOUT
        code = getattr(rec, "exit", None)
        if code is None:
            return V_ERROR
        parsed_ran, parsed_failed = TeamRunner._parse_report(text)
        if parsed_ran is not None:
            ran = parsed_ran if ran is None else max(ran, parsed_ran)
        if parsed_failed is not None:
            failed = parsed_failed if failed is None else max(failed, parsed_failed)
        if failed and failed > 0:
            return V_FAILED
        if ran == 0:
            return V_NO_TESTS
        if ran is None:
            return V_NO_TESTS
        return V_PASSED if code == 0 else V_FAILED

    async def _verify(self, t: TeamTask, timeout: float | None = None) -> None:
        """外部复核：系统自己执行检测到的测试命令，拿真实退出码 + 用例数量 + 报告尾部。

        - 命令来自 `detect_verify_cmds()`（写死候选），不接受模型生成的任意命令
        - 环境变量白名单化（剔除密钥），并交给 ProcessSupervisor 执行（结束/超时都回收进程树）
        """
        timeout = self.verify_timeout if timeout is None else timeout
        wd = self._workdir_of(t.harness)
        for cmd in detect_verify_cmds(wd):
            rec = await self.supervisor.run(cmd, cwd=wd, timeout=timeout, merge_stderr=True,
                                            env=self._verify_env(), label=f"verify:{t.id}")
            text = rec.out.decode("utf-8", "replace") if rec.out else rec.err_text()
            ran, failed = self._parse_report(text)
            state = self._classify_verify(rec, text, ran, failed)
            # 每条复核记录**固化当轮的产出等级**：重做后当前结果可能变成 public，
            # 但上一轮的私有日志仍必须按 private 过滤（L1 第三轮反例）
            src_level = (self.policy.classify_result(t.result) if t.result else "secret")
            entry = {"cmd": " ".join(cmd), "exit": rec.exit, "ok": state == V_PASSED,
                     "state": state, "round": t.rounds, "level": src_level,
                     "seconds": rec.seconds, "tests_run": ran, "tests_failed": failed,
                     "timed_out": rec.timed_out, "tree_reaped": rec.tree_reaped,
                     "tail": text[-1200:]}
            if rec.timed_out:
                entry["tail"] = f"超时 {timeout}s（进程树已回收: {rec.tree_reaped}）"
            t.verify.append(entry)
            log.info("[%s/%s] 外部复核 `%s` → exit=%s tests=%s failed=%s state=%s",
                     getattr(self, "_rid", "-"), t.id, entry["cmd"], entry["exit"],
                     ran, failed, state)

    async def _run_task(self, t: TeamTask, run: TeamRun, feedback: str = "") -> None:
        # 依赖必须"等"而不是"跳过"：并行派发时前置往往还在跑（实测 t2 被直接跳过）
        deadline = time.time() + 900
        for d in t.deps:
            dep = run.tasks.get(d)
            while dep is not None and dep.status in ("pending", "running") and time.time() < deadline:
                await asyncio.sleep(0.2)
                dep = run.tasks.get(d)
            if dep is not None and dep.status != "done":
                t.status = "skipped"
                t.last_error = f"前置 {d} 未成功（{dep.status}）"
                log.info("[%s/%s] 前置 %s 未成功（%s），跳过", run.id, t.id, d, dep.status)
                return
        prompt = t.prompt
        sensitivity = "public"
        derived = []
        if feedback:
            audit_level = run.audit_level or "internal"
            fb_text = self.policy.filter_text(feedback, audit_level, t.harness,
                                              "审计打回意见", derived=True)
            prompt += "\n\n## 审计打回意见（必须逐条处理）\n" + fb_text
            # 过滤后再定级：被替换成 REDACTED 的部分不再抬高等级（R2-P0-01）
            sensitivity = self.policy.effective_level(
                [(fb_text, audit_level)], t.harness)
            derived.append(f"audit-feedback:{audit_level}")
        constraints = self._constraints_for(t)
        async with self.sem:
            t.status = "running"
            log.info("[%s/%s] ▶ %s (%s)", run.id, t.id, t.harness, t.role)
            if t.result:                        # 重做：上一轮花费不能因为覆盖而消失（P2-02）
                t.cost_history.append(t.result.cost)
            t.result = await self.o._run_one(
                Task(prompt=prompt, harness=t.harness, purpose="team_work",
                     sensitivity=sensitivity, derived_from=derived, constraints=constraints))
            t.status = "done" if t.result.ok else "failed"
            t.last_error = t.result.error
        # 需要自验证的任务：由流水线亲自跑测试，把退出码作为审计证据
        if t.status == "done" and (t.needs_exec or t.can_exec):
            run.state = STATE_VERIFYING
            await self._verify(t)

    def _missing_acceptance(self, run: TeamRun, data: dict) -> list:
        """检查审计是否逐条覆盖了验收项。
        容错：归一化标点/引号后比较，再用字符二元组重合度兜住"改写措辞"的情况，
        避免因为全角引号或同义改写而误判漏检（实测误报过一次）。"""
        items = [str(c.get("item") or "") for c in (data.get("checklist") or [])]
        norm_items = [_norm_text(i) for i in items]
        missing = []
        for a in run.acceptance:
            na = _norm_text(a)
            hit = any(na and (na in ni or _similar(na, ni)) for ni in norm_items)
            if not hit:
                missing.append(a)
        return missing

    def _deterministic_gate(self, run: TeamRun) -> list:
        """系统自己掌握的事实：必要任务失败/跳过、验证失败、零测试、无证据。

        这些结论不来自模型，因此**AI 审计员给出 pass 也不能覆盖**（P1-04）。
        历史实现会跳过 `status != done` 的任务 —— 那等于"失败的必要任务不阻断交付"，
        R2-P1-04 已改为：未完成/被跳过的任务一律阻断。
        """
        problems = []
        needs_exec_any = acceptance_needs_exec(run.acceptance)
        for t in run.tasks.values():
            if t.status != "done":
                detail = t.last_error or "无错误信息"
                problems.append(f"{t.id} 未完成（status={t.status}）：{detail}")
                continue
            if t.needs_exec and not t.can_exec:
                problems.append(f"{t.id} 声明需要执行能力，但执行器 {t.harness} 不能执行命令")
                continue
            if t.needs_exec or needs_exec_any:
                # 验收要求实证时，**即使任务漏标 needs_exec / 执行器无 exec 能力**，
                # 也必须按"需要证据"判定（L1 反例：NOT_REQUIRED 漏过闸门）
                state = t.verify_state(required=True)
                if state == V_NOT_RUN:
                    problems.append(f"{t.id} 需要实证，但**当前轮次**没有任何复核证据")
                elif state == V_NOT_REQUIRED:
                    problems.append(
                        f"{t.id} 验收要求实证，但任务既无执行能力也无复核证据"
                        f"（执行器 {t.harness}）")
                elif state == V_NO_TESTS:
                    problems.append(f"{t.id} 复核退出码为 0，但实际执行了 0 条测试"
                                    f"（NO_TESTS 不能冒充测试通过）")
                elif state == V_TIMEOUT:
                    problems.append(f"{t.id} 复核超时（TIMEOUT）")
                elif state == V_ERROR:
                    problems.append(f"{t.id} 复核执行出错（ERROR）")
                elif state == V_CANCELLED:
                    problems.append(f"{t.id} 复核被取消（CANCELLED）")
                elif state == V_FAILED:
                    bad = [v for v in t.verify
                           if int(v.get("round", 0)) == int(t.rounds) and v.get("state") == V_FAILED]
                    first = bad[0] if bad else {}
                    problems.append(
                        f"{t.id} 外部复核失败：`{first.get('cmd')}` exit={first.get('exit')} "
                        f"(tests_run={first.get('tests_run')}, failed={first.get('tests_failed')})")
        return problems

    async def _audit(self, run: TeamRun) -> dict:
        material_level = self._audit_level(run)
        parts, parts_level = _render_parts(run.tasks, policy=self.policy, consumer=self.auditor)
        verify_txt, verify_level = _render_verify(run.tasks, policy=self.policy,
                                                  consumer=self.auditor)
        q = fill(AUDIT_PROMPT, goal=run.goal, acceptance="\n".join(f"- {a}" for a in run.acceptance),
                 parts=parts, deliverable=run.deliverable, verify=verify_txt)
        # 过滤**之后**重新定级：`_render_*` 返回的是"实际保留内容"的最高级，
        # 混合等级（私有被脱敏、内部保留）不会被算成 public（L1 混合等级风险）
        audit_sensitivity = combine(parts_level, verify_level)
        cost, last_err, seen_level = 0.0, None, "public"
        # 审计自身失败（执行失败 / 输出不可解析）不等于任务不合格：
        # 先重试一次审计；仍不行就记 blocker 并如实交付，不拿 worker 顶罪
        for _ in range(2):
            r = await self._call(self.auditor, q, "team_audit",
                                 sensitivity=audit_sensitivity,
                                 derived_from=[f"task-outputs:{material_level}"])
            cost += r.cost
            # 失败调用也可能带着审计自身的私有上下文（其 Result.context_level 由编排层记录），
            # 必须累计，成功/失败分支统一使用（L1 第四轮反例）
            seen_level = combine(seen_level, r.context_level or "public")
            if not r.ok:
                last_err = r.error
                continue
            try:
                data = parse_audit(r.output)      # JSON 或行式，两种都认
                # 模型自己写的 level 一律丢弃：等级只能由**可信代码**（材料产出）决定
                data.pop("level", None)
            except TeamError as e:
                last_err = e
                q += ("\n\n上次输出无法解析（%s）。请严格按行式格式重新输出：\n"
                      "VERDICT: pass 或 reject\n"
                      "CHECK: ok 或 fail | 验收项原文 | 证据\n"
                      "FINDING: severity | 问题 | 修法" % e)
                continue
            # 一致性闸门：任何验收项 fail / 有 blocker·major → verdict 必须是 reject
            fails = [c for c in (data.get("checklist") or []) if c.get("status") != "pass"]
            bad = [f for f in (data.get("findings") or [])
                   if str(f.get("severity", "")).lower() in ("blocker", "major")]
            if (fails or bad) and data.get("verdict") == "pass":
                log.warning("[%s] 审计给出 pass 但有 %d 项 fail / %d 条重大发现 → 强制改为 reject",
                            run.id, len(fails), len(bad))
                data["verdict"] = "reject"
            data["harness"] = self.auditor
            data["cost"] = cost
            # 审计材料（含 checklist/证据/findings）的敏感级 = 各子任务产出的最高级
            # 审计自身也可能注入私有记忆（其 Result.context_level 由编排层记录）：
            # 必须与 worker 产出等级取最高，否则"worker public + auditor private"会被低估
            data["level"] = combine(self._audit_level(run), seen_level)
            run.audit_level = data["level"]
            missing = self._missing_acceptance(run, data)
            if missing:
                # 审计漏检 = 系统补记 fail，不允许"少审几条也算过"
                data.setdefault("checklist", [])
                for a in missing:
                    data["checklist"].append({"item": str(a), "status": "fail",
                                              "evidence": "审计未覆盖该验收项（系统补记）"})
                data["verdict"] = "reject"
                data.setdefault("findings", []).append(
                    {"severity": "major", "problem": f"审计漏检 {len(missing)} 条验收项",
                     "fix": "审计需逐条覆盖 acceptance，每条给出证据"})
                log.warning("[%s] 审计漏检 %d 条验收项，系统补记 fail", run.id, len(missing))
            # 确定性闸门（P1-04）：测试失败/无证据时，AI 的 PASS 无效
            blockers = self._deterministic_gate(run)
            run.gate_blockers = list(blockers)      # 每轮重算：旧轮次问题不永久阻断
            if blockers:
                data["verdict"] = "reject"
                data["deterministic_blockers"] = blockers
                data.setdefault("findings", []).append(
                    {"severity": "blocker",
                     "problem": "确定性闸门：" + "；".join(blockers),
                     "fix": "修到测试退出码为 0 且产生复核证据；模型自述不能替代退出码"})
                for a in run.acceptance:
                    if any(h in str(a).lower() for h in EXEC_HINTS):
                        data.setdefault("checklist", []).append(
                            {"item": str(a), "status": "fail",
                             "evidence": "必要测试失败或缺少测试证据（系统判定）"})
                log.warning("[%s] 确定性闸门拒绝通过：%s", run.id, "；".join(blockers))
            self._rid = run.id
            return data
        run.audit_level = combine(self._audit_level(run), seen_level)
        return {"verdict": "reject", "harness": self.auditor, "cost": cost,
                "audit_failed": True, "checklist": [], "level": run.audit_level,
                "findings": [{"severity": "blocker",
                              "problem": f"审计无法完成: {last_err}",
                              "fix": "检查审计 harness 与提示词；此为审计侧故障，未指派 worker 重做"}]}

    # ---------- 主流程 ----------
    async def run(self, goal: str, run_id: str | None = None,
                  on_start=None) -> TeamRun:
        if not self.commander or not self.auditor:
            raise TeamError("team.commander / team.auditor 未配置")
        t0 = time.time()
        plan, plan_cost = await self._plan(goal)          # 已过 PlanValidator
        tasks = {}
        for s in plan["subtasks"]:
            tid = s["id"]                                  # 已在 validator 里校验/生成
            tasks[tid] = TeamTask(tid, s["role"], str(s["prompt"]),
                                  [str(d) for d in (s.get("deps") or [])],
                                  needs_exec=bool(s.get("needs_exec")),
                                  needs_write=bool(s.get("needs_write")))
        acceptance = [str(a) for a in (plan.get("acceptance") or [])]
        need_exec_any = acceptance_needs_exec(acceptance)
        for t in tasks.values():
            # 确定性兜底 1：验收项要求实证 → 生产类子任务必须能执行命令
            if need_exec_any and not t.needs_exec and t.role in ("code", "*"):
                t.needs_exec = True
                log.info("[pre/%s] 验收项含实证要求，强制 needs_exec=True", t.id)
            # 确定性兜底 2：任务要落地文件 → 执行器必须能写（纯文本执行器做不到）
            if text_needs_write(t.prompt, " ".join(acceptance)) and not t.needs_write:
                t.needs_write = True
                log.info("[pre/%s] 任务要求落地文件，强制 needs_write=True", t.id)

        run = TeamRun(goal=goal, tasks=tasks, acceptance=acceptance,
                      deliverable=str(plan.get("deliverable") or ""),
                      state=STATE_RUNNING, extra_cost=plan_cost)
        if run_id:                      # 与控制台/接口的 id 对齐，保证 plans/<id>.md 可被找到
            try:
                run.id = pathsec.validate_id(run_id, field="run_id")
            except pathsec.PathSecurityError as e:
                raise TeamError(str(e)) from e
        # 能力选择（P1-01）：任何一个角色选不出胜任的执行器，都在**启动 Worker 之前**失败
        try:
            for t in tasks.values():
                t.harness = self.harness_for(t.role, t.needs_exec, t.needs_write)
                t.can_exec = self.caps.can_execute(t.harness)
                t.can_write = self.caps.can_write(t.harness)
        except CapabilityError as e:
            run.state = STATE_FAILED
            run.delivery_blockers.append(f"{e.code}: {e}")
            raise
        if on_start:                    # 运行中实时进度：先把对象引用交给调用方，任务状态原地更新
            on_start(run)
        run.extra_cost_by = {self.commander: plan_cost} if plan_cost else {}
        log.info("[%s] 指挥官拆成 %d 个子任务，验收项 %d 条", run.id, len(tasks), len(run.acceptance))
        await self._save(run)

        try:
            # 第 1 轮执行
            await asyncio.gather(*(self._run_task(t, run) for t in tasks.values()))
            run.state = STATE_AUDITING if any(t.verify for t in tasks.values()) else STATE_RUNNING
            await self._save(run)

            # 审计 + 打回
            round_no = 0
            while True:
                run.state = STATE_AUDITING
                run.audit = await self._audit(run)
                run.audit_history.append(dict(run.audit or {}))
                verdict = (run.audit or {}).get("verdict")
                await self._save(run)
                log.info("[%s] 审计: %s", run.id, verdict)
                if verdict == "pass":
                    break
                if (run.audit or {}).get("audit_failed"):
                    log.warning("[%s] 审计侧故障，不重派 worker，直接带缺陷交付", run.id)
                    break
                bad = [t for t in tasks.values() if t.status in ("failed", "skipped")]
                findings = run.audit.get("findings") or []
                if round_no >= self.max_rework:
                    log.warning("[%s] 已达打回上限 %d，带缺陷交付", run.id, self.max_rework)
                    break
                if not bad and not findings and not run.audit.get("deterministic_blockers"):
                    break
                round_no += 1
                run.state = STATE_REWORK
                feedback = "\n".join(f"- [{f.get('severity')}] {f.get('problem')} → {f.get('fix')}"
                                     for f in findings)
                targets = bad or list(tasks.values())
                for t in targets:
                    t.rounds += 1
                    t.status = "pending"
                log.info("[%s] 第 %d 轮打回，重派 %d 个任务", run.id, round_no, len(targets))
                await self._save(run)
                await asyncio.gather(*(self._run_task(t, run, feedback) for t in targets))
                await self._save(run)
        except asyncio.CancelledError:
            run.state = STATE_CANCELLED
            run.delivery_blockers.append("运行被取消（用户/服务关闭）；已终止在途任务")
            try:
                await self._save(run)
            finally:
                raise

        # 最终交付（带缺陷也要交付正文，但不标记为通过验收）
        #
        # R2-P0-01：审计报告/checklist/findings 可能引用私有文件、内部结果与测试日志，
        # 必须与子任务产出走**同一套**分级与跨域过滤（历史实现直接 json.dumps 后原样发出）。
        material_level = self._audit_level(run)
        parts, parts_level = _render_parts(run.tasks, policy=self.policy,
                                           consumer=self.commander)
        audit_raw = json.dumps({k: v for k, v in (run.audit or {}).items() if k != "cost"},
                               ensure_ascii=False, indent=2)
        # 等级只能由可信代码决定（模型自报的 level 已在 _audit 里丢弃），且与材料等级取最高
        audit_level = combine(material_level, (run.audit or {}).get("level") or "public")
        audit_txt = self.policy.filter_text(audit_raw, audit_level, self.commander,
                                            "审计报告", derived=True)
        # 审计块被整段替换 → 不再抬高等级；否则按其真实等级计入（混合等级不被低估）
        audit_included = ("public" if not self.policy.allows_derived(self.commander, audit_level)
                          else audit_level)
        deliver_sensitivity = combine(parts_level, audit_included)
        r = await self._call(self.commander,
                             fill(DELIVER_PROMPT, goal=goal, deliverable=run.deliverable,
                                  parts=parts, audit=audit_txt), "team_deliver",
                             sensitivity=deliver_sensitivity,
                             derived_from=[f"task-outputs:{material_level}",
                                           f"audit:{audit_level}"])
        run.final = (r.output if r.ok else f"（交付汇总失败: {r.error}）")
        if not r.ok:
            run.delivery_blockers.append(f"交付汇总失败：{r.error}")
        run.extra_cost += r.cost
        run.extra_cost_by[self.commander] = round(
            (run.extra_cost_by or {}).get(self.commander, 0.0) + r.cost, 6)

        # 三个状态各自落定（P1-05）：执行/质量/产物，任一不满足就不是 delivered
        verdict = (run.audit or {}).get("verdict")
        if (run.audit or {}).get("audit_failed"):
            run.quality_state = QUALITY_NOT_RUN
        elif verdict == "pass":
            run.quality_state = QUALITY_PASS
        else:
            run.quality_state = QUALITY_REJECT
        if run.quality_state != QUALITY_PASS:
            run.delivery_blockers.append(f"质量验收未通过（verdict={verdict or 'none'}）")
        # 交付前重算确定性闸门（R2-P1-04 D4）：只看**当前轮次**的验证证据，
        # 已通过重新验证的历史问题不再阻断；新轮次失败则必须阻断。
        run.gate_blockers = self._deterministic_gate(run)
        run.artifact_state = ARTIFACT_OK if self._write_deliverable(run) else ARTIFACT_FAILED
        run.state = run.delivery_state()
        await self._save(run)
        log.info("[%s] 交付完成 %.1fs 成本 ¥%.4f（状态 %s / 质量 %s / 产物 %s）",
                 run.id, time.time() - t0, run.total_cost, run.state,
                 run.quality_state, run.artifact_state)
        return run

    def _write_deliverable(self, run: TeamRun) -> bool:
        """交付物落盘：<deliverables_dir>/<run_id>/ 下放 deliverable.md / report.md / tasks/*.md

        P0-03：run_id 与子任务 id 都来自模型/外部，落盘前必须过严格校验并确认
        解析后的绝对路径仍在 deliverables 根内（历史实现直接 join，`id="../../x"` 可越界写）。
        """
        base = os.path.abspath(os.path.expanduser(str(self.cfg.get("deliverables_dir") or "deliverables")))
        try:
            run.id = pathsec.validate_id(run.id, field="run_id")
            d = pathsec.safe_join(base, run.id, field="deliverable dir")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "deliverable.md"), "w", encoding="utf-8") as f:
                f.write(f"# 交付：{run.goal}\n\n")
                f.write(f"> run_id `{run.id}` · 状态 {run.delivery_state()} · "
                        f"质量 {run.quality_state} · 产物 {run.artifact_state} · "
                        f"审计 {(run.audit or {}).get('verdict', '-')} · 成本 ¥{run.total_cost:.4f}\n\n")
                blockers = run.all_blockers()
                if blockers:
                    f.write("## ⛔ 未达标项（不计为通过验收）\n")
                    for b in blockers:
                        f.write(f"- {b}\n")
                    f.write("\n")
                f.write(run.final or "（无交付内容）\n")
            with open(os.path.join(d, "report.md"), "w", encoding="utf-8") as f:
                f.write(run.to_markdown())
            tdir = pathsec.safe_join(d, "tasks", field="tasks dir")
            os.makedirs(tdir, exist_ok=True)
            for t in run.tasks.values():
                tid = pathsec.validate_id(t.id, field="子任务 id")
                target = pathsec.safe_join(tdir, f"{tid}.md", field="子任务交付文件")
                body = (t.result.output if t.result else "") or (t.result.error if t.result else "")
                with open(target, "w", encoding="utf-8") as f:
                    f.write(f"# {tid}（{t.role} / {t.harness} / {t.status}）\n\n"
                            f"## 任务\n{t.prompt}\n\n## 产出\n{body or '（无）'}\n")
                    for v in t.verify:
                        f.write(f"\n## 外部复核 `{v.get('cmd')}` → exit={v.get('exit')}"
                                f" tests={v.get('tests_run')} failed={v.get('tests_failed')}\n"
                                f"```\n{v.get('tail', '')[-1500:]}\n```\n")
            run.deliverable_path = d
            keep = int(self.cfg.get("deliverables_keep", 20) or 0)
            if keep > 0:
                dirs = [p for p in os.listdir(base) if os.path.isdir(os.path.join(base, p))]
                dirs.sort(key=lambda p: os.path.getmtime(os.path.join(base, p)), reverse=True)
                for old in dirs[keep:]:
                    src = os.path.join(base, old)
                    if self.cfg.get("archive_pruned", True):
                        # 归档而不是删除：备份仓库保留完整历史，还能被 load_teams 查回来
                        year = datetime.fromtimestamp(os.path.getmtime(src)).strftime("%Y")
                        dst_dir = os.path.join(base, "archive", year)
                        os.makedirs(dst_dir, exist_ok=True)
                        dst = os.path.join(dst_dir, old)
                        if os.path.exists(dst):
                            shutil.rmtree(dst, ignore_errors=True)
                        shutil.move(src, dst)
                        log.info("[%s] 归档旧交付物 %s → archive/%s/", run.id, old, year)
                    else:
                        shutil.rmtree(src, ignore_errors=True)
                        log.info("[%s] 清理旧交付物 %s", run.id, old)
            # 归档区体积治理：压缩老的 run 目录、超上限按策略淘汰（未配 team.archive 则空转）
            try:
                gov = govern(self.cfg, apply=True)
                for act in gov.get("actions") or []:
                    log.info("[%s] 归档治理 %s %s", run.id, act.get("action"), act.get("run_id"))
                for w in gov.get("warnings") or []:
                    log.warning("[%s] 归档治理提醒：%s", run.id, w)
            except Exception:                      # 治理失败绝不能影响交付
                log.warning("[%s] 归档治理失败（不影响本次交付）", run.id, exc_info=True)
            log.info("[%s] 交付物已落盘 %s", run.id, d)
            return True
        except (OSError, pathsec.PathSecurityError) as e:
            log.warning("[%s] 交付物落盘失败: %s", run.id, e)
            run.delivery_blockers.append(f"产物持久化失败：{e}")
            return False

    async def _save(self, run: TeamRun):
        await self.o.vault.write(f"plans/{run.id}.md", run.to_markdown())
