"""ACP (Agent Client Protocol) 适配器
JSON-RPC 2.0 over stdio，每行一条消息。我方是 Client，harness 是 Agent。

流程: initialize → session/new → session/prompt (期间接收 session/update 流式通知,
      并响应 agent 发来的 session/request_permission / fs/read_text_file / fs/write_text_file)

权限边界（P0-02，2026-12 L1 整改）：
  - `fs/read_text_file` 与 `fs/write_text_file` **各自独立授权**：历史实现只检查路径范围，
    于是只读 agent 可以直接发 `fs/write_text_file` 绕过 permission 流程写文件。
  - `write_roots` **默认空**（历史默认继承 allow_roots，等于读权限顺带给了写权限）。
  - 读/写/编辑/删除/移动/执行同一套语义：kind 必须在 allow_kinds 里，且写类 kind 还需要
    写能力（allow_kinds 里出现 edit/write）与落在 write_roots 内。
  - 缺参数、未知方法、未知 kind 一律 fail-closed（返回 JSON-RPC 错误/拒绝），不"猜一个默认值"。
  - 路径判定在 `resolve()`（解析符号链接 / Windows Junction）之后进行；Windows 上额外拒绝
    UNC/设备路径、大小写差异绕过。

⚠️ 边界声明：以上是**客户端侧授权**，它约束的是"我们允许 agent 通过 ACP 请求访问什么"。
它不是操作系统沙箱——agent 自己 fork 出来的进程可以绕过本适配器直接读写磁盘。
真正的隔离需要 OS 层（容器/受限用户/文件 ACL）。不得宣称本适配器可替代沙箱。
"""
import asyncio, json, logging, os, shutil, time
from pathlib import Path
from typing import Callable
from .base import Adapter
from core import paths as pathsec
from core.models import Task, Result
from core.supervisor import ProcessSupervisor
from core.usage import normalize_usage

log = logging.getLogger("acp")
PROTOCOL_VERSION = 1

# 写入/变更类工具 kind：需要写能力 + write_roots
WRITE_KINDS = {"edit", "write", "delete", "move", "append", "patch", "create"}
READ_KINDS = {"read", "search", "think", "fetch"}


class ACPError(Exception):
    pass


class ACPConnection:
    """管理一个 ACP agent 子进程和 JSON-RPC 收发"""

    def __init__(self, cmd, cwd, env, on_request, on_notification):
        self.cmd, self.cwd, self.env = cmd, cwd, env
        self.on_request, self.on_notification = on_request, on_notification
        self.proc = None
        self.job = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._wlock = asyncio.Lock()

    async def start(self):
        from core.supervisor import WindowsJob, _windows_creationflags
        self.proc = await asyncio.create_subprocess_exec(
            shutil.which(self.cmd[0]) or self.cmd[0], *self.cmd[1:], cwd=self.cwd, env={**os.environ, **self.env},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
            creationflags=_windows_creationflags(), start_new_session=(os.name != "nt"))
        self.job = WindowsJob() if os.name == "nt" else None
        if self.job is not None:
            self.job.assign(self.proc.pid)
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

    async def close(self, supervisor=None):
        """关闭连接并**回收整棵进程树**（P1-07：只 terminate 会留下孙进程）。"""
        from core.supervisor import kill_tree
        if self.proc is None:
            return
        if self.proc.returncode is None:
            try:
                self.proc.terminate()
            except (ProcessLookupError, OSError):
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                pass
        if self.job is not None:
            self.job.terminate()
            self.job.close()                  # KILL_ON_JOB_CLOSE → 整棵树
            self.job = None
        else:
            await kill_tree(self.proc.pid, force=True)
        try:
            await asyncio.wait_for(self.proc.wait(), 5)
        except (asyncio.TimeoutError, Exception):
            pass
        # 显式关闭子进程传输层：否则进程对象在事件循环关闭后才被 GC，
        # 会刷出 "Event loop is closed" 噪音（不影响功能，但污染门禁日志）
        try:
            transport = getattr(self.proc, "_transport", None)
            if transport is not None:
                transport.close()
        except Exception:
            pass


