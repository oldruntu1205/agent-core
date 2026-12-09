import os
import shutil

from .base import Adapter
from core.models import Task, Result
from core.supervisor import ProcessSupervisor


class CLIAdapter(Adapter):
    """通用无头 CLI 适配器：Codex / OpenClaw / Hermes 等都可复用

    注意（2026-12-07 实测）：把多行 prompt 拼进 argv 时，Windows 上 codex 只收到第一行
    （实测三行标记只回第一行）。凡是命令支持从 stdin 读 prompt 的，配置里写
      prompt_via: stdin
    并把 {prompt} 从 cmd 里去掉（codex 用末尾的 "-" 表示读 stdin）。

    进程生命周期（P1-07）：统一交给 ProcessSupervisor —— 独立进程组 + Job Object，
    超时/取消时回收**整棵进程树**。历史实现只 `proc.kill()`，被杀的往往只是
    `codebuddy.cmd` 这层壳，真正的 node 孙进程还在跑并继续写文件。
    """

    def __init__(self, name, cfg):
        super().__init__(name, cfg)
        self.supervisor = ProcessSupervisor()

    async def health(self) -> bool:
        return shutil.which(self.cfg["cmd"][0]) is not None

    async def run(self, task: Task, context: str = "") -> Result:
        prompt = f"{context}\n\n# 任务\n{task.prompt}" if context else task.prompt
        via_stdin = (self.cfg.get("prompt_via") or "").lower() == "stdin"
        if via_stdin:
            cmd = [c for c in self.cfg["cmd"] if "{prompt}" not in c]
            feed = (prompt + "\n").encode("utf-8")
        else:
            cmd = [c.replace("{prompt}", prompt) for c in self.cfg["cmd"]]
            feed = None
        cmd[0] = shutil.which(cmd[0]) or cmd[0]      # Windows 下解析 codebuddy.cmd 等
        cwd = os.path.expanduser(self.cfg.get("workdir", "~"))
        rec = await self.supervisor.run(cmd, cwd=cwd, stdin_data=feed, timeout=self.timeout,
                                        label=f"cli:{self.name}")
        if rec.timed_out:
            return Result(task.id, self.name, False, "", rec.seconds,
                          f"timeout（进程树已回收: {rec.tree_reaped or 'n/a'}）")
        ok = rec.exit == 0
        return Result(task.id, self.name, ok, rec.text(), rec.seconds,
                      None if ok else rec.err_text()[-2000:])
