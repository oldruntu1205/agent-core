"""向量检索：embedding 客户端 + facts 索引

- Embedder：支持 Ollama 原生 /api/embed 和 OpenAI 兼容 /embeddings 两种协议
- FactIndex：按内容哈希增量更新，向量存本地 JSON；换模型自动重建
- 任何失败（服务没开、超时、返回格式不对）都只会让检索退回关键词模式，不会让任务失败
"""
import asyncio, hashlib, json, logging, math, os, time
from collections import OrderedDict
from pathlib import Path
import httpx

log = logging.getLogger("embed")
try:
    import numpy as np
except Exception:                 # 没装 numpy 就用纯 Python，几千条以内够用
    np = None


class EmbedError(Exception):
    pass


def normalize(v):
    n = math.sqrt(sum(x * x for x in v))
    if n == 0:
        raise EmbedError("embedding 全为 0")
    return [x / n for x in v]


class Embedder:
    def __init__(self, cfg: dict):
        self.protocol = cfg.get("protocol", "ollama")          # ollama | openai
        self.base_url = cfg.get("base_url", "http://127.0.0.1:11434").rstrip("/")
        self.model = cfg.get("model", "bge-m3")
        self.api_key = cfg.get("api_key", "")
        self.timeout = cfg.get("timeout", 20)
        self.batch = cfg.get("batch_size", 16)
        self.query_prefix = cfg.get("query_prefix", "")        # 部分模型（如 e5 系列）要求查询带前缀
        self.doc_prefix = cfg.get("doc_prefix", "")

    @property
    def tag(self) -> str:
        return f"{self.protocol}:{self.model}"

    async def _post(self, texts: list[str]) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        if self.protocol == "ollama":
            url, body = f"{self.base_url}/api/embed", {"model": self.model, "input": texts}
        else:
            url, body = f"{self.base_url}/embeddings", {"model": self.model, "input": texts}
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            r = await c.post(url, json=body, headers=headers)
            if r.status_code != 200:
                raise EmbedError(f"HTTP {r.status_code}: {r.text[:200]}")
            data = r.json()
        if self.protocol == "ollama":
            vecs = data.get("embeddings")
        else:
            items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
            vecs = [d.get("embedding") for d in items]
        if not isinstance(vecs, list) or len(vecs) != len(texts) or not all(isinstance(v, list) and v for v in vecs):
            raise EmbedError("返回的 embedding 数量或格式不对")
        return vecs

    async def embed(self, texts: list[str], query: bool = False) -> list[list[float]]:
        pre = self.query_prefix if query else self.doc_prefix
        out = []
        for i in range(0, len(texts), self.batch):
            chunk = [pre + t for t in texts[i:i + self.batch]]
            try:
                out += [normalize(v) for v in await self._post(chunk)]
            except EmbedError:
                raise
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                raise EmbedError(f"{type(e).__name__}: {e}") from e
        return out


def fact_text(meta: dict, body: str, limit: int = 1200) -> str:
    tags = ", ".join(str(t) for t in meta.get("tags") or [])
    return f"{meta.get('key', '')}: {body.strip()}" + (f"\n标签: {tags}" if tags else "")[:limit]


def digest(model_tag: str, text: str) -> str:
    return hashlib.sha1((model_tag + "\n" + text).encode("utf-8")).hexdigest()[:16]


