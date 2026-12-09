"""统一 ContextPolicy：跨信任域的数据分级与过滤（P0-01）。

历史缺陷（core/orchestrator.py 旧版 L98-113 + core/vault.py 旧版 L273-301）：

  - `_execute()` 只用**首个执行器**的身份构建一次上下文，重试与**失败回退**都复用同一份
    ctx 字符串 —— 一旦回退到受限执行器（会把上下文发给第三方模型的），用户画像与私有
    记忆就整份泄露。
  - Vault 的敏感度判断只覆盖"facts + 用户画像"，项目笔记 `projects/<p>/index.md` 与
    `context_notes` 对受限执行器是**全量注入**的，等于门只装了一半。
  - 依赖任务产出（planner）与团队审计材料（TeamRunner）直接透传，与私有记忆同源的内容
    会原样进入受限执行器的 prompt。

本模块把三件事收进一个对象，避免第二套规则：

  1. **信任域**：谁会把内容送到第三方模型（restricted），谁是本机/私有链路（trusted）。
  2. **数据分级**：public < internal < private < secret；**无法确定即按最高级拒绝**（fail-closed）。
  3. **过滤**：按"消费者"（要读这份内容的执行器）决定能不能给。给不了就整段替换成
     `REDACTED` 标记，而不是"删几行试试"——半删的内容最容易把私密片段留在 prompt 里。

兼容性（升级不破坏现有个人环境）：
  - `harness_trust` 未声明时，沿用 `vault.inject.restricted_harnesses`（现有配置里只有 hermes）；
  - `mode: enterprise` 才把 http_openai 类执行器默认视为受限（会把 prompt 发到第三方 API）；
  - `vault.inject.restricted_profile: true` 仍作为显式授权，允许向受限执行器注入用户画像。

配置（config.yaml）::

    context_policy:
      mode: personal                  # personal（默认，沿用旧行为）| enterprise（收紧）
      harness_trust: {}               # {harness: trusted|restricted}
      restricted_harnesses: []        # 追加受限执行器（与 vault.inject 取并集）
      restricted_max: public          # 受限执行器可收到的最高数据级（记忆类）
      restricted_derived_max: public  # 受限执行器可收到的最高数据级（子任务产出/审计材料）；
                                      # 抬到 internal 属于**显式授权**，须自行评估泄露面
      enterprise_http_restricted: true  # enterprise 模式下 http_openai 自动视为受限
      path_levels: {}                 # 覆盖默认路径分级，如 {"projects/": internal}
"""
from __future__ import annotations

import logging

log = logging.getLogger("context_policy")

LEVELS = ("public", "internal", "private", "secret")
RANK = {name: i for i, name in enumerate(LEVELS)}
DENY_LEVEL = "secret"          # 敏感度无法确定 → 按最高级处理（拒绝跨域）
REDACTED = "（内容因跨信任域受限已省略）"

TRUSTED = "trusted"
RESTRICTED = "restricted"

# 默认路径分级：未知路径一律 DENY_LEVEL（fail-closed）
DEFAULT_PATH_LEVELS = {
    "shared/profile.md": "private",
    "shared/facts/": None,          # 按 fact 自己的 tags / sensitivity 判定（见 classify_fact）
    "projects/": "private",
    "proposals/": "private",
    "inbox/": "private",
    "agents/": "internal",
    "plans/": "internal",
    "tasks/": "internal",
    "_system/": "internal",
}


def norm_level(value, default: str = DENY_LEVEL) -> str:
    s = str(value or "").strip().lower()
    return s if s in RANK else default


def rank(value) -> int:
    """未知级别按最高级（拒绝）排序。"""
    return RANK.get(norm_level(value), RANK[DENY_LEVEL])


def _norm_rel(rel) -> str:
    return str(rel or "").replace("\\", "/").lstrip("/")


def combine(*levels) -> str:
    """取若干数据级的**最高**等级（未知名 → 最高级）。

    R2-P0-01 核心：派生数据的默认等级不得低于其输入中的最高等级。
    """
    top = "public"
    for lv in levels:
        if lv is None:
            continue
        if rank(lv) > RANK[top]:
            top = norm_level(lv)
    return top


class SensitivityBlocked(PermissionError):
    """内容等级高于目标信任域允许值 —— 调用方必须拒绝发送（不得降级）。"""

    code = "SENSITIVITY_BLOCKED"

    def __init__(self, harness: str | None, level: str, label: str = ""):
        super().__init__(f"{self.code}: {label or '内容'} level={normal_level(level)} "
                         f"→ {harness or '-'}")
        self.harness, self.level, self.label = harness, level, label


