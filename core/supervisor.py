"""统一进程监督：创建 / 超时 / 取消 / 优雅终止 / 强制终止 / 进程树回收（P1-07）。

历史实现的问题（三处各写一套，且只杀直接子进程）：

  - core/adapters/cli.py：`proc.kill()` 只杀直接子进程。Windows 上配置项常是
    `codebuddy.cmd` / `npx` 这类**解释器壳**，真正干活的是孙进程；壳被杀、孙进程继续跑
    并继续写文件（就是"超时后测试进程残留"）。
  - core/team.py::_verify：`asyncio.wait_for` 超时后只等未来结束，不回收进程树。
  - core/adapters/acp.py::close：terminate 后 5s kill，仍是单进程。

回收策略（避免"按 PID 杀"误伤被复用的 PID）：

  - Windows：把子进程放进 **Job Object**，并设 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`。
    关掉 job 句柄时内核回收**整棵进程树**；超时则 `TerminateJobObject`。没有 PID 复用风险。
    ctypes 不可用时退回 `taskkill /T /F`（并在证据里标 `tree_reaped=taskkill`）。
  - POSIX：`start_new_session=True` + `killpg(pgid)`。

边界说明（写进证据）：这是**进程生命周期**管理，不是安全沙箱——它保证"任务结束后没有
后代残留"，但不会限制进程能写哪些路径。
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

log = logging.getLogger("supervisor")

GRACE_SECONDS = 3.0          # 优雅终止的宽限期；超时后强制回收整棵树


# ---------------------------------------------------------------- Windows Job Object
class _WindowsJob:
    """把一个进程及其后代装进 Job Object，close() 即回收整棵树。"""

    def __init__(self):
        self.handle = None
        self._terminate_job = None
        self._kernel = None
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel = k32
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.SetInformationJobObject.restype = ctypes.c_int
            k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                    ctypes.c_void_p, ctypes.c_uint32]
            k32.TerminateJobObject.restype = ctypes.c_int
            k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            self.handle = k32.CreateJobObjectW(None, None)
            if not self.handle:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
            if not self._set_kill_on_close():
                raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
        except Exception as e:                       # 非 Windows / 受限环境：退回 taskkill
            log.debug("Job Object 不可用（%s），退回 taskkill", e)
            self.handle = None

    def _set_kill_on_close(self) -> bool:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION（x64 布局）
        JOBOBJECT_BASIC_LIMIT_INFORMATION = type("JOB_BASIC", (ctypes.Structure,), {
            "_fields_": [("PerProcessUserTimeLimit", ctypes.c_int64),
                         ("PerJobUserTimeLimit", ctypes.c_int64),
                         ("LimitFlags", ctypes.c_uint32),
                         ("MinimumWorkingSetSize", ctypes.c_size_t),
                         ("MaximumWorkingSetSize", ctypes.c_size_t),
                         ("ActiveProcessLimit", ctypes.c_uint32),
                         ("Affinity", ctypes.c_size_t),
                         ("PriorityClass", ctypes.c_uint32),
                         ("SchedulingClass", ctypes.c_uint32)]})
        IO_COUNTERS = type("IO_COUNTERS", (ctypes.Structure,), {
            "_fields_": [(n, ctypes.c_uint64) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]})
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = type("JOB_EXT", (ctypes.Structure,), {
            "_fields_": [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                         ("IoInfo", IO_COUNTERS),
                         ("ProcessMemoryLimit", ctypes.c_size_t),
                         ("JobMemoryLimit", ctypes.c_size_t),
                         ("PeakProcessMemoryUsed", ctypes.c_size_t),
                         ("PeakJobMemoryUsed", ctypes.c_size_t)]})
        info = JOB_OBJECT_EXTENDED_LIMIT_INFORMATION()
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        return bool(self._kernel.SetInformationJobObject(
            self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)))

    def assign(self, pid: int) -> bool:
        if not self.handle:
            return False
        PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001
        PROCESS_QUERY_INFORMATION = 0x0400
        k32 = self._kernel
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        h = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_INFORMATION,
                            False, int(pid))
        if not h:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(self.handle, h))
        finally:
            k32.CloseHandle(h)

    def terminate(self) -> None:
        if self.handle:
            try:
                self._kernel.TerminateJobObject(self.handle, 1)
            except Exception:
                pass

    def close(self) -> None:
        if self.handle:
            try:
                self._kernel.CloseHandle(self.handle)     # KILL_ON_JOB_CLOSE → 回收整棵树
            except Exception:
                pass
            self.handle = None


# 供 ACP 这类"自己持有长连接管道、无法走 run() 的统一收口"的调用方复用 Job Object
WindowsJob = _WindowsJob


async def _run_quiet(args: list[str]) -> None:
    """跑一条短命令（taskkill 之类），失败不出声。"""
    try:
        p = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), 15)
    except (OSError, asyncio.TimeoutError, ValueError):
        pass


async def kill_tree(pid: int, *, force: bool = True) -> None:
    """按进程组回收整棵树。对已退出的 PID 是 no-op。

    POSIX 关键点：**不能用 `os.getpgid(pid)` 再 killpg**。超时路径里我们通常已经先
    SIGTERM 掉了直接子进程（会话首领），此时 `getpgid(pid)` 会抛 ProcessLookupError，
    于是整组从未被 kill —— 孙进程继续跑（CI 的 ubuntu job 实测到"标记文件仍在增长"）。
    我们的子进程一律 `start_new_session=True` 启动，**pgid 恒等于 pid**，直接 killpg(pid)。
    """
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
        await _run_quiet(args)
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _windows_creationflags() -> int:
    if os.name != "nt":
        return 0
    flags = 0
    for name in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= int(getattr(subprocess, name, 0) or 0)
    return flags


@dataclass
class ProcResult:
    exit: int | None = None
    out: bytes = b""
    err: bytes = b""
    seconds: float = 0.0
    timed_out: bool = False
    cancelled: bool = False
    killed: bool = False
    pid: int | None = None
    tree_reaped: str = ""          # "job" | "taskkill" | "killpg" | ""
    command: str = ""

    @property
    def ok(self) -> bool:
        return (not self.timed_out and not self.cancelled and not self.killed
                and self.exit == 0)

    def text(self) -> str:
        return self.out.decode("utf-8", "replace")

    def err_text(self) -> str:
        return self.err.decode("utf-8", "replace")


class ProcessSupervisor:
    """进程登记表 + 统一执行入口。Orchestrator 持有一个，adapter/team 共用。"""

    def __init__(self, grace: float = GRACE_SECONDS):
        self.grace = grace
        self._active: dict[int, str] = {}

    @property
    def active(self) -> dict[int, str]:
        return dict(self._active)

    async def run(self, cmd: list[str], *, cwd: str | None = None, stdin_data: bytes | None = None,
                  env: dict | None = None, timeout: float | None = 300,
                  merge_stderr: bool = False, label: str = "") -> ProcResult:
        """执行一条命令并保证回收。

        stdin_data=None → 接 DEVNULL（不继承父进程 stdin，避免子进程等输入挂死）。
        timeout=None → 不设超时（仅用于确定会自己结束的长任务）。
        CancelledError → 回收进程树后继续向上抛，让调用方感知取消。
        """
        t0 = time.time()
        rec = ProcResult(command=" ".join(str(c) for c in cmd))
        job = _WindowsJob() if os.name == "nt" else None
        stderr_target = asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=os.path.expanduser(cwd) if cwd else None,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=stderr_target, env=env,
                creationflags=_windows_creationflags(),
                start_new_session=(os.name != "nt"))
            rec.pid = proc.pid
            self._active[proc.pid] = label or str(cmd[0])
            if job is not None:
                job.assign(proc.pid)
            communicate = proc.communicate(stdin_data)
            if timeout:
                try:
                    out, err = await asyncio.wait_for(communicate, timeout)
                except asyncio.TimeoutError:
                    rec.timed_out = True
                    await self._terminate(proc, job, rec)
                    out, err = b"", b""
            else:
                out, err = await communicate
            rec.out, rec.err = out or b"", err or b""
            rec.exit = proc.returncode
        except asyncio.CancelledError:
            rec.cancelled = True
            if proc is not None:
                await self._terminate(proc, job, rec)
            raise
        except (OSError, ValueError) as e:
            rec.err = f"{type(e).__name__}: {e}".encode("utf-8", "replace")
            rec.exit = None
        finally:
            if proc is not None:
                await self._finish(proc, job, rec)
                self._active.pop(proc.pid, None)
            elif job is not None:
                job.close()
            rec.seconds = round(time.time() - t0, 3)
        return rec

    # ---------------- 终止 / 收尾 ----------------
    async def _terminate(self, proc, job, rec: ProcResult) -> None:
        """优雅终止 → 宽限 → 强制回收整棵树。"""
        rec.killed = True
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), self.grace)
            return                                    # 自己退了；后代交给 _finish
        except asyncio.TimeoutError:
            pass
        if job is not None:
            job.terminate()
            rec.tree_reaped = "job"
        elif proc.pid:
            await kill_tree(proc.pid, force=True)
            rec.tree_reaped = "taskkill" if os.name == "nt" else "killpg"
        try:
            await asyncio.wait_for(proc.wait(), self.grace)
        except asyncio.TimeoutError:
            log.warning("进程 %s 强制回收后仍未退出（可能僵死）", proc.pid)

    async def _finish(self, proc, job, rec: ProcResult) -> None:
        """收尾：无论子进程怎么结束，都保证它的后代不残留。"""
        if job is not None:
            job.close()                                # KILL_ON_JOB_CLOSE 回收整棵树
            rec.tree_reaped = rec.tree_reaped or "job"
        elif proc.pid:
            await kill_tree(proc.pid, force=True)
            rec.tree_reaped = rec.tree_reaped or ("taskkill" if os.name == "nt" else "killpg")
        # 显式关闭传输层：POSIX 上否则会在事件循环关闭后由 GC 触发
        # "RuntimeError: Event loop is closed"，污染门禁输出（不影响退出码，但会误导排障）
        try:
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        except Exception:
            pass
        try:
            await asyncio.sleep(0)                     # 让事件循环读回退出状态
        except Exception:
            pass

    async def shutdown(self) -> None:
        """服务关闭时回收所有还在跑的进程树。"""
        for pid in list(self._active):
            await kill_tree(pid, force=True)
        self._active.clear()