class FactIndex:
    def __init__(self, embedder: Embedder, cfg: dict):
        self.e = embedder
        self.path = Path(os.path.expanduser(cfg.get("index_path", "data/facts_index.json")))
        self.fail_limit = cfg.get("failure_limit", 3)         # 连续失败几次后暂停
        self.cooldown = cfg.get("cooldown", 300)              # 暂停多少秒
        self.items: dict[str, dict] = {}                      # key -> {"h": 哈希, "v": 向量}
        self._mat = None
        self._keys: list[str] = []
        self._qcache: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._fails, self._paused_until = 0, 0.0
        self.last_error: str | None = None
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("model") == self.e.tag and isinstance(data.get("items"), dict):
                self.items = data["items"]
            else:
                log.info("索引的模型与配置不同，将重建")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning(f"索引文件损坏，将重建: {e}")

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"model": self.e.tag, "items": self.items}, ensure_ascii=False,
                                  separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- 熔断 ----------
    @property
    def available(self) -> bool:
        return time.time() >= self._paused_until

    def _ok(self):
        self._fails, self.last_error = 0, None

    def _fail(self, e: Exception):
        self._fails += 1
        self.last_error = f"{type(e).__name__}: {e}"
        if self._fails >= self.fail_limit:
            self._paused_until = time.time() + self.cooldown
            self._fails = 0
            log.warning(f"embedding 连续失败，{self.cooldown}s 内退回关键词检索（{self.last_error}）")
        else:
            log.warning(f"embedding 失败: {self.last_error}")

    # ---------- 同步 ----------
    async def sync(self, facts: list[tuple[dict, str]], force: bool = False) -> dict:
        """让索引与当前 facts 一致，只对新增/改动的条目调用 embedding"""
        async with self._lock:
            want = {m["key"]: fact_text(m, b) for m, b in facts if m.get("key")}
            if force:
                self.items = {}
            stale = [k for k in self.items if k not in want]
            todo = [k for k, t in want.items() if self.items.get(k, {}).get("h") != digest(self.e.tag, t)]
            stats = {"total": len(want), "embedded": 0, "removed": len(stale), "failed": 0}
            for k in stale:
                del self.items[k]
            if todo:
                try:
                    vecs = await self.e.embed([want[k] for k in todo])
                    for k, v in zip(todo, vecs):
                        self.items[k] = {"h": digest(self.e.tag, want[k]), "v": [round(x, 5) for x in v]}
                    stats["embedded"] = len(todo)
                    self._ok()
                except Exception as e:
                    stats["failed"] = len(todo)
                    self._fail(e)
            if stale or stats["embedded"]:
                self._mat = None
                self._save()
            return stats

    def needs_sync(self, facts: list[tuple[dict, str]]) -> bool:
        """比对内容哈希：新增、改动、删除任何一条都返回 True（哈希计算很便宜，不调用 embedding）"""
        want = {m["key"]: digest(self.e.tag, fact_text(m, b)) for m, b in facts if m.get("key")}
        return set(want) != set(self.items) or any(self.items[k]["h"] != h for k, h in want.items())

    # ---------- 查询 ----------
    async def _qvec(self, text: str):
        if text in self._qcache:
            self._qcache.move_to_end(text)
            return self._qcache[text]
        v = (await self.e.embed([text], query=True))[0]
        self._qcache[text] = v
        if len(self._qcache) > 256:
            self._qcache.popitem(last=False)
        return v

    def _matrix(self):
        if self._mat is None:
            self._keys = list(self.items)
            vs = [self.items[k]["v"] for k in self._keys]
            self._mat = np.asarray(vs, dtype="float32") if (np is not None and vs) else vs
        return self._mat

    async def search(self, query: str) -> dict[str, float] | None:
        """返回 {key: 余弦相似度}；不可用时返回 None（调用方应退回关键词）"""
        if not self.available or not self.items or not query.strip():
            return None
        try:
            q = await self._qvec(query[:2000])
        except Exception as e:
            self._fail(e)
            return None
        self._ok()
        mat = self._matrix()
        if np is not None and not isinstance(mat, list):
            if mat.shape[1] != len(q):
                log.warning("向量维度不一致，索引需要重建（python memctl.py reindex）")
                return None
            sims = (mat @ np.asarray(q, dtype="float32")).tolist()
        else:
            if mat and len(mat[0]) != len(q):
                return None
            sims = [sum(a * b for a, b in zip(v, q)) for v in mat]
        return dict(zip(self._keys, sims))
