"""ACP (Agent Client Protocol) 适配器
JSON-RPC 2.0 over stdio，每行一条消息。我方是 Client，harness 是 Agent。

流程: initialize → session/new → session/prompt (期间接收 session/update 流式通知,
      并响应 agent 发来的 session/request_permission / fs/read_text_file / fs/write_text_file)
"""
import asyncio, json, logging, os, shutil, time
from pathlib import Path
from typing import Callable
from .base import Adapter
from core.models import Task, Result
from core.usage import normalize_usage

log = logging.getLogger("acp")
PROTOCOL_VERSION = 1


class ACPError(Exception):
    pass


class ACPConnection:
    """管理一个 ACP agent 子进程和 JSON-RPC 收发"""

    def __init__(self, cmd, cwd, env, on_request, on_notification):
        self.cmd, self.cwd, self.env = cmd, cwd, env
        self.on_request, self.on_notification = on_request, on_notification
        self.proc = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._wlock = asyncio.Lock()

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            shutil.which(self.cmd[0]) or self.cmd[0], *self.cmd[1:], cwd=self.cwd, env={**os.environ, **self.env},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
        asyncio.create_task(self._read_loop())
        asyncio.create_task(self._drain_stderr())

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def _send(self, msg: dict):
        async with self._wlock:
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()

    async def request(self, method: str, params: dict, timeout: float | None = None):
        self._id += 1
        rid = self._id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict):
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self):
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                log.debug(f"非 JSON 输出: {line[:200]!r}")
                continue
            if "method" in msg and "id" in msg:            # agent → client 请求
                asyncio.create_task(self._answer(msg))
            elif "method" in msg:                          # 通知
                try:
                    self.on_notification(msg["method"], msg.get("params", {}))
                except Exception:
                    log.exception("notification handler error")
            elif "id" in msg:                              # 对我方请求的响应
                fut = self._pending.get(msg["id"])
                if fut and not fut.done():
                    if "error" in msg:
                        fut.set_exception(ACPError(msg["error"]))
                    else:
                        fut.set_result(msg.get("result"))
        for fut in self._pending.values():                 # 进程退出，全部失败
            if not fut.done():
                fut.set_exception(ACPError("agent process exited"))

    async def _answer(self, msg):
        try:
            result = await self.on_request(msg["method"], msg.get("params", {}))
            await self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except ACPError as e:
            code, text = e.args[0] if isinstance(e.args[0], tuple) else (-32603, str(e))
            await self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": code, "message": text}})
        except Exception as e:
            await self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})

    async def _drain_stderr(self):
        while self.proc and (line := await self.proc.stderr.readline()):
            log.debug(f"[stderr] {line.decode(errors='ignore').rstrip()}")

    async def close(self):
        if self.alive:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()


