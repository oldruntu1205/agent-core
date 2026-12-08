"""code 角色实测对比：同一道题分别交给 codex 与 kiro_acp，比「能不能真写出可跑的代码」。

用法: python tools/bench_code_role.py [--only codex|kiro]

判定不靠模型自述，靠三条硬证据：
  1. 目录里是否真的出现了 stats.py / test_stats.py
  2. 我们亲自跑一边 `python -m unittest`，看是否 OK
  3. 耗时 / 输出长度 / 是否出现权限被拒
"""
import argparse
import asyncio
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.models import Task                      # noqa: E402
from core.orchestrator import load_config         # noqa: E402
from core.adapters import build                   # noqa: E402

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, "projects", "_bench_code_role")

TASK = """在当前工作目录下只创建两个文件，不要建子目录：

1) stats.py：纯标准库实现
   - mean(values) 算术平均
   - median(values) 中位数（偶数个取中间两数平均）
   - stdev(values) 样本标准差（除以 n-1）；长度小于 2 抛 ValueError
   - 空列表传给任何一个函数都抛 ValueError
2) test_stats.py：用 unittest 写不少于 5 个用例，必须覆盖
   - 空列表抛 ValueError
   - 单元素 median
   - 偶数个元素的 median
   - stdev 的数值正确性（用 assertAlmostEqual）
   - mean 的正常输入

最后运行 `python -m unittest -v` 并把结果贴出来。不要修改当前目录以外的任何文件。"""


def prepare(name: str) -> str:
    d = os.path.join(BASE, name)
    os.makedirs(d, exist_ok=True)
    for f in ("stats.py", "test_stats.py"):
        p = os.path.join(d, f)
        if os.path.exists(p):
            os.remove(p)
    # codex 的 workspace-write 沙箱依赖 git 仓库：非 git 目录里 patch 会失败（实测）
    if not os.path.isdir(os.path.join(d, ".git")):
        subprocess.run(["git", "init", "-q"], cwd=d, capture_output=True)
    return d


def inspect(d: str) -> dict:
    files = sorted(f for f in os.listdir(d) if f.endswith(".py"))
    out = {"files": files, "has_module": "stats.py" in files, "has_test": "test_stats.py" in files,
           "tests": None, "tests_ok": None}
    if out["has_test"]:
        try:
            p = subprocess.run([sys.executable, "-m", "unittest", "-v"], cwd=d,
                               capture_output=True, text=True, timeout=90)
            txt = (p.stdout or "") + (p.stderr or "")
            out["tests"] = txt.strip().splitlines()[-1] if txt.strip() else ""
            out["tests_ok"] = p.returncode == 0 and "OK" in txt
        except subprocess.TimeoutExpired:
            out["tests"] = "unittest 超时"
            out["tests_ok"] = False
    return out


async def run_one(name: str, cfg: dict, prompt: str) -> dict:
    d = prepare(name)
    cfg = dict(cfg)
    cfg["workdir"] = d
    a = build(name, cfg)
    a.timeout = 600
    t0 = time.time()
    try:
        r = await a.run(Task(prompt=prompt, purpose="bench"))
        res = {"harness": name, "ok": r.ok, "seconds": round(time.time() - t0, 1),
               "out_len": len(r.output or ""), "error": (r.error or "")[:300], "usage": r.usage}
        res["denied"] = bool(re.search(r"reject|denied|not allowed|permission", (r.output or "") + (r.error or ""), re.I))
        res["out_head"] = re.sub(r"\s+", " ", (r.output or ""))[:200]
    except Exception as e:
        res = {"harness": name, "ok": False, "seconds": round(time.time() - t0, 1),
               "out_len": 0, "error": f"{type(e).__name__}: {e}", "usage": None, "denied": False}
    finally:
        try:
            await a.close()
        except Exception:
            pass
    res.update(inspect(d))
    res["dir"] = d
    return res


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["codex", "kiro"])
    args = ap.parse_args()

    cfg_all = load_config()
    hs = cfg_all["harnesses"]

    runs = []
    if args.only in (None, "codex"):
        c = dict(hs["codex"])   # 直接吃 config（已改 stdin + danger-full-access）
        runs.append(("codex", c))
    if args.only in (None, "kiro"):
        c = dict(hs["kiro_acp"])
        perm = dict(c.get("permission") or {})
        perm["allow_kinds"] = ["read", "search", "think", "fetch", "edit"]
        perm["allow_roots"] = [os.path.join(HOME, "projects")]
        perm["write_roots"] = [os.path.join(HOME, "projects")]
        c["permission"] = perm
        runs.append(("kiro_acp", c))

    print(f"bench 目录: {BASE}\n")
    rows = []
    for name, cfg in runs:
        print(f"--- 跑 {name} ---")
        r = await run_one(name, cfg, TASK)
        rows.append(r)
        print(f"    ok={r['ok']} {r['seconds']}s 文件={r['files']} 测试={r['tests']} "
              f"usage={r['usage']} 拒绝迹象={r['denied']}")
        if r.get("out_head"):
            print(f"    输出头: {r['out_head']}")
        if r["error"]:
            print(f"    error={r['error']}")
        print()

    print("=" * 92)
    print(f"{'执行器':10}{'完成':6}{'有模块':7}{'有测试':7}{'测试通过':9}{'耗时(s)':9}{'输出字数':9}备注")
    print("-" * 92)
    for r in rows:
        note = "有权限被拒迹象" if r["denied"] else ""
        if r["error"]:
            note += " err"
        print(f"{r['harness']:10}{str(r['ok']):6}{str(r['has_module']):7}{str(r['has_test']):7}"
              f"{str(r['tests_ok']):9}{r['seconds']:<9}{r['out_len']:<9}{note}")
    print("=" * 92)


asyncio.run(main())
