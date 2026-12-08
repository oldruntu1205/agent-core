from abc import ABC, abstractmethod
from core.models import Task, Result

class Adapter(ABC):
    """所有 harness 的统一接口：核心层只认 run(task) -> Result"""
    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.timeout = cfg.get("timeout", 300)
        self.tags = cfg.get("tags", [])

    @abstractmethod
    async def run(self, task: Task, context: str = "") -> Result: ...

    async def health(self) -> bool:
        return True

    async def close(self):
        pass