class ContextPolicy:
    """一次运行内的唯一分级/过滤策略对象（Orchestrator 持有一个，下游共享）。"""

    def __init__(self, cfg: dict | None = None, legacy_inject: dict | None = None,
                 harness_types: dict | None = None, events_limit: int = 200):
        cfg = cfg or {}
        legacy = legacy_inject or {}
        self.mode = str(cfg.get("mode") or "personal").strip().lower()
        self.harness_types = {str(k): str(v) for k, v in (harness_types or {}).items()}
        self.harness_trust = {}
        for k, v in (cfg.get("harness_trust") or {}).items():
            tv = str(v).strip().lower()
            if tv not in (TRUSTED, RESTRICTED):
                log.warning("context_policy.harness_trust[%s]=%r 非法（只认 trusted/restricted），已忽略", k, v)
                continue
            self.harness_trust[str(k)] = tv
        self.restricted = {str(x).strip().lower()
                           for x in (legacy.get("restricted_harnesses") or [])}
        self.restricted |= {str(x).strip().lower()
                            for x in (cfg.get("restricted_harnesses") or [])}
        self.restricted_max = norm_level(cfg.get("restricted_max"), "public")
        self.restricted_derived_max = norm_level(cfg.get("restricted_derived_max"), "public")
        self.enterprise_http_restricted = bool(cfg.get("enterprise_http_restricted", True))
        self.restricted_tags = {str(t).strip().lower()
                                for t in (legacy.get("restricted_tags") or ["public"])}
        self.legacy_profile_optin = bool(legacy.get("restricted_profile", False))
        self.path_levels = dict(DEFAULT_PATH_LEVELS)
        self.path_levels.update({_norm_rel(k): v for k, v in (cfg.get("path_levels") or {}).items()})
        self._path_rules = sorted(((k, v) for k, v in self.path_levels.items() if k),
                                  key=lambda kv: -len(kv[0]))
        self.events: list[dict] = []          # 过滤/放行的审计轨迹（有界）
        self._events_limit = events_limit

    # ---------------- 信任域 ----------------
    def trust(self, harness: str | None) -> str:
        if not harness:
            return TRUSTED                       # 内部渲染（无外发执行器）视为同域
        name = str(harness)
        explicit = self.harness_trust.get(name)
        if explicit in (TRUSTED, RESTRICTED):
            return explicit
        if name.lower() in self.restricted:
            return RESTRICTED
        if (self.mode == "enterprise" and self.enterprise_http_restricted
                and self.harness_types.get(name) == "http_openai"):
            return RESTRICTED
        return TRUSTED

    def is_restricted(self, harness: str | None) -> bool:
        return self.trust(harness) == RESTRICTED

    def max_level(self, harness: str | None) -> str:
        """该执行器可收到的最高**记忆类**数据级。"""
        return self.restricted_max if self.is_restricted(harness) else "secret"

    def max_derived_level(self, harness: str | None) -> str:
        """该执行器可收到的最高**派生载荷**数据级（子任务产出、审计材料）。"""
        return self.restricted_derived_max if self.is_restricted(harness) else "secret"

    def allows(self, harness: str | None, level) -> bool:
        return rank(level) <= RANK[self.max_level(harness)]

    def allows_derived(self, harness: str | None, level) -> bool:
        return rank(level) <= RANK[self.max_derived_level(harness)]

    # ---------------- 分级 ----------------
    def classify_note(self, rel, meta: dict | None = None) -> str:
        """给一份 Vault 笔记定级。显式 `sensitivity` 优先，其次路径规则，未知即最高级。"""
        meta = meta if isinstance(meta, dict) else {}
        explicit = meta.get("sensitivity")
        if explicit:
            return norm_level(explicit)
        r = _norm_rel(rel)
        basename = r.rsplit("/", 1)[-1]
        for prefix, lvl in self._path_rules:
            if lvl is None:
                continue
            if r == prefix or r.startswith(prefix) or basename == prefix:
                return norm_level(lvl)
        if r.startswith("shared/facts/"):
            return self.classify_fact(meta)
        return DENY_LEVEL

    def classify_fact(self, meta: dict | None) -> str:
        """事实：显式 sensitivity > public 标签 > 按私有处理。

        保留旧语义：只有带 `restricted_tags`（默认 public）的事实才可跨域。
        """
        meta = meta if isinstance(meta, dict) else {}
        if meta.get("sensitivity"):
            return norm_level(meta["sensitivity"])
        tags = {str(t).strip().lower() for t in (meta.get("tags") or [])}
        if tags & self.restricted_tags:
            return "public"
        return "private"

    def classify_result(self, result) -> str:
        """派生载荷（某个执行器的产出）的定级。

        产出方如果在受限域内运行，它的上下文已经被过滤过，产出就是可跨域的；
        在受信域内运行、且注入过私有上下文的，产出按注入上下文定级（私有内容可能被
        复述进产出里）。拿不到定级信息时按 `internal`（工作产物）处理。
        """
        lvl = getattr(result, "context_level", None)
        if lvl:
            return norm_level(lvl, "internal")
        return "internal"

    # ---------------- 过滤 ----------------
    def allows_note(self, harness: str | None, rel, level) -> bool:
        if not self.is_restricted(harness):
            return True
        if self.allows(harness, level):
            return True
        # 显式配置的兼容开关：只对用户画像生效，且需用户自己打开
        if self.legacy_profile_optin and _norm_rel(rel) == "shared/profile.md":
            return True
        return False

    def note(self, harness, label: str, level: str, allowed: bool, reason: str = "") -> None:
        """记录一次放行/拦截（用于证据与排障；有界，不写盘）。"""
        ev = {"harness": harness, "label": label, "level": normal_level(level),
              "trust": self.trust(harness), "allowed": bool(allowed), "reason": reason}
        if len(self.events) >= self._events_limit:
            self.events.pop(0)
        self.events.append(ev)
        if not allowed:
            log.info("跨信任域拦截：%s → %s（level=%s, trust=%s）%s",
                     label, harness, ev["level"], ev["trust"], reason)

    def filter_text(self, text: str, level, harness: str | None, label: str = "",
                    derived: bool = False) -> str:
        """能给的原文返回；不能给的返回 REDACTED 标记（不返回空串，便于审计看出被省略）。"""
        ok = self.allows_derived(harness, level) if derived else self.allows(harness, level)
        self.note(harness, label or "text", level, ok,
                  "derived" if derived else "context")
        if ok:
            return text
        return f"{REDACTED} [{label or '内容'} · level={normal_level(level)}]"

    # ---------------- 统一安全出口（R2-P0-01 A3） ----------------
    def allows_egress(self, harness: str | None, level, derived: bool = True) -> bool:
        """这段内容能否**发送给**该执行器。derived=True 走派生载荷上限（默认更严）。"""
        return (self.allows_derived(harness, level) if derived

                else self.allows(harness, level))

    def check_egress(self, harness: str | None, level, label: str = "",
                     derived: bool = True) -> None:
        """不允许就抛 SensitivityBlocked —— 调用方必须**拒绝发送**，不能降级或截断放行。"""
        if self.allows_egress(harness, level, derived=derived):
            self.note(harness, label or "egress", level, True, "egress")
            return
        self.note(harness, label or "egress", level, False, "egress-blocked")
        raise SensitivityBlocked(harness, level, label or "egress")

    def effective_level(self, parts, harness: str | None, derived: bool = True) -> str:
        """计算"实际会进入 prompt 的内容"的最高等级。

        parts: [(text, level), ...]。不允许的段落会被替换成 REDACTED（public），
        因此它们不再抬高结果等级 —— 这是"过滤后重新定级"，不是"降低声明等级"。
        """
        top = "public"
        for _text, level in parts:
            lv = norm_level(level)
            if not self.allows_egress(harness, lv, derived=derived):
                continue
            if rank(lv) > RANK[top]:
                top = lv
        return top

    def describe(self) -> dict:
        """给证据文档/自检用的策略快照（不含任何内容）。"""
        return {"mode": self.mode, "restricted_harnesses": sorted(self.restricted),
                "harness_trust": dict(sorted(self.harness_trust.items())),
                "restricted_max": self.restricted_max,
                "restricted_derived_max": self.restricted_derived_max,
                "enterprise_http_restricted": self.enterprise_http_restricted,
                "restricted_tags": sorted(self.restricted_tags),
                "legacy_profile_optin": self.legacy_profile_optin}


def normal_level(value) -> str:
    """对外展示用：合法级别原样返回，未知标成 `unknown(secret)`。"""
    s = str(value or "").strip().lower()
    return s if s in RANK else f"unknown({DENY_LEVEL})"
