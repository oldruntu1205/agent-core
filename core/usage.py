"""用量与成本统计 + 预算控制

- 每次调用记一行到 JSONL 账本（默认 data/usage.jsonl），启动时重放汇总
- 能拿到真实 token 的用真实值（DeepSeek API 返回 usage），拿不到的按字符估算并标记 estimated
- 价格按 harness 配置：基础价 + 可选高峰倍率（DeepSeek 高峰价 = 2 × 闲时价）
- 预算：全局 / 单 harness 的日、月费用上限，以及每日调用次数上限

并发预算（P1-02，2026-12 L1 整改）：旧实现是 `check()` → 调用 → `record()`，
N 个并发调用会全部在记账之前通过 check，于是**必然超支**。现在改为：

    RESERVE（原子预占上界） → EXECUTE → SETTLE（结算实际值） → RELEASE（失败/取消释放）

- 预占额度来自 `budget.per_harness.<h>.max_cost_per_call`（或全局
  `budget.max_cost_per_call` / `budget.default_reserve`）。
- **硬预算**：配置了单次费用上界 ⇒ 预占 ≥ 实际，因此不会突破额度，账本标记 `budget_mode: hard`。
- **软预算**：拿不到可靠上界的执行器（订阅制、按次计费、估算 token）预占 0 或估值，
  账本标记 `budget_mode: soft`，**不得**对外宣称硬限额。
- 重启恢复：预占只在进程内；进程重启时在途调用已经终止，重放账本得到的只有**实际花费**，
  因此不会重复扣费，也不会留下永久占用。`pending()` 可查当前预占，`reconcile()` 对账。
"""
import asyncio, json, logging, os, re, uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("usage")
CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")


def get_tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:                       # Windows 未装 tzdata 时兜底为 UTC+8
        log.warning(f"无法加载时区 {name}，使用 UTC+8（Windows 请 pip install tzdata）")
        return timezone(timedelta(hours=8))


def estimate_tokens(text: str) -> int:
    """粗估：中文约 0.6 token/字，其他字符约 0.3 token/字符"""
    if not text:
        return 0
    cjk = len(CJK_RE.findall(text))
    return int(cjk * 0.6 + (len(text) - cjk) * 0.3) + 1


def normalize_usage(u: dict | None) -> dict | None:
    """把各家不同的 usage 字段统一成 {input, cached, output}"""
    if not isinstance(u, dict):
        return None
    g = lambda *ks: next((int(u[k]) for k in ks if isinstance(u.get(k), (int, float))), None)
    prompt = g("prompt_tokens", "input_tokens", "inputTokens")
    out = g("completion_tokens", "output_tokens", "outputTokens")
    cached = g("prompt_cache_hit_tokens", "cached_tokens", "cache_read_input_tokens",
               "cachedReadTokens", "cacheReadTokens") or 0
    details = u.get("prompt_tokens_details")
    if not cached and isinstance(details, dict):
        cached = int(details.get("cached_tokens") or 0)
    if prompt is None and out is None:
        return None
    miss = g("prompt_cache_miss_tokens")
    if miss is None:
        # OpenAI/DeepSeek 风格: prompt_tokens 含缓存命中部分；Anthropic 风格: input_tokens 不含
        miss = max((prompt or 0) - cached, 0) if "prompt_tokens" in u else (prompt or 0)
    return {"input": miss, "cached": cached, "output": out or 0, "estimated": False}


def _accumulate(store, rec: dict) -> None:
    """把一条账本记录累加进 {("scope","period"): {...}}（load/_index/reconcile 三处共用）。"""
    for scope in ("*", rec["harness"]):
        for period in (rec["day"], rec["month"]):
            t = store[(scope, period)]
            t["cost"] += rec["cost"]
            t["calls"] += 1
            for k in ("input", "cached", "output"):
                t[k] += rec[k]


def _new_store():
    return defaultdict(lambda: defaultdict(float))


# ---------------- 预算模式（R2-P1-02） ----------------
HARD = "hard"          # 可验证的实际费用上界（输入上限 + 强制输出上限 + 已知单价）
SOFT = "soft"          # 只能预估/事后统计
UNMETERED = "unmetered"  # 无可靠用量统计能力


class BudgetExceeded(Exception):
    pass


