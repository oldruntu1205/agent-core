"""用量与成本统计 + 预算控制

- 每次调用记一行到 JSONL 账本（默认 data/usage.jsonl），启动时重放汇总
- 能拿到真实 token 的用真实值（DeepSeek API 返回 usage），拿不到的按字符估算并标记 estimated
- 价格按 harness 配置：基础价 + 可选高峰倍率（DeepSeek 高峰价 = 2 × 闲时价）
- 预算：全局 / 单 harness 的日、月费用上限，以及每日调用次数上限
"""
import asyncio, json, logging, os, re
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
        for scope in ("*", rec["harness"]):
            for period in (rec["day"], rec["month"]):
                t = self.totals[(scope, period)]
                t["cost"] += rec["cost"]
                t["calls"] += 1
                for k in ("input", "cached", "output"):
                    t[k] += rec[k]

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

    def check(self, harness: str):
        """调用前检查；超限时按 on_exceed 处理: block（拒绝）/ warn（只告警）"""
        now = self.now()
        day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
        warn_ratio = self.budget.get("warn_ratio", 0.8)
        for scope, period, limit, metric in self._limits(harness):
            if not limit:
                continue
            used = self.totals[(scope, day if period == "daily" else month)][metric]
            label = f"{'全局' if scope == '*' else scope} {'今日' if period == 'daily' else '本月'}" \
                    f"{'费用' if metric == 'cost' else '调用次数'}"
            unit = self.currency if metric == "cost" else "次"
            if used >= limit:
                shown = f"{used:.2f}" if metric == "cost" else f"{int(used)}"
                msg = f"{label}已达上限 {shown}/{limit} {unit}"
                if self.budget.get("on_exceed", "block") == "block":
                    raise BudgetExceeded(msg)
                self._warn_once(f"x:{scope}:{period}:{metric}:{day}", "⛔ " + msg + "（warn 模式，继续执行）")
            elif used >= limit * warn_ratio:
                self._warn_once(f"w:{scope}:{period}:{metric}:{day}",
                                f"⚠️ {label}已用 {used / limit:.0%}（{used:.2f}/{limit} {unit}）" if metric == "cost"
                                else f"⚠️ {label}已用 {int(used)}/{limit} {unit}")

    def _warn_once(self, key: str, msg: str):
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg)

    # ---------- 记账 ----------
    async def record(self, *, task, result, started: datetime, prompt_text: str) -> dict:
        usage = result.usage
        if not usage:
            usage = {"input": estimate_tokens(prompt_text), "cached": 0,
                     "output": estimate_tokens(result.output or ""), "estimated": True}
        cost, peak = self.price(result.harness, usage, started)
        result.usage, result.cost = usage, cost
        rec = {"ts": started.isoformat(timespec="seconds"),
               "day": started.strftime("%Y-%m-%d"), "month": started.strftime("%Y-%m"),
               "task_id": task.id, "purpose": task.purpose, "project": task.project,
               "harness": result.harness, "model": self.pricing.get(result.harness, {}).get("model"),
               "input": usage["input"], "cached": usage["cached"], "output": usage["output"],
               "estimated": bool(usage.get("estimated")), "cost": cost, "currency": self.currency,
               "peak": peak, "ok": result.ok, "seconds": round(result.seconds, 1)}
        async with self._lock:
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with self.ledger.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._index(rec)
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
        series = "\n".join(f"| {d} | {c:.4f} | {n} |" for d, c, n in self.daily_series())
        purpose = "\n".join(f"| {k} | {v['calls']} | {v['cost']:.4f} |" for k, v in self.by_purpose(month).items())
        return (f"# 💰 用量与成本\n> 更新于 {now.isoformat(timespec='seconds')} · 估算次数 = 拿不到真实 token、按字符估算的调用\n\n"
                f"**预算**：{budget_line}\n\n## 今日 {day}\n{table(self.summary(day))}\n\n"
                f"## 本月 {month}\n{table(self.summary(month))}\n\n"
                f"## 本月按用途\n| 用途 | 调用 | 费用 ({cur}) |\n|---|---|---|\n{purpose}\n\n"
                f"## 近 14 天\n| 日期 | 费用 ({cur}) | 调用 |\n|---|---|---|\n{series}\n")
