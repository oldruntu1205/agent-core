"""Web 控制台：REST API + 单页前端（web/index.html）

  python main.py serve        启动；手机访问需把 console.host 设为 0.0.0.0 并配置 token
"""
import asyncio, hmac, json, logging, os, re, socket, time
from datetime import datetime
from pathlib import Path
from core.approval import ApprovalDenied, ApprovalRequired, ApprovalStore
from core.models import Task
from core.planner import Planner
from core.sse_ticket import TicketError, TicketIssuer

log = logging.getLogger("console")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
NAME_RE = re.compile(r"[\w\u4e00-\u9fff-]{1,160}")       # 不含 . 和 /，杜绝路径穿越
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class APIError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _clip(s, n):
    s = s or ""
    return s if len(s) <= n else s[:n] + "…"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class ConsoleAPI:
    """与 Web 框架无关的业务层，便于测试"""

    def __init__(self, orch, planner: Planner | None = None, cfg: dict | None = None):
        self.o = orch
        self.cfg = cfg or {}
        self.planner = planner or Planner(orch)
        self.plans: dict[str, dict] = {}
        self.teams: dict[str, dict] = {}
        self._sse: set = set()          # 每个 SSE 连接一个队列
        self._sse_task = None
        self._sse_last = ""
        self.load_teams()            # 恢复最近的历史团队记录
        self._bg: set = set()
        self._started = time.time()
        self._pending_cache = (0.0, 0)
        self._mem_lock = asyncio.Lock()
        # R2-SEC-02：SSE 只认一次性票据；长期 token 不进 URL
        self.tickets = TicketIssuer(
            int(((self.cfg.get("console") or {}).get("sse_ticket_ttl")) or 30))
        # R2-SEC-01：人工审批链（状态机 + 绑定 + 一次性）
        self.approvals = ApprovalStore(self.cfg)

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    # ---------------- 状态 ----------------
    async def _pending_count(self) -> int:
        ts, n = self._pending_cache
        if time.time() - ts < 15:
            return n
        n = 0
        for rel in await self.o.vault.list_notes("proposals"):
            meta, _ = await self.o.vault.read_note(rel)
            if meta and meta.get("status") == "pending":
                n += 1
        self._pending_cache = (time.time(), n)
        return n

    async def status(self) -> dict:
        u = self.o.usage
        now = u.now()
        day = u.totals.get(("*", now.strftime("%Y-%m-%d")), {})
        mon = u.totals.get(("*", now.strftime("%Y-%m")), {})
        hs = []
        for n, a in self.o.adapters.items():
            c = a.cfg
            pricing = c.get("pricing") or {}
            hs.append({"name": n, "type": c.get("type"), "tags": list(a.tags),
                       "healthy": self.o.health.get(n), "running": self.o.running.get(n, 0),
                       "max_concurrency": c.get("max_concurrency", 2),
                       "billing": pricing.get("billing") or ("token" if pricing else "none")})
        return {"uptime": int(time.time() - self._started), "queue": self.o.queue.qsize(),
                "active": sum(1 for j in self.o.jobs.values() if j["status"] in ("queued", "running")),
                "harnesses": hs, "default": self.o.router.cfg.get("default"), "currency": u.currency,
                "today_cost": round(day.get("cost", 0.0), 4), "today_calls": int(day.get("calls", 0)),
                "month_cost": round(mon.get("cost", 0.0), 4),
                "budget": {"daily": u.budget.get("daily"), "monthly": u.budget.get("monthly")},
                "pending_proposals": await self._pending_count(),
                "backup": getattr(self, "_backup_last", None),
                "archive": self._archive_status()}

    def _archive_status(self) -> dict | None:
        """归档区体积/上限 + 备份预算（15s 缓存，避免每次轮询都遍历目录）。"""
        ts, cached = getattr(self, "_arch_cache", (0.0, None))
        if time.time() - ts < 15:
            return cached
        out = None
        try:
            from core.archive import report
            r = report(self.cfg)
            out = {"enabled": bool(r.get("enabled")),
                   "total_mb": r.get("total_mb", 0.0),
                   "cap_mb": r.get("cap_mb", 0.0),
                   "over_cap": bool(r.get("over_cap")),
                   "runs": r.get("runs", 0), "packs": r.get("packs", 0),
                   "evicted_count": r.get("evicted_count", 0),
                   "deliverables_mb": r.get("deliverables_mb", 0.0),
                   "backup_max_mb": r.get("backup_max_mb", 0.0)}
        except Exception:
            out = None
        self._arch_cache = (time.time(), out)
        return out

    # ---------------- 任务 ----------------
    @staticmethod
    def _job_view(j: dict, full: bool = False) -> dict:
        r = j.get("result")
        err = (r.error if r and r.error else None) or j.get("error")
        v = {"id": j["id"], "prompt": j["prompt"] if full else _clip(j["prompt"], 200),
             "status": j["status"], "harness": j.get("harness"), "requested": j.get("requested"),
             "project": j.get("project"), "source": j.get("source"), "created": j.get("created"),
             "finished": j.get("finished"), "seconds": round(r.seconds, 1) if r else None,
             "cost": r.cost if r else None, "error": err if full else (_clip(err, 200) if err else None)}
        if full:
            v["output"] = r.output if r else ""
            v["usage"] = r.usage if r else None
        else:
            v["preview"] = _clip(r.output, 240) if r else ""
        return v

    def list_tasks(self, limit: int = 50) -> list[dict]:
        jobs = sorted(self.o.jobs.values(), key=lambda j: j["created"], reverse=True)
        return [self._job_view(j) for j in jobs[:max(1, min(int(limit), 200))]]

    def get_task(self, tid: str) -> dict:
        j = self.o.jobs.get(tid)
        if not j:
            raise APIError(404, "任务不存在")
        return self._job_view(j, full=True)

    def _parse(self, body) -> tuple:
        if not isinstance(body, dict):
            raise APIError(400, "请求体必须是 JSON 对象")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise APIError(400, "prompt 不能为空")
        if len(prompt) > 20000:
            raise APIError(400, "prompt 过长（上限 20000 字）")
        h = body.get("harness") or None
        if h and h not in self.o.adapters:
            raise APIError(400, f"未知或未启用的 harness: {h}")
        project = str(body.get("project") or "").strip() or None
        if project and not NAME_RE.fullmatch(project):
            raise APIError(400, "project 只能包含字母、数字、中文、下划线和连字符")
        tags = body.get("tags") or []
        if isinstance(tags, str):
            tags = [t for t in re.split(r"[,，\s]+", tags) if t]
        return prompt, h, project, [str(t)[:40] for t in tags][:10]

    async def submit_task(self, body) -> dict:
        prompt, h, project, tags = self._parse(body)
        tid = await self.o.submit(Task(prompt=prompt, harness=h, project=project, tags=tags))
        return {"id": tid}

    # ---------------- 拆解计划 ----------------
    async def submit_plan(self, body) -> dict:
        prompt = self._parse(body)[0]
        pid = Task(prompt="").id
        entry = {"id": pid, "goal": prompt, "state": "planning", "plan": None, "error": None,
                 "created": datetime.now().isoformat(timespec="seconds")}
        self.plans[pid] = entry
        self._spawn(self._run_plan(entry))          # 规划本身也要调 LLM，放后台，接口立即返回
        return {"id": pid}

    async def _run_plan(self, e: dict):
        try:
            plan = await self.planner.make_plan(e["goal"])
            plan.id = e["id"]
            e["plan"], e["state"] = plan, "running"
            await self.planner.run(e["goal"], plan)
            ok = bool(plan.final and plan.final.ok)
            e["state"] = "done" if ok else "failed"
            if not ok:
                e["error"] = plan.final.error if plan.final else "没有生成最终结果"
        except Exception as ex:
            log.exception(f"[plan {e['id']}] 失败")
            e["state"], e["error"] = "failed", f"{type(ex).__name__}: {ex}"

    def _plan_view(self, e: dict) -> dict:
        p, subs, cost = e["plan"], [], 0.0
        if p:
            for s in p.subtasks.values():
                r = s.result
                cost += r.cost if r else 0.0
                subs.append({"id": s.id, "prompt": _clip(s.prompt, 300), "harness": s.harness,
                             "deps": s.deps, "status": s.status, "output": _clip(r.output, 1500) if r else "",
                             "error": r.error if r and r.error else None})
            # P2-01：单子任务时 plan.final **就是** subs[0].result 同一个对象，
            # 旧实现再 += final.cost 等于把唯一一次调用计费两次。按对象身份去重。
            if p.final and not any(p.final is s.result for s in p.subtasks.values()):
                cost += p.final.cost
        f = p.final if p else None
        return {"id": e["id"], "goal": _clip(e["goal"], 300), "state": e["state"], "created": e["created"],
                "error": e["error"], "subtasks": subs, "final": _clip(f.output, 8000) if f and f.ok else "",
                "cost": round(cost, 4)}

    def list_plans(self, limit: int = 30) -> list[dict]:
        self._trim_memory()
        es = sorted(self.plans.values(), key=lambda e: e["created"], reverse=True)
        return [self._plan_view(e) for e in es[:max(1, min(int(limit), 100))]]

    def get_plan(self, pid: str) -> dict:
        if pid not in self.plans:
            raise APIError(404, "计划不存在")
        return self._plan_view(self.plans[pid])

    # ---------------- 记忆审核 ----------------
    async def proposals(self) -> list[dict]:
        out = []
        for rel in await self.o.vault.list_notes("proposals"):
            meta, body = await self.o.vault.read_note(rel)
            if meta and meta.get("type") == "proposal" and meta.get("status") == "pending":
                out.append({"name": Path(rel).stem, "key": meta.get("key"), "source": meta.get("source"),
                            "confidence": meta.get("confidence"), "created": str(meta.get("created", "")),
                            "tags": meta.get("tags") or [], "text": body.strip()})
        return sorted(out, key=lambda x: x["created"], reverse=True)

    @staticmethod
    def _prop_rel(name: str) -> str:
        if not NAME_RE.fullmatch(name or ""):
            raise APIError(400, "提议名称不合法")
        return f"proposals/{name}.md"

    async def approve(self, name: str) -> dict:
        rel = self._prop_rel(name)
        async with self._mem_lock:
            try:
                fact = await self.o.vault.approve(rel, reviewer="human")
            except ValueError as e:
                raise APIError(409, str(e))
        self._pending_cache = (0.0, 0)
        return {"merged_into": fact}

    async def reject(self, name: str, body=None) -> dict:
        rel = self._prop_rel(name)
        reason = str((body or {}).get("reason") or "")[:500]
        async with self._mem_lock:
            try:
                await self.o.vault.reject(rel, reason)
            except ValueError as e:
                raise APIError(409, str(e))
        self._pending_cache = (0.0, 0)
        return {"ok": True}

    # ---------------- 团队模式 ----------------
    async def submit_team(self, body) -> dict:
        prompt = self._parse(body)[0]
        tid = Task(prompt="").id
        entry = {"id": tid, "goal": prompt, "state": "planning", "run": None,
                 "error": None, "created": datetime.now().isoformat(timespec="seconds")}
        self.teams[tid] = entry
        self._spawn(self._run_team(entry))       # 规划也要调模型，后台跑，接口立即返回
        return {"id": tid}

    async def _run_team(self, e: dict):
        from core.team import TeamRunner
        try:
            runner = TeamRunner(self.o, self.cfg.get("team") or {})
            e["state"] = "running"

            def _attach(r):                 # 运行中就把对象挂上，前端才能看到实时子任务状态
                e["run"] = r
                e["state"] = r.state

            run = await runner.run(e["goal"], run_id=e["id"], on_start=_attach)
            e["run"], e["state"] = run, run.state
            self._persist_team(e)          # 落盘，重启后可查
            self._trim_memory()            # P2-07：收敛历史记录（保护在跑/未落盘的）
            self.schedule_backup()         # 异步备份到私有仓库（繁忙时排队，不丢请求）
        except Exception as ex:
            log.exception(f"[team {e['id']}] 失败")
            e["state"], e["error"] = "failed", f"{type(ex).__name__}: {ex}"

    @staticmethod
    def _team_view(e: dict, full: bool = False) -> dict:
        if e.get("persisted"):                  # 重启后从磁盘恢复的记录
            return dict(e["persisted"])
        run, audit = e.get("run"), None
        live_state = (run.state if run else None) or e["state"]
        v = {"id": e["id"], "goal": _clip(e["goal"], 200), "state": live_state,
             "created": e["created"], "error": e.get("error")}
        if not run:
            return v
        a = run.audit or {}
        audit = {"verdict": a.get("verdict"), "harness": a.get("harness"),
                 "checklist": a.get("checklist") or [], "findings": a.get("findings") or [],
                 "deterministic_blockers": a.get("deterministic_blockers") or [],
                 "audit_failed": bool(a.get("audit_failed")),
                 "rounds": len(run.audit_history or [])}
        # P1-05：执行状态 / 质量验收 / 产物持久化 三个独立状态都暴露给调用方
        v.update({"cost": run.total_cost, "deliverable": run.deliverable,
                  "deliverable_path": run.deliverable_path,
                  "quality_state": run.quality_state,
                  "artifact_state": run.artifact_state,
                  "delivery_state": run.delivery_state(),
                  "delivery_blockers": run.all_blockers() if hasattr(run, "all_blockers") else list(run.delivery_blockers or []),
                  "cost_by_harness": run.cost_by_harness(),
                  "cost_by_role": run.cost_by_role(),
                  "acceptance": run.acceptance, "audit": audit,
                  "tasks": [{"id": t.id, "role": t.role, "harness": t.harness, "status": t.status,
                             "rounds": t.rounds, "needs_exec": t.needs_exec, "can_exec": t.can_exec,
                             "needs_write": t.needs_write, "can_write": t.can_write,
                             "verify_state": (t.verify_state() if hasattr(t, "verify_state")
                                              else None),
                             "verify": [{"cmd": v.get("cmd"), "exit": v.get("exit"),
                                         "ok": v.get("ok"), "state": v.get("state"),
                                         "round": v.get("round"),
                                         "tests_run": v.get("tests_run"),
                                         "tests_failed": v.get("tests_failed"),
                                         "tree_reaped": v.get("tree_reaped")}
                                        for v in (t.verify or [])],
                             "prompt": _clip(t.prompt, 160)} for t in run.tasks.values()]})
        v["final"] = _clip(run.final, 8000) if full else _clip(run.final, 300)
        if full:
            for d, t in zip(v["tasks"], run.tasks.values()):
                d["output"] = _clip(t.result.output, 2000) if t.result else ""
        return v

    def list_teams(self, limit: int = 30) -> list[dict]:
        self._trim_memory()
        es = sorted(self.teams.values(), key=lambda x: x["created"], reverse=True)
        return [self._team_view(e) for e in es[:max(1, min(int(limit), 100))]]

    # ---------------- 内存生命周期（P2-07） ----------------
    LIVE_STATES = ("planning", "running", "verifying", "auditing", "rework")

    def _trim_memory(self) -> dict:
        """把 plans/teams 的内存记录收敛到上限内。

        保护两类记录：**正在执行的**（state 属于 LIVE_STATES）与**尚未完成持久化的**
        （跑完但 team.json 还没落盘）。丢弃的都能从 deliverables/ 与 plans 报告重建。
        """
        c = self.cfg.get("console") or {}
        max_plans = int(c.get("max_plans", 200) or 200)
        max_teams = int(c.get("max_teams", 200) or 200)
        n1 = self._trim(self.plans, max_plans)
        n2 = self._trim(self.teams, max_teams, protect_unpersisted=True)
        if n1 or n2:
            log.info("内存记录收敛：plans -%d / teams -%d", n1, n2)
        return {"plans": n1, "teams": n2}

    def _trim(self, store: dict, limit: int, protect_unpersisted: bool = False) -> int:
        if limit <= 0 or len(store) <= limit:
            return 0
        removable = []
        for key, e in store.items():
            state = e.get("state")
            run = e.get("run")
            if state in self.LIVE_STATES:
                continue
            if run is not None and getattr(run, "state", None) in self.LIVE_STATES:
                continue
            if e.get("persisted"):
                removable.append((str(e.get("created") or ""), key))
                continue
            if protect_unpersisted and run is not None and not e.get("_persisted"):
                continue
            removable.append((str(e.get("created") or ""), key))
        removable.sort()
        n = 0
        for _created, key in removable[:max(0, len(store) - limit)]:
            store.pop(key, None)
            n += 1
        return n

    def get_team(self, tid: str) -> dict:
        if tid not in self.teams:
            raise APIError(404, "团队任务不存在")
        return self._team_view(self.teams[tid], full=True)

    def get_team_deliverable(self, tid: str) -> dict:
        """读交付物目录：列出文件 + 返回 deliverable.md / report.md 文本（有则给）。

        P2-06：交付物可能已经被体积治理压缩（.tar.gz）或淘汰。历史实现在这些情况下
        一律 404 + 一句提示，前端只能看到"不存在"，与"从未产出"无法区分。
        现在改为：能读就读（200 live）；读不到但**状态已知**就 200 + 结构化 archive 信息；
        只有确实没有任何记录时才 404。
        """
        e = self.teams.get(tid)
        if not e:
            raise APIError(404, "团队任务不存在")
        run = e.get("run")
        raw = (getattr(run, "deliverable_path", "") if run
               else (e.get("persisted") or {}).get("deliverable_path") or "")
        path = self._resolve_deliverable_path(raw, tid)
        if path and os.path.isdir(path):
            files, texts = [], {}
            for rel in ("deliverable.md", "report.md"):
                p = os.path.join(path, rel)
                if os.path.isfile(p):
                    files.append(rel)
                    with open(p, encoding="utf-8") as f:
                        texts[rel] = f.read()[:20000]
            tdir = os.path.join(path, "tasks")
            if os.path.isdir(tdir):
                files += [f"tasks/{n}" for n in sorted(os.listdir(tdir))]
            state = self._path_state(tid, path)
            return {"id": tid, "state": state, "path": path, "files": files, "texts": texts}

        info = self._archive_info(tid)
        if info:
            return {"id": tid, "state": info["state"], "path": None, "files": [], "texts": {},
                    "archive": info, "hint": info["hint"]}
        raise APIError(404, "该任务还没有交付物目录")

    def _path_state(self, tid: str, path: str) -> str:
        """区分 active / archived（未压缩归档）/ restored（解回后）三种"能读到"的状态。"""
        try:
            from core.archive import archive_root, load_manifest
            # Windows 上 realpath 会做大小写/8.3 短名的规范化；两边都过一遍再比较
            root = os.path.normcase(os.path.realpath(os.path.abspath(archive_root(self.cfg))))
            p = os.path.normcase(os.path.realpath(os.path.abspath(path)))
            if p.startswith(root + os.sep) or p == root:
                ent = (load_manifest(archive_root(self.cfg)).get(tid) or {})
                return "restored" if ent.get("status") == "restored" else "archived"
        except Exception:
            pass
        return "active"

    def _resolve_deliverable_path(self, raw: str, tid: str) -> str:
        """把记录里的路径解析成**当前**可用的目录；任何越出 deliverables 根的路径都忽略。

        R2-P2-06：优先用 Manifest / Run ID 解析（`<base>/<id>`、`archive/*/<id>`），
        最后才回退到记录里的绝对路径 —— 后者可能来自另一台机器，早已失效。
        """
        from core import paths as pathsec
        base = str(self._team_store_dir().resolve())
        candidates = [os.path.join(base, tid),
                      os.path.join(base, "archive", "*", tid),
                      raw]
        for cand in candidates:
            if not cand:
                continue
            try:
                if "*" in cand:
                    import glob
                    hits = sorted(glob.glob(cand))
                    if not hits:
                        continue
                    cand = hits[-1]
                safe = pathsec.assert_inside(base, cand, field="deliverable path")
            except pathsec.PathSecurityError:
                log.warning("交付物路径越出 deliverables 根，已忽略: %r", cand)
                continue
            if os.path.isdir(safe):
                return safe
        return ""

    def _archive_info(self, tid: str) -> dict | None:
        """压缩/淘汰/损坏状态：给前端一个可解释的结果，而不是裸 404。

        R2-P2-06：`corrupted` 必须显式报告完整性错误并**禁止**自动解压 ——
        读交付物绝不触发写入或解压（解压只由 `archivectl --restore` 显式执行）。
        """
        try:
            from core.archive import _sha256, archive_root, find_pack, load_manifest
            pk = find_pack(self.cfg, tid)
            ent = (load_manifest(archive_root(self.cfg)).get(tid) or {})
        except Exception:
            return None
        if pk:
            want = ent.get("sha256")
            if want:
                try:
                    got = _sha256(pk["path"])
                except OSError:
                    return {"state": "corrupted", "rel": pk["rel"],
                            "hint": "归档包不可读，完整性无法确认；禁止自动解压，请人工核对"}
                if got != want:
                    return {"state": "corrupted", "rel": pk["rel"], "expected": want,
                            "actual": got,
                            "hint": ("归档包 sha256 与账本不一致（可能损坏或被替换）；"
                                     "已禁止自动解压，请人工核对后处理")}
            return {"state": "packed", "rel": pk["rel"], "bytes": pk.get("bytes"),
                    "hint": (f"该交付物已归档压缩为 {pk['rel']}，"
                             f"运行 python tools/archivectl.py --restore {tid} 解出即可查看")}
        if ent.get("status") == "evicted":
            return {"state": "evicted", "tar": ent.get("tar"),
                    "hint": (f"该交付物已在归档治理中淘汰（记录保留），原始载荷可从 deliverables 的 "
                             f"git 提交 archive/{ent.get('tar') or tid} 恢复")}
        if ent.get("cleanup_blocked"):
            return {"state": "cleanup_blocked",
                    "reason": (ent.get("cleanup_blocked") or {}).get("reason"),
                    "hint": "归档残留清理被系统拦下（包与目录不一致），已转人工核对"}
        return None

    # ---------------- 用量 ----------------
    # ---------- 团队记录持久化 ----------
    def _team_store_dir(self):
        # cfg 可能是整份配置（含 team 段），也可能直接就是 team 段（测试）
        tc = self.cfg.get("team") if isinstance(self.cfg.get("team"), dict) else self.cfg
        d = (tc or {}).get("deliverables_dir") or "deliverables"
        return Path(os.path.expanduser(str(d)))

    def _persist_team(self, e: dict) -> None:
        """把完成的团队运行写到 deliverables/<id>/team.json，重启后可查"""
        try:
            if not e.get("run"):
                return
            base = self._team_store_dir() / e["id"]
            base.mkdir(parents=True, exist_ok=True)
            data = self._team_view(e, full=True)
            data.pop("persisted", None)
            (base / "team.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            e["_persisted"] = True        # 供 _trim_memory 判断"尚未完成持久化"
        except Exception:
            e["_persisted"] = False
            log.warning("团队记录落盘失败 %s", e.get("id"), exc_info=True)

    def load_teams(self, limit: int = 30) -> int:
        """启动时把最近的团队记录读回内存（只读快照，不再有 run 对象）

        三种落盘形态都扫，同 id **目录形态优先于旁挂**（避免重复/失真）：
          deliverables/<id>/team.json                    工作区
          deliverables/archive/<年>/<id>/team.json       归档未压缩
          deliverables/archive/<年>/<id>.team.json       体积治理压缩后的旁挂记录
        排序按记录里的 created（任务创建时间），不按文件 mtime —— 旁挂是后来生成的，
        按 mtime 排会把老任务排成新任务。
        """
        base = self._team_store_dir()
        if not base.is_dir():
            return 0
        ranked = []
        for rank, group in ((0, base.glob("*/team.json")),
                            (1, base.glob("archive/*/*/team.json")),
                            (2, base.glob("archive/*/*.team.json"))):
            for f in group:
                try:
                    v = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(v, dict):
                    continue
                tid = v.get("id") or (f.name[:-len(".team.json")]
                                      if f.name.endswith(".team.json") else f.parent.name)
                ranked.append((rank, f.stat().st_mtime, str(tid), v))
        ranked.sort(key=lambda x: (x[0], -x[1]))
        chosen: dict[str, dict] = {}
        for _rank, _mtime, tid, v in ranked:
            chosen.setdefault(tid, v)                   # 形态优先级高的先占位

        states = self._archive_states(base)
        rows = sorted(chosen.items(),
                      key=lambda kv: str(kv[1].get("created") or ""), reverse=True)[:limit]
        n = 0
        for tid, v in rows:
            if tid in self.teams:
                continue
            persisted = dict(v)
            if states.get(tid):                          # packed / evicted：前端与接口要能看出状态
                persisted["archive_state"] = states[tid]
            self.teams[tid] = {"id": tid, "goal": v.get("goal") or "",
                               "state": v.get("state") or "delivered",
                               "created": v.get("created") or "", "error": v.get("error"),
                               "run": None, "persisted": persisted}
            n += 1
        if n:
            log.info("恢复了 %d 条历史团队记录", n)
        return n

    @staticmethod
    def _archive_states(base) -> dict:
        try:
            from core.archive import load_manifest
            m = load_manifest(str(base / "archive"))
        except Exception:
            return {}
        return {rid: (e.get("status") or "") for rid, e in m.items() if e.get("status")}

    # ---------- deliverables 自动备份 ----------
    @staticmethod
    def _load_backup_mod():
        import importlib.util
        if getattr(ConsoleAPI, "_backup_mod", None) is not None:
            return ConsoleAPI._backup_mod
        path = Path(__file__).resolve().parent.parent / "tools" / "backup_deliverables.py"
        spec = importlib.util.spec_from_file_location("backup_deliverables", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ConsoleAPI._backup_mod = mod
        return mod

    def schedule_backup(self) -> None:
        """团队跑完后异步备份，不阻塞交付。

        P2-04：历史实现在"上一次备份还在跑"时直接 return —— 这次交付产生的变更就被
        静默丢掉了。现在改为**排队**：置 pending 标记，当前这轮结束后再跑一次（合并多次请求）。
        """
        bc = (self.cfg.get("team") or {}).get("backup") or {}
        if not bc.get("enabled"):
            return
        if getattr(self, "_backup_running", False):
            self._backup_pending = True
            log.info("上一次备份还没结束，本次请求已排队（结束后自动补跑一次）")
            return

        async def _do():
            self._backup_running = True
            rounds = 0
            try:
                while True:
                    rounds += 1
                    self._backup_pending = False
                    code = await self.run_backup()
                    if not self._backup_pending or rounds >= 3:
                        break
            finally:
                self._backup_running = False

        asyncio.create_task(_do())

    async def run_backup(self) -> int:
        """自动/手动备份的唯一入口：进程内用同一把 asyncio 锁串行，
        跨进程由 backup_deliverables 的 OS 文件锁保证（P2-05）。"""
        if getattr(self, "_backup_lock", None) is None:
            self._backup_lock = asyncio.Lock()
        async with self._backup_lock:
            try:
                mod = self._load_backup_mod()
                code = await asyncio.to_thread(mod.backup, self.cfg)
            except Exception:
                code = 1
                log.warning("deliverables 备份异常", exc_info=True)
            self._backup_last = {"code": int(code), "at": _now_iso(), "ok": int(code) == 0}
            if int(code) == 2:
                log.warning("deliverables 备份被安全闸门拦下（exit=2）："
                            "密钥命中或体积超限，先跑 python tools/archivectl.py --apply")
            elif int(code) == 3:
                log.info("deliverables 备份跳过：另一个备份进程正持锁")
            else:
                log.info("deliverables 备份结束（exit=%s）", code)
            return int(code)

    # ---------- SSE 实时推送 ----------
    def _sse_snapshot(self) -> str:
        items = self.list_teams(limit=30)
        return json.dumps({"type": "team", "items": items}, ensure_ascii=False, default=str)

    async def _sse_pump(self) -> None:
        """每秒比对一次团队快照，变了就推给订阅者"""
        while True:
            try:
                snap = self._sse_snapshot()
                if snap != self._sse_last:
                    self._sse_last = snap
                    for q in list(self._sse):
                        try:
                            q.put_nowait(snap)
                        except asyncio.QueueFull:
                            pass
            except Exception as e:
                if not getattr(self, "_sse_err_logged", False):
                    self._sse_err_logged = True
                    log.warning("SSE 快照失败（只报一次）: %s: %s", type(e).__name__, e)
            await asyncio.sleep(1)

    def start_events(self) -> None:
        if self._sse_task is None:
            self._sse_task = asyncio.create_task(self._sse_pump())

    async def sse_stream(self):
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        self._sse.add(q)
        try:
            yield "retry: 3000\n\n"
            yield f"data: {self._sse_snapshot()}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"      # 心跳，防代理断流
        finally:
            self._sse.discard(q)

    # ---------------- SSE 票据（R2-SEC-02） ----------------
    def issue_ticket(self, scope: str = "sse") -> dict:
        return self.tickets.issue(scope)

    # ---------------- 人工审批（R2-SEC-01） ----------------
    def approval_request(self, body: dict) -> dict:
        action = str((body or {}).get("action_type") or "").strip()
        target = str((body or {}).get("target") or "").strip()
        if not action or not target:
            raise APIError(400, "action_type / target 必填")
        rec = self.approvals.request(
            action_type=action, target=target,
            harness=str((body or {}).get("harness") or ""),
            scope=str((body or {}).get("scope") or ""),
            task_id=str((body or {}).get("task_id") or ""),
            ttl=int((body or {}).get("ttl") or 600),
            detail={"note": str((body or {}).get("note") or "")[:300]})
        return {"token": rec["token"], "state": rec["state"],
                "expires_at": rec["expires_at"], "action_type": action, "target": target}

    def approval_approve(self, token: str, body: dict | None = None) -> dict:
        approver = str((body or {}).get("approver") or "human")
        try:
            rec = self.approvals.approve(token, approver)
        except ApprovalDenied as e:
            raise APIError(409, str(e))
        return {"token": rec["token"], "state": rec["state"], "approver": rec["approver"]}

    def approval_reject(self, token: str, body: dict | None = None) -> dict:
        try:
            rec = self.approvals.reject(token, str((body or {}).get("approver") or "human"),
                                        str((body or {}).get("reason") or ""))
        except ApprovalDenied as e:
            raise APIError(409, str(e))
        return {"token": rec["token"], "state": rec["state"]}

    def approval_list(self, state: str | None = None) -> list[dict]:
        return self.approvals.list(state)
    def usage(self, period: str | None = None) -> dict:
        u = self.o.usage
        now = u.now()
        day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
        if period and not re.fullmatch(r"\d{4}-\d{2}(-\d{2})?", period):
            raise APIError(400, "period 格式应为 YYYY-MM 或 YYYY-MM-DD")
        return {"currency": u.currency, "day": period or day, "month": month,
                "today": u.summary(period or day), "this_month": u.summary(month),
                "by_purpose": u.by_purpose(month),
                "series": [{"day": d, "cost": c, "calls": n} for d, c, n in u.daily_series(14)],
                "budget": {k: u.budget.get(k) for k in ("daily", "monthly", "warn_ratio", "on_exceed")},
                "per_harness_budget": u.budget.get("per_harness") or {}}


# ---------------- FastAPI 绑定 ----------------
def check_token(header: str, token: str) -> bool:
    if not token:
        return True
    got = header[7:].strip() if header.startswith("Bearer ") else header.strip()
    return hmac.compare_digest(got.encode(), token.encode())


def create_app(cfg: dict):
    from contextlib import asynccontextmanager
    from fastapi import Body, FastAPI, Request
    from fastapi.responses import FileResponse, JSONResponse
    from core.orchestrator import Orchestrator

    token = (cfg.get("console") or {}).get("token") or ""
    # R2-SEC-04：企业模式下配置自检失败**拒绝启动**（不允许环境变量绕过）
    from core.config_guard import enforce_startup
    enforce_startup(cfg, logger=log)
    o = Orchestrator(cfg)
    api = ConsoleAPI(o, cfg=cfg)

    @asynccontextmanager
    async def lifespan(app):
        await o.start()
        api.start_events()          # 启动 SSE 推送泵
        yield
        await o.close()

    app = FastAPI(title="Agent Core", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.api = api

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            if request.url.path == "/api/events":
                # R2-SEC-02：SSE 只认一次性 ticket；**不再接受长期 token 出现在 URL**
                if request.query_params.get("token"):
                    return JSONResponse(
                        {"error": "token_in_url_forbidden",
                         "hint": "POST /api/events/ticket 取一次性票据后用 ?ticket="},
                        status_code=401)
                try:
                    api.tickets.consume(request.query_params.get("ticket", ""), "sse")
                except TicketError:
                    return JSONResponse({"error": "invalid_ticket"}, status_code=401)
            elif not check_token(request.headers.get("authorization", ""), token):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    @app.exception_handler(APIError)
    async def api_error(request, exc: APIError):
        return JSONResponse({"error": exc.msg}, status_code=exc.status)

    @app.get("/api/status")
    async def r_status():
        return await api.status()

    @app.get("/api/tasks")
    async def r_tasks(limit: int = 50):
        return api.list_tasks(limit)

    @app.post("/api/tasks")
    async def r_task_new(body: dict = Body(...)):
        return await api.submit_task(body)

    @app.get("/api/tasks/{tid}")
    async def r_task(tid: str):
        return api.get_task(tid)

    @app.get("/api/plans")
    async def r_plans(limit: int = 30):
        return api.list_plans(limit)

    @app.post("/api/plans")
    async def r_plan_new(body: dict = Body(...)):
        return await api.submit_plan(body)

    @app.get("/api/plans/{pid}")
    async def r_plan(pid: str):
        return api.get_plan(pid)

    @app.get("/api/proposals")
    async def r_props():
        return await api.proposals()

    @app.post("/api/proposals/{name}/approve")
    async def r_approve(name: str):
        return await api.approve(name)

    @app.post("/api/proposals/{name}/reject")
    async def r_reject(name: str, body: dict | None = Body(default=None)):
        return await api.reject(name, body)

    @app.get("/api/usage")
    async def r_usage(period: str | None = None):
        return api.usage(period)

    @app.get("/api/team")
    async def r_teams(limit: int = 30):
        return api.list_teams(limit)

    @app.post("/api/team")
    async def r_team_new(body: dict = Body(...)):
        return await api.submit_team(body)

    @app.get("/api/team/{tid}")
    async def r_team(tid: str):
        return api.get_team(tid)

    @app.post("/api/backup")
    async def r_backup():
        # 手动备份与自动备份共用 console.run_backup（同一把锁 + 同一份状态）
        code = await api.run_backup()
        return {"ok": code == 0, "exit": code}

    @app.post("/api/events/ticket")
    async def r_events_ticket():
        # 用 Authorization 头换一次性票据；票据只进 URL（短期、单次、作用域受限）
        return api.issue_ticket("sse")

    @app.post("/api/approvals/request")
    async def r_approval_request(body: dict = Body(...)):
        return api.approval_request(body)

    @app.get("/api/approvals")
    async def r_approvals(state: str | None = None):
        return {"items": api.approval_list(state)}

    @app.post("/api/approvals/{token}/approve")
    async def r_approval_approve(token: str, body: dict | None = Body(default=None)):
        return api.approval_approve(token, body)

    @app.post("/api/approvals/{token}/reject")
    async def r_approval_reject(token: str, body: dict | None = Body(default=None)):
        return api.approval_reject(token, body)

    @app.get("/api/events")
    async def r_events():
        from fastapi.responses import StreamingResponse
        return StreamingResponse(api.sse_stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no",
                                          "Connection": "keep-alive"})

    @app.get("/api/team/{tid}/deliverable")
    async def r_team_deliverable(tid: str):
        return api.get_team_deliverable(tid)

    @app.get("/")
    async def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))          # 不会真的发包，只为拿到本机出口 IP
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def resolve_bind(cfg: dict):
    """决定监听地址/端口：环境变量 > config.yaml > 默认本机。

    CONSOLE_HOST / CONSOLE_PORT 只影响「怎么暴露」，不改配置文件，便于临时切换与回退。
    非回环地址必须配 token（≥16 位），否则拒绝启动。
    """
    c = cfg.get("console") or {}
    host = (os.environ.get("CONSOLE_HOST") or c.get("host") or "127.0.0.1").strip()
    port = int(os.environ.get("CONSOLE_PORT") or c.get("port") or 8787)
    token = c.get("token") or ""
    if host not in LOOPBACK and len(token) < 16:
        raise SystemExit("⛔ 控制台对局域网开放时必须设置 token（至少 16 位）\n"
                         "   生成一个：python -c \"import secrets; print(secrets.token_urlsafe(24))\"\n"
                         "   写入 .env 的 CONSOLE_TOKEN（本机装一次即可）")
    return host, port, token


def serve(cfg: dict):
    import uvicorn
    host, port, token = resolve_bind(cfg)
    app = create_app(cfg)
    shown = lan_ip() if host in ("0.0.0.0", "::") else host
    print(f"\n  控制台：http://{shown}:{port}/" + (f"#t={token}" if token else "") +
          ("\n  （链接里带着 token，只在自己的设备上打开）" if token else "") + "\n")
    uvicorn.run(app, host=host, port=port, log_level="warning")
