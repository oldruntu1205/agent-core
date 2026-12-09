"""进程超时 / 取消 / 进程树回收（P1-07）：python tests/test_process_lifecycle.py

覆盖：
  1. 超时后**孙进程**也必须停止写文件（旧实现只 kill 直接子进程，壳被杀、真身还在跑）
  2. 取消（CancelledError）后同样回收整棵树
  3. CLIAdapter 超时把"已回收进程树"写进错误信息，调用方能看出发生了什么
  4. 监督者登记表在结束后清空（服务关闭时不残留）

Windows 上回收走 Job Object（KILL_ON_JOB_CLOSE）或 taskkill /T；POSIX 走 killpg。
标记文件是否还在增长，是"有没有活着的写入者"的直接证据。
"""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.adapters.cli import CLIAdapter                 # noqa: E402
from core.models import Task                             # noqa: E402
from core.supervisor import ProcessSupervisor            # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SPAWN = os.path.join(HERE, "spawn_tree.py")


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        p = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                           capture_output=True, text=True)
        return str(pid) in (p.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def sizes(tmp):
    marker = os.path.join(tmp, "marker.txt")
    pidfile = os.path.join(tmp, "grand.pid")
    return marker, pidfile


def assert_frozen(marker, label):
    s1 = os.path.getsize(marker) if os.path.exists(marker) else 0
    time.sleep(0.8)
    s2 = os.path.getsize(marker) if os.path.exists(marker) else 0
    assert s1 == s2, f"{label}：标记文件仍在增长（{s1}→{s2}），还有活着的写入进程"


async def case_timeout_reaps_tree():
    tmp = tempfile.mkdtemp(prefix="proc_to_")
    try:
        marker, pidfile = sizes(tmp)
        sup = ProcessSupervisor()
        rec = await sup.run([sys.executable, SPAWN, marker, pidfile], timeout=1.2,
                            label="tree-timeout")
        assert rec.timed_out, rec
        assert rec.tree_reaped in ("job", "taskkill", "killpg"), rec.tree_reaped
        assert_frozen(marker, "超时")
        gpid = int(open(pidfile, encoding="utf-8").read().strip()) if os.path.exists(pidfile) else 0
        assert not pid_alive(gpid), f"孙进程 {gpid} 仍在运行"
        assert not sup.active, sup.active
        print(f"✅ 超时：进程树已回收（{rec.tree_reaped}），孙进程已退出，标记文件停止增长")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_cancel_reaps_tree():
    tmp = tempfile.mkdtemp(prefix="proc_cancel_")
    try:
        marker, pidfile = sizes(tmp)
        sup = ProcessSupervisor()
        task = asyncio.create_task(sup.run([sys.executable, SPAWN, marker, pidfile],
                                           timeout=None, label="tree-cancel"))
        await asyncio.sleep(0.8)
        assert os.path.exists(marker), "前置：子进程应已开始写标记"
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert_frozen(marker, "取消")
        gpid = int(open(pidfile, encoding="utf-8").read().strip()) if os.path.exists(pidfile) else 0
        assert not pid_alive(gpid), f"孙进程 {gpid} 仍在运行"
        assert not sup.active
        print("✅ 取消：CancelledError 上抛，进程树已回收，标记文件停止增长")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_cli_adapter_timeout():
    tmp = tempfile.mkdtemp(prefix="proc_cli_")
    try:
        marker, pidfile = sizes(tmp)
        a = CLIAdapter("slowcli", {"type": "cli", "timeout": 1.2,
                                   "cmd": [sys.executable, SPAWN, marker, pidfile]})
        r = await a.run(Task(prompt="hi"))
        assert r.ok is False, r
        assert "timeout" in (r.error or ""), r.error
        assert "进程树已回收" in (r.error or ""), r.error
        assert_frozen(marker, "CLI 超时")
        print(f"✅ CLIAdapter 超时：错误信息含回收证据（{r.error}）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def case_normal_exit_no_residue():
    tmp = tempfile.mkdtemp(prefix="proc_ok_")
    try:
        sup = ProcessSupervisor()
        rec = await sup.run([sys.executable, "-c",
                             "import subprocess,sys;subprocess.run([sys.executable,'-c','pass']);print('done')"],
                            timeout=20)
        assert rec.ok and "done" in rec.text(), rec
        assert not sup.active
        print("✅ 正常结束：输出与退出码正常，登记表清空")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    await case_timeout_reaps_tree()
    await case_cancel_reaps_tree()
    await case_cli_adapter_timeout()
    await case_normal_exit_no_residue()
    print("\n✅ 进程生命周期用例全部通过（超时/取消后残留进程 = 0）")


asyncio.run(main())
