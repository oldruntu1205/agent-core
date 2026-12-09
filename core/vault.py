"""Obsidian 共享记忆。规范见 docs/obsidian-memory-spec.md

职责:
  1. 写入权限: 谁能写哪个目录（harness 只能写 agents/<自己>/，inbox 只许人工，人工笔记不可被覆盖）
  2. 原子写 + 单文件锁，避免多 agent 并发写坏文件
  3. 上下文注入: 用户画像 + 项目页 + 按相关度挑选的 facts，有字数预算
  4. 记忆沉淀: 从输出中解析 ```memory 块 → proposals/ → 审核后合并进 shared/facts/
  5. lint: 校验 frontmatter
"""
import asyncio, logging, os, re, time
from datetime import datetime, date, timedelta
from pathlib import Path
import httpx, yaml
from core.models import Task, Result
from core.context_policy import ContextPolicy, rank as rank_level
from core.embeddings import Embedder, FactIndex, fact_text

log = logging.getLogger("vault")

FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
MEM_RE = re.compile(r"```memory[ \t]*\r?\n(.*?)```", re.S)
SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{8,}|api[_-]?key\s*[:=]|password\s*[:=]|密码\s*[:：]|token\s*[:=]\s*\S{8,})", re.I)

CORE_DIRS = {"tasks", "plans", "shared", "proposals", "agents", "projects", "_system"}

REQUIRED = {
    "profile":  ["type", "source"],
    "project":  ["type", "project", "status"],
    "fact":     ["type", "key", "source", "status", "updated", "tags"],
    "decision": ["type", "id", "status", "created"],
    "proposal": ["type", "key", "source", "status", "created", "confidence"],
    "run":      ["type", "id", "source", "status", "created"],
    "task":     ["type", "id", "status"],
    "plan":     ["type", "plan_id", "status"],
    "memory":   ["type", "source"],
}
STATUS = {
    "fact": {"active", "stale", "superseded"},
    "proposal": {"pending", "approved", "rejected"},
    "run": {"done", "failed"},
    "project": {"active", "paused", "archived"},
    "decision": {"proposed", "accepted", "superseded"},
}

MEMORY_GUIDE = """## 记忆协议
如果本次任务中确认了值得长期保存的事实（用户偏好、项目约定、常用命令、已验证的结论），在回答最后追加一个代码块：
```memory
- key: project-x-test-cmd      # 小写英文/拼音 + 连字符，同一事实保持同一个 key
  text: project-x 的测试命令是 pytest -q
  tags: [project-x, test]
  confidence: 0.9              # 0~1，越确定越高
```
没有就不写。不确定的、一次性的、含密钥或密码的内容一律不写。"""

# —— 运行记录型事实的识别与过期 ——
# 这类内容（"某次验收通过""已创建文件"）一周后就过时，留着会稀释检索质量。
# 判据用"特征打分"而不是单条正则：命中运行记录特征加分，命中规则/约定特征减分。
EPHEMERAL_RE = [
    r"^审计结论", r"^本次", r"^该题", r"已创建", r"已生成", r"验收通过",
    r"一句话答案", r"审计\s*pass", r"tests?\s*(ok|通过)", r"共\s*\d+\s*字",
    r"implementation_status", r"未核实",
]
DURABLE_RE = [r"必须", r"规则", r"约定", r"命令是", r"位于", r"版本为", r"不得", r"应该", r"接口是"]


def looks_like_run_record(key: str, text: str) -> bool:
    """判断一条事实是不是"运行记录型"（该带 expires）。"""
    blob = f"{key or ''}\n{text or ''}".lower()
    score = sum(1 for p in EPHEMERAL_RE if re.search(p, blob))
    score -= 2 * sum(1 for p in DURABLE_RE if re.search(p, blob))
    return score >= 1



class PolicyError(PermissionError):
    pass


def parse_fm(text: str | None):
    """返回 (meta 或 None, body)"""
    if text is None:
        return None, ""
    m = FM_RE.match(text)
    if not m:
        return None, text
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return None, text
    return (meta if isinstance(meta, dict) else None), text[m.end():]


def dump_fm(meta: dict, body: str) -> str:
    meta = {k: v for k, v in meta.items() if v not in (None, [], "")}
    return "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body


