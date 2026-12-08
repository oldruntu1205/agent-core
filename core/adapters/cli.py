import asyncio, os, shutil, time
from .base import Adapter
from core.models import Task, Result

class CLIAdapter(Adapter):
    """通用无头 CLI 适配器：Codex / OpenClaw / Hermes 等都可复用

    注意（2026-12-07 实测）：把多行 prompt 拼进 argv 时，Windows 上 codex 只收到第一行
    （实测三行标记只回第一行）。凡是命令支持从 stdin 读 prompt 的，配置里写
      prompt_via: stdin
    并把 {prompt} 从 cmd 里去掉（codex 用末尾的 "-" 表示读 stdin）。
    """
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
        t0 = time.time()
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd,
            stdin=asyncio.subprocess.PIPE if feed else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(feed), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return Result(task.id, self.name, False, "", time.time() - t0, "timeout")
        ok = proc.returncode == 0
        return Result(task.id, self.name, ok, out.decode(errors="ignore"),
                      time.time() - t0, None if ok else err.decode(errors="ignore")[-2000:])
