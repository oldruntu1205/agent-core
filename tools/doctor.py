"""本机 harness 体检：python tools/doctor.py [--json out.json] [--write-config PATH] [--no-login]

回答四个问题：
  1. 这台机器上哪些执行器真的能用（命令可达 + 健康检查通过 + 登录态）
  2. 它们具备什么能力（能不能执行命令、能不能写文件）—— 角色分派就靠这个
  3. 当前 team 装配在这台机上是否成立；不成立时给出替代方案
  4. 能否据此生成一份"本机能跑"的配置（--write-config）
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.orchestrator import load_config          # noqa: E402
from core.adapters import build                    # noqa: E402
from core.team import TeamRunner, DEFAULT_ROLE_REQ  # noqa: E402

LOGIN_PROBES = {
    "codex": [["codex", "login", "status"]],
    "gh": [["gh", "auth", "status"]],
}


def cmd_first(cfg):
    cmd = cfg.get("cmd") or []
    if not cmd:
        return None, False, False
    first = str(cmd[0])
    looks_abs = os.path.isabs(first) or (len(first) > 1 and first[1] == ":")
    return first, looks_abs, shutil.which(first)


async def probe_login(name: str) -> str:
    """登录态探测：只对已知有登录子命令的产品做，15s 超时，失败不影响主流程"""
    probes = LOGIN_PROBES.get(name)
    if not probes:
        return ""
    for cmd in probes:
        if not shutil.which(cmd[0]):
            continue
        try:
            argv = list(cmd)
            exe = shutil.which(argv[0]) or argv[0]
            low = exe.lower()
            if low.endswith(".ps1"):
                argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "& '" + exe + "' " + " ".join(argv[1:])]
            elif low.endswith((".cmd", ".bat")):
                argv = ["cmd", "/c", exe, *argv[1:]]
            p = await asyncio.create_subprocess_exec(
                *argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(), timeout=15)
            text = (out or b"").decode("utf-8", "replace").strip()
            low = text.lower()
            if not text:
                return "未知"
            if any(k in low for k in ("not logged", "not authenticated", "no account", "未登录")):
                return "未登录"
            if any(k in low for k in ("logged in", "logged-in", "已登录")) or p.returncode == 0:
                first = text.splitlines()[0][:40]
                return f"已登录（{first}）"
            return "未知"
        except Exception as e:
            return f"探测失败: {type(e).__name__}"
    return ""


async def probe(name, cfg, do_login=True):
    row = {"name": name, "type": cfg.get("type"), "enabled": bool(cfg.get("enabled")),
           "cmd": None, "found": None, "on_path": None, "abs_path": None,
           "healthy": None, "can_exec": None, "can_write": None, "login": ""}
    try:
        a = build(name, cfg)
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"
        return row
    try:
        row["healthy"] = await a.health()
    except Exception as e:
        row["healthy"] = False
        row["error"] = f"health: {e}"
    row["can_exec"] = TeamRunner.can_execute(a)
    row["can_write"] = TeamRunner.can_write(a)
    first, abs_path, on_path = cmd_first(cfg)
    if first:
        row.update({"cmd": first, "found": shutil.which(first) or first,
                    "on_path": bool(on_path), "abs_path": abs_path})
    try:
        await a.close()
    except Exception:
        pass
    if do_login:
        row["login"] = await probe_login(name)
    return row


def req_ok(req: dict, row: dict) -> bool:
    if not row.get("healthy", True):
        return False
    if req.get("exec") and not row.get("can_exec"):
        return False
    if req.get("write") and not row.get("can_write"):
        return False
    if req.get("exec") is False and row.get("can_exec"):
        return False
    if req.get("write") is False and row.get("can_write"):
        return False
    return True


def portable_cmd(cfg: dict, row: dict) -> list:
    """把绝对路径换成命令名（如果该命令在 PATH 上），否则原样保留"""
    cmd = list(cfg.get("cmd") or [])
    if not cmd:
        return cmd
    first = str(cmd[0])
    if row.get("on_path"):
        base = os.path.basename(first)
        if base.lower().endswith(".exe") or os.path.isabs(first):
            for cand in (os.path.splitext(base)[0], base):
                if shutil.which(cand):
                    cmd[0] = cand
                    break
    return cmd


def build_team(rows, orig_team: dict | None = None) -> tuple:
    """按本机可用性生成 team 装配。
    排序权重：① 原配置里点过名的优先（尊重人的选择）② 副作用小的优先 ③ 类型（http 快且便宜）"""
    usable = [r for r in rows if r["enabled"] and r["healthy"]]
    pure = [r["name"] for r in usable if not r["can_exec"] and not r["can_write"]]
    orig = orig_team or {}
    orig_workers = orig.get("workers") or {}
    TYPE_RANK = {"http_openai": 0, "cli": 1, "acp": 2}

    def purity(r):
        return (1 if r["can_exec"] else 0) + (1 if r["can_write"] else 0)

    roles = {}
    usable_names = {r["name"] for r in usable}
    for role, req in DEFAULT_ROLE_REQ.items():
        # 最小变更：原配置里的执行器本机都可用 → 原样保留（尊重人的偏好顺序）
        orig_names = list(orig_workers.get(role) or [])
        if orig_names and all(n in usable_names for n in orig_names):
            roles[role] = orig_names
            continue
        cand_rows = [r for r in usable if req_ok(req, r)]
        pref = set(orig_workers.get(role) or [])
        cand_rows.sort(key=lambda r: (0 if r["name"] in pref else 1,
                                      purity(r),
                                      TYPE_RANK.get(r["type"], 9),
                                      r["name"]))
        if cand_rows:
            roles[role] = [r["name"] for r in cand_rows][:2]
    def pick(slot):
        pref = orig.get(slot)
        names = [r["name"] for r in usable]
        if pref in names and pref in pure:
            return pref
        if pref in names:
            return pref
        return (pure or names or [None])[0]

    commander, auditor = pick("commander"), pick("auditor")
    team = {"commander": commander, "auditor": auditor, "workers": roles,
            "role_hints": {}, "role_fallback": {"needs_write": "office", "needs_exec": "code"},
            "deliverables_dir": "deliverables", "deliverables_keep": 20,
            "max_subtasks": 6, "audit": {"max_rework": 1, "require_evidence": True}}
    return team, usable


def write_config(cfg: dict, rows, team: dict, path: str) -> None:
    import yaml
    out = {"harnesses": {}}
    for k, v in cfg.items():
        if k not in ("harnesses",):
            out[k] = v
    out["team"] = team
    for r in rows:
        src = cfg["harnesses"][r["name"]]
        c = {k: v for k, v in src.items() if k != "cmd"}
        cmd = portable_cmd(src, r)
        if cmd:
            c = {"type": src.get("type"), "enabled": bool(r["enabled"] and r["healthy"]),
                 "cmd": cmd, **{k: v for k, v in src.items() if k not in ("type", "enabled", "cmd")}}
        else:
            c["enabled"] = bool(r["enabled"] and r["healthy"])
        out["harnesses"][r["name"]] = c
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 由 tools/doctor.py 生成 —— 本机配置，不要提交到仓库\n")
        f.write(f"# 生成时间：{__import__('datetime').datetime.now().isoformat(timespec='seconds')}\n")
        yaml.safe_dump(out, f, allow_unicode=True, sort_keys=False, width=120)



def _quote_cmd_item(x: str) -> str:
    x = str(x)
    if x and all(c.isalnum() or c in "-_./:=+" for c in x):
        return x
    return "'" + x.replace("'", "''") + "'"


def patch_config_text(text: str, cfg: dict, rows, team: dict) -> tuple:
    """按行改写，只动三处：每个 harness 的 enabled / cmd、team 段。
    - 保留原有注释、顺序、缩进风格
    - 保留原文件的换行符（CRLF/LF）
    """
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    changed = []

    def is_top(line: str) -> bool:
        return bool(line) and not line[0].isspace()

    def is_harness_head(line: str) -> bool:
        return line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":")

    # ---- 每个 harness 的 enabled / cmd ----
    for r in rows:
        name = r["name"]
        head = f"  {name}:"
        try:
            hs = lines.index(head)
        except ValueError:
            continue
        he = len(lines)
        for i in range(hs + 1, len(lines)):
            if is_top(lines[i]) or is_harness_head(lines[i]):
                he = i
                break
        want = "true" if (r["enabled"] and r["healthy"]) else "false"
        cmd = portable_cmd(cfg["harnesses"][name], r)
        touched = False
        i = hs + 1
        while i < he:
            ln = lines[i]
            st = ln.strip()
            if st.startswith("enabled:"):
                indent = ln[: len(ln) - len(ln.lstrip())]
                if ln.strip() != f"enabled: {want}":
                    lines[i] = f"{indent}enabled: {want}"
                    touched = True
            elif st.startswith("cmd:") and cmd:
                indent = ln[: len(ln) - len(ln.lstrip())]
                flow = indent + "cmd: [" + ", ".join(_quote_cmd_item(x) for x in cmd) + "]"
                if ln.strip() != flow.strip():
                    lines[i] = flow
                    touched = True
                # 删掉紧随其后的 - xxx 序列行
                j = i + 1
                while j < he and lines[j].strip().startswith("- "):
                    lines.pop(j)
                    he -= 1
            i += 1
        if touched:
            changed.append(name)

    # ---- team 段 ----
    try:
        ts = lines.index("team:")
    except ValueError:
        ts = None
    if ts is not None:
        te = len(lines)
        for i in range(ts + 1, len(lines)):
            if is_top(lines[i]):
                te = i
                break
        before = list(lines[ts:te])

        def set_kv(prefix: str, value: str):
            for i in range(ts + 1, te):
                ln = lines[i]
                if ln.startswith(prefix):
                    comment = ""
                    if "#" in ln:
                        comment = "   " + ln[ln.index("#"):]
                    lines[i] = f"{prefix} {value}{comment}"
                    return True
            return False

        set_kv("  commander:", team["commander"])
        set_kv("  auditor:", team["auditor"])

        # workers 子块：从 "  workers:" 到下一个 2 空格缩进的键
        ws = None
        for i in range(ts + 1, te):
            if lines[i].strip().startswith("workers:"):
                ws = i
                break
        if ws is not None:
            we = te
            for i in range(ws + 1, te):
                ln = lines[i]
                if ln.startswith("  ") and not ln.startswith("    ") and ln.strip() and not ln.strip().startswith("#"):
                    we = i
                    break
            for role, names in team["workers"].items():
                pat = re.compile(rf"^(    {re.escape(role)}:)\s*\[.*\]")
                hit = False
                for i in range(ws + 1, we):
                    m = pat.match(lines[i])
                    if m:
                        comment = ""
                        if "#" in lines[i]:
                            comment = "   " + lines[i][lines[i].index("#"):]
                        lines[i] = f"{m.group(1)} {names}{comment}"
                        hit = True
                        break
                if not hit:
                    lines.insert(we, f"    {role}: {names}")
                    we += 1
                    te += 1

        if lines[ts:te] != before:
            changed.append("team")

    return nl.join(lines), changed


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="把体检结果写成 JSON")
    ap.add_argument("--write-config", metavar="PATH", help="按体检结果生成一份本机配置")
    ap.add_argument("--no-login", action="store_true", help="跳过登录态探测（更快）")
    ap.add_argument("--apply", action="store_true",
                    help="把生成结果合并进 config.yaml（先备份；只改 enabled/cmd/team）")
    ap.add_argument("--dry-run", action="store_true", help="与 --apply 合用：只显示将改哪些，不落盘")
    args = ap.parse_args()

    cfg = load_config()
    team = cfg.get("team") or {}

    rows = []
    for name, c in cfg["harnesses"].items():
        rows.append(await probe(name, c, do_login=not args.no_login))

    print(f"{'harness':13}{'type':12}{'启用':6}{'健康':6}{'可执行':7}{'可写':6}{'命令来源':10}登录态")
    print("-" * 104)
    for r in rows:
        src = "绝对路径" if r.get("abs_path") else ("PATH" if r.get("on_path") else
                                                  ("未配置 cmd" if not r.get("cmd") else "未找到"))
        print(f"{r['name']:13}{str(r['type']):12}{str(r['enabled']):6}{str(r['healthy']):6}"
              f"{str(r['can_exec']):7}{str(r['can_write']):6}{src:10}{r.get('login','')}")

    usable = [r for r in rows if r["enabled"] and r["healthy"]]
    print(f"\n可用执行器：{len(usable)} / 启用 {sum(1 for r in rows if r['enabled'])} / 总数 {len(rows)}")

    print("\n=== team 装配 ===")
    problems = []
    for role, names in (team.get("workers") or {}).items():
        avail = [n for n in names if any(r["name"] == n and r["enabled"] and r["healthy"] for r in rows)]
        req = DEFAULT_ROLE_REQ.get(role, {})
        alt = [r["name"] for r in usable if req_ok(req, r) and r["name"] not in names]
        line = f"  {role:9} 配置={names} → 可用={avail or '无'}"
        if not avail:
            line += f"  ⚠️ 需要 {'+'.join(k for k, v in req.items() if v) or '任意'} 能力"
            if alt:
                line += f" → 建议 {alt[:2]}"
                problems.append((role, alt[:2]))
        print(line)

    for slot in ("commander", "auditor"):
        who = team.get(slot)
        ok = any(r["name"] == who and r["enabled"] and r["healthy"] for r in rows)
        if not ok:
            cand = [r["name"] for r in usable if not (r["can_exec"] or r["can_write"])] or [r["name"] for r in usable]
            problems.append((slot, cand[:2]))
            print(f"  {slot:9} 配置={who} → 不可用 → 建议 {cand[:2]}")
        else:
            print(f"  {slot:9} 配置={who} → 可用")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"harnesses": rows, "usable": [r["name"] for r in usable],
                       "team": team, "problems": [{"slot": s, "suggest": c} for s, c in problems]},
                      f, ensure_ascii=False, indent=2)
        print(f"\n已写入 {args.json}")

    if args.write_config:
        gen_team, _ = build_team(rows, team)
        write_config(cfg, rows, gen_team, args.write_config)
        print(f"\n已生成配置：{args.write_config}")
        print(f"  commander={gen_team['commander']} auditor={gen_team['auditor']}")
        print(f"  workers={gen_team['workers']}")
        if os.path.abspath(args.write_config) == os.path.abspath("config.yaml"):
            print("  ⚠️ 覆盖了 config.yaml（原文件请自行备份）")

    if args.apply or args.dry_run:
        from datetime import datetime
        from pathlib import Path
        gen_team, _ = build_team(rows, team)
        text = Path("config.yaml").read_text(encoding="utf-8")
        patched, changed = patch_config_text(text, cfg, rows, gen_team)
        print(f"\n=== 合并计划（{len(changed)} 处）===")
        print("  " + ", ".join(changed))
        print(f"  team: commander={gen_team['commander']} auditor={gen_team['auditor']}")
        print(f"  workers={gen_team['workers']}")
        if args.dry_run:
            print("\n（dry-run：未写入）")
        else:
            bak = f"config.yaml.bak_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            Path(bak).write_text(text, encoding="utf-8")
            Path("config.yaml").write_text(patched, encoding="utf-8")
            print(f"\n✅ 已合并进 config.yaml；备份：{bak}")
            print("   回滚：复制备份回去即可（config.yaml 是纯文本，无副作用）")

    print("\n⚠️ 这台机器上 team 装配不完整：%d 处需要替代" % len(problems)
          if problems else "\n✅ 这台机器上 team 装配成立")


if __name__ == "__main__":
    asyncio.run(main())