def slug(s: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", str(s).strip().lower())
    return re.sub(r"-{2,}", "-", s).strip("-")[:60] or "untitled"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Vault:
    def __init__(self, cfg: dict, policy: ContextPolicy | None = None):
        self.cfg = cfg
        self.mode = cfg.get("mode", "fs")
        self.root = Path(os.path.expanduser(cfg["path"]))
        self.budget = cfg.get("context_budget", 6000)
        self.top_k = cfg.get("facts_top_k", 8)
        self.auto_merge = cfg.get("auto_merge_confidence")   # None = 全部人工审核
        self.policy = policy or ContextPolicy(legacy_inject=cfg.get("inject") or {})
        rc = cfg.get("retrieval") or {}
        self.min_sim = rc.get("min_similarity", 0.45)         # 余弦相似度低于它不算相关
        self.alpha = rc.get("vector_weight", 0.7)             # 混合得分里向量的权重，其余给关键词
        self.index = FactIndex(Embedder(rc["embedding"]), rc) if rc.get("mode") == "hybrid" else None
        self._facts_cache: tuple[float, list] | None = None
        self.facts_ttl = cfg.get("facts_cache_ttl", 20)       # 秒；Obsidian 里手工改的事实最迟这么久生效
        self._locks: dict[str, asyncio.Lock] = {}

    # ---------------- 底层 IO ----------------
    def _lock(self, rel: str) -> asyncio.Lock:
        return self._locks.setdefault(rel, asyncio.Lock())

    def _hdr(self):
        return {"Authorization": f"Bearer {self.cfg.get('rest_token', '')}"}

    async def _raw_read(self, rel: str) -> str | None:
        if self.mode == "rest":
            async with httpx.AsyncClient() as c:
                r = await c.get(f"{self.cfg['rest_url']}/vault/{rel}", headers=self._hdr())
                return r.text if r.status_code == 200 else None
        p = self.root / rel
        return p.read_text(encoding="utf-8") if p.is_file() else None

    async def _raw_write(self, rel: str, content: str):
        if self.mode == "rest":
            async with httpx.AsyncClient() as c:
                r = await c.put(f"{self.cfg['rest_url']}/vault/{rel}", content=content.encode("utf-8"),
                                headers={**self._hdr(), "Content-Type": "text/markdown"})
                r.raise_for_status()
            return
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, p)                    # 原子替换，Obsidian 不会读到半个文件

    async def list_notes(self, folder: str) -> list[str]:
        folder = folder.strip("/")
        if self.mode == "rest":
            async with httpx.AsyncClient() as c:
                r = await c.get(f"{self.cfg['rest_url']}/vault/{folder}/", headers=self._hdr())
                if r.status_code != 200:
                    return []
                return sorted(f"{folder}/{f}" for f in r.json().get("files", []) if f.endswith(".md"))
        d = self.root / folder
        if not d.is_dir():
            return []
        return sorted(p.relative_to(self.root).as_posix() for p in d.rglob("*.md"))

    # ---------------- 权限 ----------------
    def check(self, actor: str, rel: str, existing: dict | None = None) -> str:
        rel = rel.replace("\\", "/").lstrip("/")
        if ".." in Path(rel).parts or not rel.endswith(".md"):
            raise PolicyError(f"非法路径: {rel}")
        if actor == "human":
            return rel
        if rel.startswith("inbox/"):
            raise PolicyError("inbox/ 只允许人工写入")
        if existing and existing.get("source") == "human":
            raise PolicyError(f"{rel} 是人工笔记，{actor} 不能覆盖")
        if actor == "core" and rel.split("/")[0] in CORE_DIRS:
            return rel
        if actor not in ("core", "human") and rel.startswith(f"agents/{actor}/"):
            return rel
        raise PolicyError(f"{actor} 无权写入 {rel}")

    # ---------------- 读写 API ----------------
    async def read(self, rel: str) -> str:
        return await self._raw_read(rel) or ""

    async def read_note(self, rel: str):
        return parse_fm(await self._raw_read(rel))

    async def write(self, rel: str, content: str, actor: str = "core"):
        async with self._lock(rel):
            old_meta, _ = parse_fm(await self._raw_read(rel))
            rel = self.check(actor, rel, old_meta)
            await self._raw_write(rel, content)
            if rel.startswith("shared/facts/"):
                self._facts_cache = None

    async def append(self, rel: str, text: str, actor: str = "core"):
        async with self._lock(rel):
            old = await self._raw_read(rel) or ""
            self.check(actor, rel, parse_fm(old)[0] if old else None)
            await self._raw_write(rel, old + text)

    # ---------------- 上下文注入 ----------------
    async def _facts(self):
        if self._facts_cache and time.time() - self._facts_cache[0] < self.facts_ttl:
            return self._facts_cache[1]
        out = await self._load_facts()
        self._facts_cache = (time.time(), out)
        return out

    async def _load_facts(self):
        out, today = [], date.today().isoformat()
        for rel in await self.list_notes("shared/facts"):
            meta, body = await self.read_note(rel)
            if not meta or meta.get("type") != "fact" or meta.get("status") != "active":
                continue
            if meta.get("expires") and str(meta["expires"]) < today:
                continue
            out.append((meta, body.strip()))
        return out

    @staticmethod
    def _score(task: Task, meta: dict) -> int:
        tags = {str(t).lower() for t in meta.get("tags") or []}
        want = {t.lower() for t in task.tags} | ({task.project.lower()} if task.project else set())
        p = task.prompt.lower()
        s = 3 * len(tags & want) + sum(1 for t in tags if t and t in p)
        if str(meta.get("key", "")).lower() in p:
            s += 2
        if "global" in tags:
            s += 5
        return s

    @staticmethod
    def _query(task: Task) -> str:
        return ((f"项目 {task.project}\n" if task.project else "") + task.prompt.strip())[:1500]

    async def rank_facts(self, task: Task, top_k: int | None = None,
                         allowed_tags: set | None = None) -> list[dict]:
        """返回排序后的候选，每项含 key / text / kk / sim / score / level，便于调试。
        allowed_tags 非 None 时只保留带其中任意标签的事实（旧的标签级过滤，保留兼容）；
        跨信任域的过滤已统一交给 ContextPolicy（按 `level` 判定）。"""
        facts = await self._facts()
        if allowed_tags is not None:
            facts = [(m, b) for m, b in facts
                     if allowed_tags & {str(t).lower() for t in (m.get("tags") or [])}]
        sims = None
        if self.index is not None:
            if self.index.available and self.index.needs_sync(facts):
                await self.index.sync(facts)                # 只会 embed 新增或改动的
            sims = await self.index.search(self._query(task))
        rows = []
        for meta, body in facts:
            kw = self._score(task, meta)
            sim = sims.get(meta["key"]) if sims else None
            tags = [str(t).lower() for t in meta.get("tags") or []]
            is_global = "global" in tags
            if sims is None:                                # 向量不可用：与旧版行为一致
                if kw <= 0:
                    continue
                score = float(kw)
            else:
                if sim is None:                             # 刚改动、还没来得及建索引的事实：只能靠关键词
                    if kw <= 0:
                        continue
                    sim_part = 0.0
                else:
                    if sim < self.min_sim and kw <= 0:
                        continue
                    sim_part = max(sim, 0.0)
                score = self.alpha * sim_part + (1 - self.alpha) * min(kw / 8, 1.0) + (1.0 if is_global else 0.0)
            rows.append({"key": meta["key"], "text": body, "kw": kw, "sim": sim, "score": score,
                         "global": is_global, "tags": tags,
                         "level": self.policy.classify_fact(meta)})
        rows.sort(key=lambda r: -r["score"])
        return rows[:top_k or self.top_k]

    async def build_context_with_meta(self, task: Task, harness: str | None = None) -> tuple[str, str]:
        """拼注入上下文，返回 `(文本, 该文本的最高敏感级别)`。

        每个来源都独立过 ContextPolicy（用户画像 / 项目笔记 / facts / 显式笔记），
        **未知敏感度按最高级拒绝**。返回的级别让上游知道"这次注入把哪些级别的数据
        放进了 prompt"，从而能对下游派生载荷（依赖结果、审计材料）继续做同样的判定。
        """
        pol = self.policy
        parts: list[tuple[str, str, str]] = []      # (label, level, text)

        async def gate(rel: str, title: str) -> None:
            meta, body = await self.read_note(rel)
            if not body.strip():
                return
            lvl = pol.classify_note(rel, meta)
            ok = pol.allows_note(harness, rel, lvl)
            pol.note(harness, rel, lvl, ok,
                     "敏感度未知→拒绝" if lvl == "secret" else "")
            if ok:
                parts.append((rel, lvl, title + "\n" + body.strip()))

        await gate("shared/profile.md", "## 用户画像")
        if task.project:
            await gate(f"projects/{task.project}/index.md", f"## 项目 {task.project}")

        fact_lines, fact_level = [], "public"
        for r in await self.rank_facts(task):
            rel = f"shared/facts/{r['key']}.md"
            lvl = r.get("level") or pol.classify_fact({"key": r["key"], "tags": r.get("tags") or []})
            ok = pol.allows_note(harness, rel, lvl)
            pol.note(harness, rel, lvl, ok, "fact")
            if not ok:
                continue
            fact_lines.append(f"- [{r['key']}] {r['text'].strip()}")
            if rank_level(lvl) > rank_level(fact_level):
                fact_level = lvl
        if fact_lines:
            parts.append(("facts", fact_level, "## 相关事实\n" + "\n".join(fact_lines)))

        for n in task.context_notes:
            await gate(n, f"## 参考笔记 {n}")

        top = "public"
        for _label, lvl, _text in parts:
            if rank_level(lvl) > rank_level(top):
                top = lvl
        ctx = "\n\n".join(text for _label, _lvl, text in parts)
        if len(ctx) > self.budget:
            ctx = ctx[:self.budget] + "\n…（上下文已截断）"
        return (ctx + "\n\n" if ctx else "") + MEMORY_GUIDE, top

    async def build_context(self, task: Task, harness: str | None = None) -> str:
        """兼容旧调用：只要文本。"""
        ctx, _level = await self.build_context_with_meta(task, harness=harness)
        return ctx

    # ---------------- 结果落盘 ----------------
    async def save_result(self, task: Task, r: Result) -> str:
        day = datetime.now().strftime("%Y-%m-%d")
        run_rel = f"agents/{r.harness}/runs/{day}-{task.id}.md"
        title = task.prompt.strip().splitlines()[0][:60] if task.prompt.strip() else task.id
        status = "done" if r.ok else "failed"
        meta = {"type": "run", "id": task.id, "source": r.harness, "status": status,
                "created": now_iso(), "seconds": round(r.seconds, 1),
                "project": task.project, "tags": task.tags}
        if r.usage:
            meta.update({"tokens_in": r.usage["input"] + r.usage["cached"], "tokens_out": r.usage["output"],
                         "cost": r.cost, "usage_estimated": bool(r.usage.get("estimated"))})
        body = f"# {title}\n\n## 任务\n{task.prompt}\n\n## 输出\n{r.output or ''}\n"
        if r.error:
            body += f"\n## 错误\n{r.error}\n"
        await self.write(run_rel, dump_fm(meta, body))
        await self.write(f"tasks/{task.id}.md", dump_fm(
            {"type": "task", "id": task.id, "status": status, "harness": r.harness,
             "project": task.project, "updated": now_iso()},
            f"- [{'x' if r.ok else ' '}] {title} → [[{run_rel[:-3]}]]\n"))
        if r.ok:
            await self.extract_memories(task, r, run_rel)
        return run_rel

    # ---------------- 记忆沉淀 ----------------
    async def extract_memories(self, task: Task, r: Result, run_rel: str) -> list[str]:
        created = []
        for block in MEM_RE.findall(r.output or ""):
            try:
                items = yaml.safe_load(block) or []
            except yaml.YAMLError:
                log.warning(f"[{task.id}] memory 块不是合法 YAML，忽略")
                continue
            for it in items if isinstance(items, list) else [items]:
                if not isinstance(it, dict) or not it.get("key") or not it.get("text"):
                    continue
                text = str(it["text"]).strip()
                if SECRET_RE.search(text):
                    log.warning(f"[{task.id}] ⛔ 疑似包含密钥，丢弃: {it['key']}")
                    continue
                try:
                    conf = max(0.0, min(1.0, float(it.get("confidence", 0.5))))
                except (TypeError, ValueError):
                    conf = 0.5
                key = slug(it["key"])
                rel = f"proposals/{date.today().isoformat()}-{key}-{task.id}.md"
                meta = {"type": "proposal", "key": key, "source": r.harness, "status": "pending",
                        "created": now_iso(), "confidence": conf,
                        "tags": [str(t) for t in (it.get("tags") or [])],
                        "task_id": task.id, "from": f"[[{run_rel[:-3]}]]"}
                await self.write(rel, dump_fm(meta, text + "\n"))
                created.append(rel)
                log.info(f"[{task.id}] 📝 记忆提议 {key} (conf={conf})")
                if self.auto_merge is not None and conf >= self.auto_merge:
                    await self.approve(rel, reviewer="auto")
        return created

    async def approve(self, rel: str, reviewer: str = "human") -> str:
        meta, text = await self.read_note(rel)
        if not meta or meta.get("type") != "proposal" or meta.get("status") != "pending":
            raise ValueError(f"{rel} 不是待审核的提议")
        actor = "human" if reviewer == "human" else "core"
        key, text = meta["key"], text.strip()
        fact_rel = f"shared/facts/{key}.md"
        old, old_body = await self.read_note(fact_rel)
        ts = now_iso()
        if old:
            history = (old.get("history") or [])[-4:] + [
                {"date": str(old.get("updated", ""))[:10], "source": old.get("source"),
                 "text": old_body.strip()[:200]}]
            new = {**old,
                   "source": old.get("source") if old.get("source") == "human" else meta["source"],
                   "sources": list(dict.fromkeys((old.get("sources") or [old.get("source")]) + [meta["source"]])),
                   "tags": sorted(set(old.get("tags") or []) | set(meta.get("tags") or [])),
                   "confidence": meta["confidence"], "status": "active", "updated": ts,
                   "history": history}
        else:
            new = {"type": "fact", "key": key, "source": meta["source"], "sources": [meta["source"]],
                   "status": "active", "confidence": meta["confidence"],
                   "tags": meta.get("tags") or [], "created": ts, "updated": ts}
        # 运行记录型事实自动带过期时间（过期后 _load_facts 会跳过，不再注入）
        ttl = int(self.cfg.get("ephemeral_ttl_days", 0) or 0)
        if ttl > 0 and looks_like_run_record(key, text) and not new.get("expires"):
            new["expires"] = (date.today() + timedelta(days=ttl)).isoformat()
            log.info("⏳ %s 判定为运行记录型 → expires=%s", key, new["expires"])
        await self.write(fact_rel, dump_fm(new, text + "\n"), actor=actor)
        await self.write(rel, dump_fm({**meta, "status": "approved", "reviewed_by": reviewer,
                                       "reviewed_at": ts, "merged_into": f"[[{fact_rel[:-3]}]]"}, text + "\n"))
        log.info(f"✅ {key} 合并进 {fact_rel}（{reviewer}）")
        return fact_rel

    async def reject(self, rel: str, reason: str = "", reviewer: str = "human"):
        meta, text = await self.read_note(rel)
        if not meta or meta.get("status") != "pending":
            raise ValueError(f"{rel} 不是待审核的提议")
        await self.write(rel, dump_fm({**meta, "status": "rejected", "reviewed_by": reviewer,
                                       "reviewed_at": now_iso(), "reason": reason}, text))

    # ---------------- 校验 ----------------
    async def lint(self) -> list[tuple[str, str]]:
        issues = []
        for folder in ["shared", "projects", "agents", "tasks", "plans", "proposals"]:
            for rel in await self.list_notes(folder):
                meta, _ = await self.read_note(rel)
                if meta is None:
                    issues.append((rel, "缺少或无法解析 frontmatter"))
                    continue
                t = meta.get("type")
                if t not in REQUIRED:
                    issues.append((rel, f"未知 type: {t}"))
                    continue
                miss = [k for k in REQUIRED[t] if k not in meta]
                if miss:
                    issues.append((rel, f"缺少字段: {', '.join(miss)}"))
                if t in STATUS and meta.get("status") not in STATUS[t]:
                    issues.append((rel, f"status={meta.get('status')} 不在 {sorted(STATUS[t])}"))
                if t == "fact" and Path(rel).stem != meta.get("key"):
                    issues.append((rel, "fact 文件名必须等于 key"))
                if t == "fact" and not rel.startswith("shared/facts/"):
                    issues.append((rel, "fact 必须放在 shared/facts/"))
        return issues
