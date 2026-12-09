import time
import httpx

from .base import Adapter
from core.models import Task, Result
from core.usage import estimate_tokens, normalize_usage


class OpenAIHTTPAdapter(Adapter):
    """OpenAI 兼容接口（DeepSeek 等）。

    R2-P1-02 硬预算要求：HARD 模式必须"输入上限可校验 + 输出上限可强制执行"。
    这里的实现方式：

    - 输出：请求体带 `max_tokens`（取 `pricing.max_output_tokens` 或 `max_output_tokens`），
      并检查响应 `finish_reason == "length"` 时标记 `truncated`；
    - 输入：调用前用 `estimate_tokens` 估算，超过 `max_input_tokens` 直接拒绝（不发请求）；
    - 费用上界：由 UsageTracker 用同一组上限 × 单价（含峰值倍率）计算——两端读同一份配置，
      不会出现"预占按 A 算、请求按 B 发"的错配。
    """

    def _limit(self, key: str) -> int | None:
        pricing = self.cfg.get("pricing") or {}
        for v in (pricing.get(key), self.cfg.get(key)):
            try:
                if v is not None and int(v) > 0:
                    return int(v)
            except (TypeError, ValueError):
                continue
        return None

    def build_payload(self, task: Task, context: str = "") -> dict:
        msgs = ([{"role": "system", "content": context}] if context else []) + \
               [{"role": "user", "content": task.prompt}]
        body = {"model": self.cfg["model"], "messages": msgs}
        max_out = self._limit("max_output_tokens") or self._limit("max_completion_tokens")
        if max_out:
            body["max_tokens"] = max_out
        return body

    def input_over_cap(self, task: Task, context: str = "") -> str | None:
        cap = self._limit("max_input_tokens") or self._limit("max_prompt_tokens")
        if not cap:
            return None
        est = estimate_tokens((context or "") + task.prompt)
        if est > cap:
            return (f"budget_exceeded: input_tokens_over_cap "
                    f"(est={est} > cap={cap})")
        return None

    async def run(self, task: Task, context: str = "") -> Result:
        t0 = time.time()
        over = self.input_over_cap(task, context)
        if over:
            return Result(task.id, self.name, False, "", time.time() - t0, over)
        body = self.build_payload(task, context)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(f"{self.cfg['base_url']}/chat/completions",
                    headers={"Authorization": f"Bearer {self.cfg['api_key']}"},
                    json=body)
                r.raise_for_status()
                data = r.json()
                choice = (data.get("choices") or [{}])[0]
                text = (choice.get("message") or {}).get("content") or ""
                truncated = (choice.get("finish_reason") == "length")
            return Result(task.id, self.name, True, text, time.time() - t0,
                          usage=normalize_usage(data.get("usage")), truncated=truncated)
        except Exception as e:
            return Result(task.id, self.name, False, "", time.time() - t0, str(e))