class UsageTracker:
    def __init__(self, cfg: dict, harness_cfgs: dict):
        self.cfg = cfg or {}
        self.tz = get_tz(self.cfg.get("tz", "Asia/Shanghai"))
        self.currency = self.cfg.get("currency", "CNY")
        self.pricing = {n: c.get("pricing") or {} for n, c in harness_cfgs.items()}
        self.budget = self.cfg.get("budget") or {}
        self.ledger = Path(os.path.expanduser(self.cfg.get("ledger", "data/usage.jsonl")))
        self._lock = asyncio.Lock()
        self._warned: set[str] = set()
        self.records: list[dict] = []
        # (scope, period) -> {"cost", "calls", "input", "cached", "output"}
        self.totals = defaultdict(lambda: defaultdict(float))
        # 在途预占（只影响准入判断，不进账本、不进报表）
        self._reserved = defaultdict(lambda: defaultdict(float))
        self._reservations: dict[str, dict] = {}
        self._risk: dict[str, float] = {}          # 未结算风险额度（按 harness）
        self._overrun: set[str] = set()            # 发生超额后熔断的执行器
        self._load()

    # ---------- 账本 ----------
    def _load(self):
        if not self.ledger.is_file():
            return
        for line in self.ledger.read_text(encoding="utf-8").splitlines():
            try:
                self._index(json.loads(line))
            except (json.JSONDecodeError, KeyError):
                continue

    def _index(self, rec: dict):
        self.records.append(rec)
        _accumulate(self.totals, rec)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    # ---------- 计价 ----------
    def is_peak(self, harness: str, at: datetime) -> bool:
        peak = self.pricing.get(harness, {}).get("peak")
        if not peak:
            return False
        local = at.astimezone(get_tz(peak.get("tz", "Asia/Shanghai")))
        if local.strftime("%Y-%m-%d") in {str(d) for d in peak.get("holidays", [])}:
            return False
        if local.isoweekday() not in peak.get("weekdays", [1, 2, 3, 4, 5]):
            return False
        h = local.hour + local.minute / 60
        return any(a <= h < b for a, b in peak.get("hours", []))

    def price(self, harness: str, usage: dict, at: datetime) -> tuple[float, bool]:
        p = self.pricing.get(harness, {})
        if p.get("billing") == "subscription" or not p:
            return 0.0, False
        peak = self.is_peak(harness, at)
        mult = p.get("peak", {}).get("multiplier", 1.0) if peak else 1.0
        cost = (usage["input"] * p.get("input", 0) +
                usage["cached"] * p.get("input_cached", p.get("input", 0)) +
                usage["output"] * p.get("output", 0)) / 1_000_000 * mult
        return round(cost, 6), peak

    # ---------- 预算 ----------
    def _limits(self, harness: str):
        b = self.budget
        yield "*", "daily", b.get("daily"), "cost"
        yield "*", "monthly", b.get("monthly"), "cost"
        hb = (b.get("per_harness") or {}).get(harness) or {}
        yield harness, "daily", hb.get("daily"), "cost"
        yield harness, "monthly", hb.get("monthly"), "cost"
        yield harness, "daily", hb.get("daily_calls"), "calls"

    def _period_limits(self, harness: str, at: datetime):
        day, month = at.strftime("%Y-%m-%d"), at.strftime("%Y-%m")
        for scope, period, limit, metric in self._limits(harness):
            if not limit:
                continue
            yield scope, day if period == "daily" else month, float(limit), metric, period

    def _caps(self, harness: str) -> tuple[int | None, int | None]:
        """(max_input_tokens, max_output_tokens)：价格段里声明的可执行上限。"""
        p = self.pricing.get(harness) or {}
        def _int(*keys):
            for k in keys:
                v = p.get(k)
                try:
                    if v is not None and int(v) > 0:
                        return int(v)
                except (TypeError, ValueError):
                    continue
            return None
        return _int("max_input_tokens", "max_prompt_tokens"), \
            _int("max_output_tokens", "max_completion_tokens")

    def _computed_bound(self, harness: str) -> float:
        """由"输入上限 + 强制输出上限 + 单价"算出的单次费用上界。

        这是 HARD 的唯一依据：三个条件缺一不可（R2-P1-02 C2）。
        峰值倍率按最大倍率计入，避免高峰时段突破预占。
        """
        p = self.pricing.get(harness) or {}
        if p.get("billing") == "subscription" or not p:
            return 0.0
        max_in, max_out = self._caps(harness)
        if not (max_in and max_out):
            return 0.0
        mult = 1.0
        peak = p.get("peak") or {}
        try:
            mult = max(1.0, float(peak.get("multiplier") or 1.0))
        except (TypeError, ValueError):
            mult = 1.0
        cost = (max_in * float(p.get("input", 0)) + max_out * float(p.get("output", 0))) \
            / 1_000_000 * mult
        return round(cost, 6)

    def _upper_bound(self, harness: str) -> float:
        """预占金额：取"计算上界"与"人工配置上界"中较大者（只抬高，不降低）。"""
        hb = (self.budget.get("per_harness") or {}).get(harness) or {}
        explicit = 0.0
        for v in (hb.get("max_cost_per_call"), self.budget.get("max_cost_per_call"),
                  self.budget.get("default_reserve")):
            try:
                f = float(v) if v is not None else 0.0
            except (TypeError, ValueError):
                continue
            explicit = max(explicit, f)
        return max(explicit, self._computed_bound(harness))

    def budget_mode(self, harness: str) -> str:
        """HARD / SOFT / UNMETERED（R2-P1-02 C2）。

        HARD：有可执行的输入上限 + 输出上限 + 已知单价（订阅制/无价格 → 不可能 HARD）。
        UNMETERED：完全没有价格/用量信息（订阅制 CLI 属于这一类）。
        """
        p = self.pricing.get(harness) or {}
        if not p or p.get("billing") == "subscription":
            return UNMETERED
        max_in, max_out = self._caps(harness)
        if max_in and max_out and self._computed_bound(harness) > 0:
            return HARD
        return SOFT

    def reserved_risk(self) -> dict:
        """未结算风险额度（已发出请求但拿不到可靠结算数据的调用）。"""
        return {h: round(v, 6) for h, v in self._risk.items() if v}

    def overrun_harnesses(self) -> list:
        return sorted(self._overrun)

    def clear_overrun(self, harness: str | None = None) -> None:
        if harness is None:
            self._overrun.clear()
        else:
            self._overrun.discard(harness)

    def clear_risk(self, harness: str | None = None) -> None:
        if harness is None:
            self._risk.clear()
        else:
            self._risk.pop(harness, None)

    def _usage_with_reserved(self, scope: str, period: str, metric: str) -> float:
        used = (self.totals[(scope, period)][metric]
                + self._reserved[(scope, period)][metric])
        if metric == "cost":                    # 未结算风险额度按最保守口径计入
            used += sum(self._risk.values()) if scope == "*" else self._risk.get(scope, 0.0)
        return used

    def check(self, harness: str):
        """调用前检查（不预占，兼容旧调用方；并发安全请用 reserve()）。"""
        now = self.now()
        warn_ratio = self.budget.get("warn_ratio", 0.8)
        for scope, period, limit, metric, pname in self._period_limits(harness, now):
            used = self._usage_with_reserved(scope, period, metric)
            label = f"{'全局' if scope == '*' else scope} {'今日' if pname == 'daily' else '本月'}" \
                    f"{'费用' if metric == 'cost' else '调用次数'}"
            unit = self.currency if metric == "cost" else "次"
            if used >= limit:
                shown = f"{used:.2f}" if metric == "cost" else f"{int(used)}"
                msg = f"{label}已达上限 {shown}/{limit} {unit}"
                if self.budget.get("on_exceed", "block") == "block":
                    raise BudgetExceeded(msg)
                self._warn_once(f"x:{scope}:{period}:{metric}:{period}",
                                "⛔ " + msg + "（warn 模式，继续执行）")
            elif used >= limit * warn_ratio:
                self._warn_once(f"w:{scope}:{period}:{metric}:{period}",
                                f"⚠️ {label}已用 {used / limit:.0%}（{used:.2f}/{limit} {unit}）" if metric == "cost"
                                else f"⚠️ {label}已用 {int(used)}/{limit} {unit}")

    # ---------- 预占 / 结算（P1-02） ----------
    async def reserve(self, harness: str, *, est_cost: float | None = None,
                      purpose: str = "") -> str:
        """原子预占一次调用的额度，返回 reservation token。

        准入判断在**同一把锁**里完成（读 totals + 在途 reserved），因此并发调用不会
        全部挤过 check 再一起超支。拿不到上界的执行器预占 0（软预算），只按次数占位。
        """
        est = self._upper_bound(harness) if est_cost is None else max(float(est_cost), 0.0)
        now = self.now()
        token = uuid.uuid4().hex
        mode = self.budget_mode(harness)
        async with self._lock:
            # 上次实际费用已超出预占 → 熔断：不允许继续启动新的超额调用（C3）
            if harness in self._overrun or "*" in self._overrun:
                raise BudgetExceeded(
                    f"budget_overrun: {harness} 发生过实际费用超出预占，已熔断；"
                    f"核对账目后调用 clear_overrun() 解除")
            if self.budget.get("on_exceed", "block") == "block":
                for scope, period, limit, metric, pname in self._period_limits(harness, now):
                    add = est if metric == "cost" else 1.0
                    used = self._usage_with_reserved(scope, period, metric)
                    if used + add > limit + 1e-9:
                        label = f"{'全局' if scope == '*' else harness} {pname} {metric}"
                        raise BudgetExceeded(
                            f"{label} 预占后将超上限（已用 {used:.4f} + 预占 {add:.4f} > {limit}）")
            for scope in ("*", harness):
                for period in (now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")):
                    self._reserved[(scope, period)]["cost"] += est
                    self._reserved[(scope, period)]["calls"] += 1
            self._reservations[token] = {"harness": harness, "cost": est, "calls": 1,
                                         "at": now.isoformat(timespec="seconds"),
                                         "purpose": purpose,
                                         "mode": mode}
        return token

    def _drop_reservation(self, token: str) -> dict | None:
        r = self._reservations.pop(token, None)
        if not r:
            return None
        at = datetime.fromisoformat(r["at"])
        for scope in ("*", r["harness"]):
            for period in (at.strftime("%Y-%m-%d"), at.strftime("%Y-%m")):
                self._reserved[(scope, period)]["cost"] -= r["cost"]
                self._reserved[(scope, period)]["calls"] -= r["calls"]
        return r

    async def release(self, token: str | None, reason: str = "") -> None:
        """**确定没有发出请求**时释放预占（不写账本）。

        注意：调用已经发出但没拿到结算数据时不要用这个 —— 用 `settle_unknown()`，
        否则等于宣称"没有产生费用"（R2-P1-02 C4）。
        """
        if not token:
            return
        async with self._lock:
            self._drop_reservation(token)

    async def settle_unknown(self, token: str | None, *, task, reason: str,
                             started: datetime | None = None) -> dict:
        """已发出但不能可靠结算：保留**风险额度**并记账为 SETTLEMENT_UNKNOWN。

        不得走 release()：那会把"可能已产生费用"记成 0。风险额度计入后续准入
        （最保守），只能通过 `clear_risk()` 或重启清除。
        """
        now = started or self.now()
        reserved = 0.0
        async with self._lock:
            r = self._drop_reservation(token) if token else None
            if r:
                reserved = float(r["cost"])
                self._risk[r["harness"]] = round(self._risk.get(r["harness"], 0.0) + reserved, 6)
            rec = {"ts": now.isoformat(timespec="seconds"),
                   "day": now.strftime("%Y-%m-%d"), "month": now.strftime("%Y-%m"),
                   "task_id": task.id, "purpose": task.purpose, "project": task.project,
                   "harness": (r or {}).get("harness") or task.harness or "-",
                   "model": self.pricing.get((r or {}).get("harness") or task.harness or "", {}).get("model"),
                   "input": 0, "cached": 0, "output": 0, "estimated": False, "cost": 0.0,
                   "currency": self.currency, "peak": False, "ok": False,
                   "seconds": 0.0, "budget_mode": self.budget_mode((r or {}).get("harness") or task.harness or ""),
                   "executor": (r or {}).get("harness") or task.harness,
                   "truncated": False, "status": "SETTLEMENT_UNKNOWN",
                   "risk_cost": reserved, "reason": str(reason)[:300]}
            self._append(rec)
        return rec

    async def settle(self, token: str | None, *, task, result, started: datetime,
                     prompt_text: str) -> dict:
        """结算：释放预占 → 按**实际**用量记账（同一把锁内写盘 + 索引）。

        实际费用高于预占 → 记录 BUDGET_OVERRUN 并熔断该执行器（不再启动新调用）。
        已发生的费用不得通过删账本/截断记录处理。
        """
        rec = self._make_record(task, result, started, prompt_text)
        async with self._lock:
            r = self._drop_reservation(token) if token else None
            reserved = float((r or {}).get("cost") or 0.0)
            rec["reserved_cost"] = reserved
            rec["status"] = "SETTLED"
            if reserved and rec["cost"] > reserved + 1e-9:
                rec["overrun"] = True
                self._overrun.add(rec["harness"])
                log.warning("BUDGET_OVERRUN %s：实际 %.6f > 预占 %.6f（已熔断该执行器）",
                            rec["harness"], rec["cost"], reserved)
            self._append(rec)
        return rec

    def pending(self) -> dict:
        """当前在途预占（供监控/证据用）。"""
        return {"count": len(self._reservations),
                "cost": round(sum(r["cost"] for r in self._reservations.values()), 6),
                "reservations": sorted(self._reservations.values(), key=lambda r: r["at"])}

    def pending_settlement(self) -> dict:
        """未结算的调用（SETTLEMENT_UNKNOWN）与风险额度。"""
        rows = [r for r in self.records if r.get("status") == "SETTLEMENT_UNKNOWN"]
        return {"count": len(rows), "risk_cost": round(sum(self._risk.values()), 6),
                "by_harness": self.reserved_risk(),
                "rows": [{"task_id": r.get("task_id"), "harness": r.get("harness"),
                          "risk_cost": r.get("risk_cost"), "reason": r.get("reason")}
                         for r in rows[-20:]]}

    # ---------- 对账（P2 补充要求） ----------
    def reconcile(self) -> dict:
        """账本文件 vs 内存汇总：重放账本，逐 (scope, period) 比对。

        `ok=False` 表示报表里的数字与账本对不上（并发写坏/手工改过账本/索引漏记），
        必须在交付前处理，不能把报表当结论。
        """
        store = _new_store()
        rows = 0
        bad_lines = 0
        if self.ledger.is_file():
            for line in self.ledger.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                    _accumulate(store, rec)
                    rows += 1
                except (json.JSONDecodeError, KeyError, TypeError):
                    bad_lines += 1
        diffs = []
        keys = set(store) | set(self.totals)
        for key in sorted(keys):
            want, got = store.get(key, {}), self.totals.get(key, {})
            for metric in ("cost", "calls", "input", "cached", "output"):
                a, b = float(want.get(metric, 0)), float(got.get(metric, 0))
                if abs(a - b) > 1e-6:
                    diffs.append({"scope": key[0], "period": key[1], "metric": metric,
                                  "ledger": round(a, 6), "memory": round(b, 6)})
        return {"ok": not diffs and not bad_lines, "ledger_rows": rows,
                "bad_lines": bad_lines, "memory_records": len(self.records),
                "diffs": diffs[:20]}

    def _warn_once(self, key: str, msg: str):
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg)

    # ---------- 记账 ----------
    def _make_record(self, task, result, started: datetime, prompt_text: str) -> dict:
        usage = result.usage
        if not usage:
            usage = {"input": estimate_tokens(prompt_text), "cached": 0,
                     "output": estimate_tokens(result.output or ""), "estimated": True}
        cost, peak = self.price(result.harness, usage, started)
        result.usage, result.cost = usage, cost
        return {"ts": started.isoformat(timespec="seconds"),
                "day": started.strftime("%Y-%m-%d"), "month": started.strftime("%Y-%m"),
                "task_id": task.id, "purpose": task.purpose, "project": task.project,
                "harness": result.harness, "model": self.pricing.get(result.harness, {}).get("model"),
                "input": usage["input"], "cached": usage["cached"], "output": usage["output"],
                "estimated": bool(usage.get("estimated")), "cost": cost, "currency": self.currency,
                "peak": peak, "ok": result.ok, "seconds": round(result.seconds, 1),
                "budget_mode": self.budget_mode(result.harness),
                "executor": result.harness,
                "truncated": bool(getattr(result, "truncated", False))}

    def _append(self, rec: dict) -> None:
        """写盘 + 索引（调用方必须已持 self._lock）。"""
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._index(rec)

    async def record(self, *, task, result, started: datetime, prompt_text: str) -> dict:
        """无预占的记账入口（保留给旧调用方；正常路径请走 reserve→settle）。"""
        rec = self._make_record(task, result, started, prompt_text)
        async with self._lock:
            self._append(rec)
        return rec

    # ---------- 报表 ----------
    def summary(self, period: str | None = None) -> dict:
        period = period or self.now().strftime("%Y-%m-%d")
        rows = {}
        for (scope, p), t in self.totals.items():
            if p == period:
                rows[scope] = {k: round(v, 4) if k == "cost" else int(v) for k, v in t.items()}
        est = defaultdict(int)
        for r in self.records:
            if period in (r["day"], r["month"]) and r["estimated"]:
                est[r["harness"]] += 1
                est["*"] += 1
        for h, n in est.items():
            if h in rows:
                rows[h]["estimated_calls"] = n
        return rows

    def by_purpose(self, period: str) -> dict:
        out = defaultdict(lambda: defaultdict(float))
        for r in self.records:
            if period in (r["day"], r["month"]):
                out[r["purpose"]]["cost"] += r["cost"]
                out[r["purpose"]]["calls"] += 1
        return {k: {"cost": round(v["cost"], 4), "calls": int(v["calls"])} for k, v in out.items()}

    def daily_series(self, days: int = 14) -> list[tuple[str, float, int]]:
        today = self.now().date()
        out = []
        for i in range(days - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            t = self.totals.get(("*", d), {})
            out.append((d, round(t.get("cost", 0.0), 4), int(t.get("calls", 0))))
        return out

    def to_markdown(self) -> str:
        now = self.now()
        day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
        cur = self.currency

        def table(rows):
            lines = [f"| 执行器 | 调用 | 输入 | 缓存命中 | 输出 | 费用 ({cur}) | 估算次数 |",
                     "|---|---|---|---|---|---|---|"]
            for h, r in sorted(rows.items(), key=lambda x: (x[0] != "*", -x[1].get("cost", 0))):
                lines.append(f"| {'**合计**' if h == '*' else h} | {r.get('calls', 0)} | {r.get('input', 0):,} | "
                             f"{r.get('cached', 0):,} | {r.get('output', 0):,} | {r.get('cost', 0):.4f} | "
                             f"{r.get('estimated_calls', 0)} |")
            return "\n".join(lines)

        b = self.budget
        g_day = self.totals.get(("*", day), {}).get("cost", 0.0)
        g_mon = self.totals.get(("*", month), {}).get("cost", 0.0)
        budget_line = (f"今日 {g_day:.2f} / {b.get('daily', '∞')} {cur} · "
                       f"本月 {g_mon:.2f} / {b.get('monthly', '∞')} {cur} · 超限策略: {b.get('on_exceed', 'block')}")
        pend = self.pending()
        pending_line = (f"在途预占：{pend['count']} 次 / {pend['cost']:.4f} {cur}"
                        "（只影响准入判断，未计入花费）" if pend["count"] else "在途预占：0")
        hard = sorted(n for n in self.pricing if self.budget_mode(n) == "hard")
        soft = sorted(n for n in self.pricing if self.budget_mode(n) == "soft")
        mode_line = (f"预算模式：硬约束 {', '.join(hard) or '-'}；"
                     f"软约束（无单次上界） {', '.join(soft) or '-'}")
        series = "\n".join(f"| {d} | {c:.4f} | {n} |" for d, c, n in self.daily_series())
        purpose = "\n".join(f"| {k} | {v['calls']} | {v['cost']:.4f} |" for k, v in self.by_purpose(month).items())
        return (f"# 💰 用量与成本\n> 更新于 {now.isoformat(timespec='seconds')} · 估算次数 = 拿不到真实 token、按字符估算的调用\n\n"
                f"**预算**：{budget_line}\n\n**{pending_line}**\n{mode_line}\n\n## 今日 {day}\n{table(self.summary(day))}\n\n"
                f"## 本月 {month}\n{table(self.summary(month))}\n\n"
                f"## 本月按用途\n| 用途 | 调用 | 费用 ({cur}) |\n|---|---|---|\n{purpose}\n\n"
                f"## 近 14 天\n| 日期 | 费用 ({cur}) | 调用 |\n|---|---|---|\n{series}\n")