class ACPAdapter(Adapter):
    """通用 ACP 适配器：codex-acp / claude-code-acp / gemini --experimental-acp 等"""

    def __init__(self, name, cfg):
        super().__init__(name, cfg)
        self.workdir = os.path.expanduser(cfg.get("workdir", "~"))
        perm = cfg.get("permission", {})
        self.allow_kinds = set(perm.get("allow_kinds", ["read", "search", "think", "fetch"]))
        self.allow_roots = [Path(os.path.expanduser(p)).resolve()
                            for p in perm.get("allow_roots", [self.workdir])]
        # 写入白名单（默认 = 读白名单）。Vault 里建议只给 agents/<自己>/
        self.write_roots = [Path(os.path.expanduser(p)).resolve()
                            for p in perm.get("write_roots", perm.get("allow_roots", [self.workdir]))]
        self.reuse_session = cfg.get("reuse_session", False)
        self.conn: ACPConnection | None = None
        self.agent_caps: dict = {}
        self._init_lock = asyncio.Lock()
        self._buffers: dict[str, list[str]] = {}
        self._usage: dict[str, dict] = {}
        self._shared_session: str | None = None
        self.on_event: Callable[[str, dict], None] | None = None   # 外部可订阅流式事件

    # ---------- 生命周期 ----------
    async def health(self) -> bool:
        return shutil.which(self.cfg["cmd"][0]) is not None

    async def _ensure(self):
        async with self._init_lock:
            if self.conn and self.conn.alive:
                return
            self.conn = ACPConnection(self.cfg["cmd"], self.workdir, self.cfg.get("env", {}),
                                      self._handle_request, self._handle_notification)
            await self.conn.start()
            res = await self.conn.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True},
                                       "terminal": False},
            }, timeout=60)
            self.agent_caps = res.get("agentCapabilities", {})
            # 需要登录的 agent 会返回 authMethods；这里默认用第一个
            if res.get("authMethods") and self.cfg.get("auth_method"):
                await self.conn.request("authenticate", {"methodId": self.cfg["auth_method"]}, timeout=120)
            self._shared_session = None
            log.info(f"[{self.name}] ACP 已连接 v{res.get('protocolVersion')} caps={self.agent_caps}")

    async def _new_session(self) -> str:
        res = await self.conn.request("session/new", {"cwd": self.workdir,
                                                      "mcpServers": self.cfg.get("mcp_servers", [])}, timeout=60)
        return res["sessionId"]

    async def close(self):
        if self.conn:
            await self.conn.close()

    # ---------- 执行任务 ----------
    async def run(self, task: Task, context: str = "") -> Result:
        t0 = time.time()
        sid = None
        try:
            await self._ensure()
            if self.reuse_session:
                self._shared_session = self._shared_session or await self._new_session()
                sid = self._shared_session
            else:
                sid = await self._new_session()
            self._buffers[sid] = []
            prompt = ([{"type": "text", "text": context}] if context else []) + \
                     [{"type": "text", "text": task.prompt}]
            res = await self.conn.request("session/prompt", {"sessionId": sid, "prompt": prompt},
                                          timeout=self.timeout)
            stop = res.get("stopReason", "end_turn")
            out = "".join(self._buffers.pop(sid, []))
            ok = stop in ("end_turn", "max_tokens")
            # ACP 规范未强制返回 usage：优先取响应里的 usage / _meta.usage，其次取流式 usage 更新，都没有则由 Metered 估算
            usage = normalize_usage(res.get("usage") or (res.get("_meta") or {}).get("usage")) \
                or normalize_usage(self._usage.pop(sid, None))
            return Result(task.id, self.name, ok, out, time.time() - t0,
                          None if ok else f"stopReason={stop}", usage=usage)
        except asyncio.TimeoutError:
            if sid:
                await self.conn.notify("session/cancel", {"sessionId": sid})
            return Result(task.id, self.name, False, "".join(self._buffers.pop(sid, []) if sid else []),
                          time.time() - t0, "timeout (已发送 session/cancel)")
        except Exception as e:
            return Result(task.id, self.name, False, "", time.time() - t0, f"{type(e).__name__}: {e}")

    # ---------- agent → client 通知 ----------
    def _handle_notification(self, method, params):
        if method != "session/update":
            return
        sid, up = params.get("sessionId"), params.get("update", {})
        kind = up.get("sessionUpdate")
        if kind == "agent_message_chunk":
            c = up.get("content", {})
            if c.get("type") == "text":
                self._buffers.setdefault(sid, []).append(c["text"])
        elif kind == "tool_call":
            log.info(f"[{self.name}] 🔧 {up.get('title')} ({up.get('kind')}) {up.get('status', '')}")
        elif kind == "tool_call_update" and up.get("status") in ("completed", "failed"):
            log.info(f"[{self.name}]    ↳ {up.get('toolCallId')} {up['status']}")
        elif kind in ("usage_update", "usage"):
            u = up.get("usage") or up
            if isinstance(u, dict):
                self._usage[sid] = u            # 一般是累计值，取最后一次
        elif kind == "plan":
            steps = " | ".join(e.get("content", "") for e in up.get("entries", []))
            log.info(f"[{self.name}] 📋 {steps}")
        if self.on_event:
            self.on_event(kind, up)

    # ---------- agent → client 请求 ----------
    async def _handle_request(self, method, params):
        if method == "session/request_permission":
            return self._decide_permission(params)
        if method == "fs/read_text_file":
            p = self._check_path(params["path"])
            lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
            start = max((params.get("line") or 1) - 1, 0)
            end = start + params["limit"] if params.get("limit") else None
            return {"content": "".join(lines[start:end])}
        if method == "fs/write_text_file":
            p = self._check_path(params["path"], write=True)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(params["content"], encoding="utf-8")
            return None
        raise ACPError((-32601, f"method not supported: {method}"))

    def _in_roots(self, path, write=False) -> bool:
        p = Path(path).expanduser().resolve()
        roots = self.write_roots if write else self.allow_roots
        return any(p == r or r in p.parents for r in roots)

    def _check_path(self, path, write=False) -> Path:
        if not self._in_roots(path, write):
            log.warning(f"[{self.name}] ⛔ {'写' if write else '读'}越界: {path}")
            raise ACPError((-32000, f"path outside allowed roots: {path}"))
        return Path(path).expanduser().resolve()

    def _decide_permission(self, params):
        tc, opts = params.get("toolCall", {}), params.get("options", [])
        kind = (tc.get("kind") or "").strip()
        title = (tc.get("title") or "").lower()
        # 有些 agent（实测 kiro-cli 3.8.2）不发 kind，只给 title；
        # 直接当 other 会一律拒绝，导致"用户拒绝写入"这种假故障。按 title 推断。
        if not kind:
            if any(w in title for w in ("creat", "writ", "edit", "modif", "append", "patch")):
                kind = "edit"
            elif any(w in title for w in ("delet", "remov", "rm ")):
                kind = "delete"
            elif any(w in title for w in ("run", "execut", "command", "shell", "terminal")):
                kind = "execute"
            elif any(w in title for w in ("read", "open", "view", "list")):
                kind = "read"
            else:
                kind = "other"
        paths = [l.get("path") for l in tc.get("locations", []) if l.get("path")]
        writes = kind in ("edit", "delete", "move")
        allowed = kind in self.allow_kinds and all(self._in_roots(p, writes) for p in paths)
        want = ("allow_once", "allow_always") if allowed else ("reject_once", "reject_always")
        pick = next((o for w in want for o in opts if o.get("kind") == w), None)
        log.info(f"[{self.name}] 🔐 {tc.get('title', kind)} → {kind} / {'允许' if allowed else '拒绝'}")
        if not pick:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
