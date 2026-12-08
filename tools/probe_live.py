"""实测每个 harness 能否真正工作（不改配置、不写 Vault、不记费用账本）。

用法:
  python tools/probe_live.py                 # 测全部
  python tools/probe_live.py codex kiro      # 只测指定项
  python tools/probe_live.py --timeout 45    # 单项超时（秒）

测试强度分档（越往上越贵）:
  cli        : 真跑一次最小任务 —— 会消耗该工具的订阅额度/credits
  acp        : 只做 initialize + session/new 握手，不发 prompt —— 不触发模型调用，零成本
  http_openai: 真发一次最小请求 —— 无 key 时会直接 401

对 cli/acp：先按 config 里的 workdir 跑一次；若因 cwd 不存在而失败，再用一个真实目录重跑，
用于区分「工具本身不行」与「配置路径没建」。
"""
import argparse
import asyncio
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.models import Task                      # noqa: E402
from core.orchestrator import load_config        # noqa: E402
from core.adapters import build                   # noqa: E402
from core.adapters.acp import ACPAdapter          # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPT = "只回复 OK 两个字母，不要任何解释。"


def fake_task():
    return Task(prompt=PROMPT, purpose="probe")


def brief(text, n=220):
    t = (text or "").replace("\n", " ⏎ ").strip()
    return t if len(t) <= n else t[:n] + "…"


def is_cwd_error(err):
    e = (err or "").lower()
    return any(k in e for k in (
        "not a directory", "notadirectoryerror", "winerror 267",
        "目录名称无效", "no such file", "filenotfound", "系统找不到指定的路径",
    ))


async def probe_cli(name, cfg, timeout):
    """真跑一次。返回 (结论, 证据)"""
    a = build(name, cfg)
    a.timeout = timeout
    t0 = time.time()
    try:
        r = await a.run(fake_task())
        took = time.time() - t0
        if r.ok:
            return "可跑", f"{took:.1f}s · 输出: {brief(r.output)}"
        if is_cwd_error(r.error):
            return "cwd 阻塞", f"按配置 workdir 启动失败: {brief(r.error, 120)}"
        return "失败", f"{took:.1f}s · {brief(r.error, 200)}"
    except Exception as e:                                  # 子进程根本起不来
        msg = f"{type(e).__name__}: {e}"
        if is_cwd_error(msg):
            return "cwd 阻塞", f"按配置 workdir 启动失败: {brief(msg, 120)}"
        return "异常", brief(msg, 200)
    finally:
        await a.close()


async def probe_cli_with_fallback_dir(name, cfg, timeout, realdir):
    """cwd 阻塞时，换一个存在的目录再跑一次，区分配置问题 vs 工具问题"""
    c2 = dict(cfg)
    c2["workdir"] = realdir
    a = build(name, c2)
    a.timeout = timeout
    t0 = time.time()
    try:
        r = await a.run(fake_task())
        took = time.time() - t0
        if r.ok:
            return "可跑（是工作目录问题）", f"换 cwd={realdir} 后 {took:.1f}s 成功 · 输出: {brief(r.output)}"
        return "失败", f"换 cwd 后仍失败 {took:.1f}s · {brief(r.error, 200)}"
    except Exception as e:
        return "异常", brief(f"{type(e).__name__}: {e}", 200)
    finally:
        await a.close()


async def probe_acp(name, cfg, timeout, realdir=None):
    """只握手：initialize（+ session/new），不发 prompt，零模型成本"""
    c2 = dict(cfg)
    if realdir:
        c2["workdir"] = realdir
    a = build(name, c2)
    a.timeout = timeout
    t0 = time.time()
    try:
        await a._ensure()
        took = time.time() - t0
        caps = a.agent_caps or {}
        sid_note = ""
        try:
            sid = await a._new_session()
            sid_note = f" · session/new OK ({sid[:12]})"
        except Exception as e:
            sid_note = f" · session/new 失败: {brief(str(e), 90)}"
        return "可握手", f"{took:.1f}s · caps={list(caps)[:5]}{sid_note}"
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        if is_cwd_error(msg):
            return "cwd 阻塞", brief(msg, 140)
        return "失败", brief(msg, 200)
    finally:
        try:
            await a.close()
        except Exception:
            pass


async def probe_http(name, cfg, timeout):
    a = build(name, cfg)
    a.timeout = timeout
    key = cfg.get("api_key") or ""
    try:
        r = await a.run(fake_task())
        if r.ok:
            return "可跑", f"输出: {brief(r.output)}"
        return "失败", brief(r.error, 200)
    finally:
        await a.close()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*")
    ap.add_argument("--timeout", type=float, default=45)
    args = ap.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    logging.getLogger("acp").setLevel(logging.DEBUG)        # 看 ACP stderr，便于定位

    cfg_all = load_config()
    hs = cfg_all["harnesses"]
    names = args.names or list(hs)

    print(f"探测 {len(names)} 个 harness · 单项超时 {args.timeout:.0f}s · cwd 兜底目录 {ROOT}\n")
    rows = []
    for n in names:
        c = hs.get(n)
        if not c:
            rows.append((n, "?", "不存在", "config 里没有这个键"))
            continue
        typ = c.get("type")
        print(f"--- {n} ({typ}, enabled={c.get('enabled')}) ---")
        if typ in ("cli", "acp") and "cmd" not in c:
            verdict, ev = "未接线", "config 里没有 cmd（占位条目，无法测试）"
        elif typ == "http_openai" and not (c.get("api_key") or "").strip():
            verdict, ev = "阻塞", "未设置 api_key（环境变量为空）→ 请求必然 401"
        elif typ == "cli":
            verdict, ev = await probe_cli(n, c, args.timeout)
            if verdict == "cwd 阻塞":
                v2, e2 = await probe_cli_with_fallback_dir(n, c, args.timeout, ROOT)
                ev += f"\n                    ↳ 换目录重试: {v2} · {e2}"
        elif typ == "acp":
            verdict, ev = await probe_acp(n, c, args.timeout)
            if verdict == "cwd 阻塞":
                v2, e2 = await probe_acp(n, c, args.timeout, ROOT)
                ev = ev + f"\n                    ↳ 换目录重试: {v2} · {e2}"
        else:
            verdict, ev = await probe_http(n, c, args.timeout)
        print(f"    结论: {verdict} · {ev}\n")
        rows.append((n, typ, verdict, ev))

    print("\n" + "=" * 100)
    print(f"{'harness':14}{'type':12}{'结论':16}证据")
    print("-" * 100)
    for n, typ, v, ev in rows:
        first = ev.split("\n")[0]
        print(f"{n:14}{typ:12}{v:16}{first}")
    print("=" * 100)
    print("\n提示: cli 档会真实消耗订阅额度/credits；acp 档只握手、不调模型。")


if __name__ == "__main__":
    asyncio.run(main())