class ACPAdapter(Adapter):
    """通用 ACP 适配器：codex-acp / claude-code-acp / gemini --experimental-acp 等"""

    def __init__(self, name, cfg):
        super().__init__(name, cfg)
        self.workdir = os.path.expanduser(cfg.get("workdir", "~"))
        perm = cfg.get("permission", {})
        self.allow_kinds = {str(k).strip().lower()
                            for k in perm.get("allow_kinds", ["read", "search", "think", "fetch"])}
        self.allow_roots = [pathsec.resolve_user_path(p)
                            for p in perm.get("allow_roots", [self.workdir])]
        # 写入白名单默认**为空**（P0-02）：要写必须显式配置 write_roots，不再继承读范围。
        self.write_roots = [pathsec.resolve_user_path(p)
                            for p in (perm.get("write_roots") or [])]
        # 写能力 = 显式允许了某个写类 kind（edit/write/...）
        self.write_kinds = self.allow_kinds & WRITE_KINDS
        self.reuse_session = cfg.get("reuse_session", False)
        self.supervisor = ProcessSupervisor()
        self.conn: ACPConnection | None = None
        self.agent_caps: dict = {}
        self._init_lock = asyncio.Lock()
        self._buffers: dict[str, list[str]] = {}
        self._usage: dict[str, dict] = {}
        self._shared_session: str | None = None
        self.on_event: Callable[[str, dict], None] | None = None   # 外部可订阅流式事件

    # ---------- 权限语义 ----------
    def can_read(self) -> bool:
        return bool(self.allow_kinds & READ_KINDS)

    def can_write(self) -> bool:
        return bool(self.write_kinds) and bool(self.write_roots)

    def can_execute(self) -> bool:
        return "execute" in self.allow_kinds

    def _kind_allowed(self, kind: str) -> bool:
        kind = (kind or "").strip().lower()
        if not kind:
            return False                     # 未知 kind → 拒绝（fail-closed）
        if kind in WRITE_KINDS:
            return kind in self.allow_kinds and self.can_write()
        if kind in READ_KINDS:
            return kind in self.allow_kinds
        return kind in self.allow_kinds      # execute / other 等按显式白名单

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
                # 只声明我们**真的**会授权的文件能力（只读执行器别对外宣称能写）
                "clientCapabilities": {"fs": {"readTextFile": self.can_read(),
                                              "writeTextFile": self.can_write()},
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
            await self.conn.close(self.supervisor)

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
            # P2-03：max_tokens = 被截断，不是"完整成功"。判成功会让上层拿半截产物去交付。
            truncated = stop == "max_tokens"
            ok = stop == "end_turn"
            # ACP 规范未强制返回 usage：优先取响应里的 usage / _meta.usage，其次取流式 usage 更新，都没有则由 Metered 估算
            usage = normalize_usage(res.get("usage") or (res.get("_meta") or {}).get("usage")) \
                or normalize_usage(self._usage.pop(sid, None))
            err = None
            if truncated:
                err = "truncated: stopReason=max_tokens（输出可能不完整）"
            elif not ok:
                err = f"stopReason={stop}"
            return Result(task.id, self.name, ok, out, time.time() - t0, err,
                          usage=usage, truncated=truncated)
        except asyncio.TimeoutError:
            if sid:
                await self.conn.notify("session/cancel", {"sessionId": sid})
            await self._hard_cancel()
            return Result(task.id, self.name, False, "".join(self._buffers.pop(sid, []) if sid else []),
                          time.time() - t0, "timeout (已发送 session/cancel)")
        except Exception as e:
            return Result(task.id, self.name, False, "", time.time() - t0, f"{type(e).__name__}: {e}")

    async def _hard_cancel(self):
        """取消后若 agent 不配合，就回收进程树并让下次调用重连（P1-07：不留残进程）。"""
        if not self.cfg.get("kill_on_timeout", True):
            return
        grace = float(self.cfg.get("cancel_grace", 2.0))
        await asyncio.sleep(grace)
        if self.conn and self.conn.proc and self.conn.proc.returncode is None:
            log.warning("[%s] session/cancel 后进程仍存活 → 回收进程树", self.name)
            await self.supervisor_shutdown_conn()
        self._shared_session = None

    async def supervisor_shutdown_conn(self):
        if self.conn:
            await self.conn.close(self.supervisor)
            self.conn = None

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
            # 读请求**独立**授权：必须显式允许读，并落在 allow_roots 内
            if not self.can_read():
                log.warning("[%s] ⛔ 读能力未授权，拒绝 fs/read_text_file", self.name)
                raise ACPError((-32000, "read capability not granted"))
            p = self._check_path(params.get("path"), write=False)
            try:
                lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
            except (OSError, UnicodeDecodeError) as e:
                raise ACPError((-32001, f"read failed: {type(e).__name__}")) from e
            start = max(int(params.get("line") or 1) - 1, 0)
            end = start + int(params["limit"]) if params.get("limit") else None
            return {"content": "".join(lines[start:end])}
        if method == "fs/write_text_file":
            # 写请求**独立**授权：必须显式允许写类 kind + 配置 write_roots（默认空）
            if not self.can_write():
                log.warning("[%s] ⛔ 写能力未授权，拒绝 fs/write_text_file: %s",
                            self.name, params.get("path"))
                raise ACPError((-32000, "write capability not granted"))
            p = self._check_path(params.get("path"), write=True)
            content = params.get("content")
            if not isinstance(content, str):
                raise ACPError((-32602, "content must be a string"))
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            except OSError as e:
                raise ACPError((-32001, f"write failed: {type(e).__name__}")) from e
            return None
        # 未知方法一律拒绝（fail-closed），不返回 None 让 agent 以为成功
        log.warning("[%s] ⛔ 未支持的方法: %s", self.name, method)
        raise ACPError((-32601, f"method not supported: {method}"))

    def _in_roots(self, path, write=False) -> bool:
        """解析符号链接/Junction 之后判断是否仍在对应根内（读根/写根分开）。"""
        if not path:
            return False
        roots = self.write_roots if write else self.allow_roots
        try:
            return any(pathsec.is_inside(r, path) for r in roots)
        except (OSError, ValueError):
            return False

    def _check_path(self, path, write=False) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ACPError((-32602, "path is required and must be a non-empty string"))
        # Windows 设备/UNC 路径先挡掉（\\?\C:\...、\\\\server\\share 都能绕过普通前缀判断）
        raw = path.replace("/", "\\")
        if raw.startswith("\\\\") or raw.startswith("\\\\.\\") or raw.startswith("\\\\?\\"):
            log.warning(f"[{self.name}] ⛔ 设备/UNC 路径: {path}")
            raise ACPError((-32000, f"device or UNC path rejected: {path}"))
        if not self._in_roots(path, write):
            log.warning(f"[{self.name}] ⛔ {'写' if write else '读'}越界: {path}")
            raise ACPError((-32000, f"path outside allowed roots: {path}"))
        return Path(pathsec.resolve_user_path(path))

    def _decide_permission(self, params):
        tc, opts = params.get("toolCall", {}), params.get("options", [])
        kind = (tc.get("kind") or "").strip().lower()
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
        paths = [l.get("path") for l in (tc.get("locations") or []) if l.get("path")]
        writes = kind in WRITE_KINDS
        allowed = self._kind_allowed(kind) and all(self._in_roots(p, writes) for p in paths)
        want = ("allow_once", "allow_always") if allowed else ("reject_once", "reject_always")
        pick = next((o for w in want for o in opts if o.get("kind") == w), None)
        log.info(f"[{self.name}] 🔐 {tc.get('title', kind)} → {kind} / {'允许' if allowed else '拒绝'}"
                 f"（allow_kinds={sorted(self.allow_kinds)} write_roots={len(self.write_roots)} 个）")
        if not pick:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
