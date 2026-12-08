import time, httpx
from .base import Adapter
from core.models import Task, Result
from core.usage import normalize_usage

class OpenAIHTTPAdapter(Adapter):
    """OpenAI 兼容接口（DeepSeek 等）"""
    async def run(self, task: Task, context: str = "") -> Result:
        t0 = time.time()
        msgs = ([{"role": "system", "content": context}] if context else []) + \
               [{"role": "user", "content": task.prompt}]
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(f"{self.cfg['base_url']}/chat/completions",
                    headers={"Authorization": f"Bearer {self.cfg['api_key']}"},
                    json={"model": self.cfg["model"], "messages": msgs})
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"]
            return Result(task.id, self.name, True, text, time.time() - t0,
                          usage=normalize_usage(data.get("usage")))
        except Exception as e:
            return Result(task.id, self.name, False, "", time.time() - t0, str(e))
