"""Per-client vector + BM25 indexes for client memory.

One directory per client, ``<root>/<client_id>/index/``:
    index.faiss   faiss.IndexFlatIP over L2-normalised vectors (score = cosine)
    chunks.json   [{"chunk_id", "session_id", "text"}] in index row order
    meta.json     {"format", "embedding_provider", "embedding_model", "dim", "count"}
P2 adds the client's FACT index in ``<root>/<client_id>/facts/index/`` (same files;
rows are {"fact_id", "session_id", "text"}), with its own ``.save-*``/``.prev-*`` inside
``facts/`` -- so the chunk index's recovery (which scans ``<client_id>/``) and the fact
index's (which scans ``<client_id>/facts/``) never see each other's leftovers, and
deleting ``<root>/<client_id>/`` removes both.

Deliberately NOT a VectorStoreManager: it has no get_all_documents / as_retriever,
so nothing written for the main index (BM25 builders, edge builders, health) can be
handed one by mistake. It is reachable only through app.state.memory_index.

Why not FAISSStoreManager: (1) it loads a pickle (LangChain's docstore) and here
everything is faiss bytes + JSON; (2) its crash recovery adopts any complete
``.save-*``/``.prev-*`` found in the PARENT of its persist dir (faiss_store.py:55-100),
so several clients' persist dirs side by side under one parent could adopt each
other's state. Here every temp/previous directory lives INSIDE ``<root>/<client_id>/``
and recovery scans only that directory (tests/test_client_memory_store.py plants an
orphan in client A's dir and checks that B does not adopt it).

Publishing is a directory swap: the new state is written to ``.save-*``, the live
``index`` is renamed to ``.prev-*``, the new one renamed into place. The DB commit
happens AFTER publish (see service.py), so on a crash between the two renames the
``.prev-*`` copy is the one consistent with the database and is what load() recovers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import tempfile
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import faiss
import numpy as np

from app.rag.chain import cjk_aware_preprocess

logger = logging.getLogger(__name__)

INDEX_FORMAT = 1
_CLIENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_INDEX_FILES = ("index.faiss", "chunks.json", "meta.json")
_SUBS = ("facts",)


class MemoryIndexError(Exception):
    pass


class EmbeddingModelMismatch(MemoryIndexError):
    """The index on disk was built with a different embedding model than the app uses now."""


class ClientTombstoned(MemoryIndexError):
    """The client is being (or has been) deleted; nothing may be written for it."""


# ─── BM25 ────────────────────────────────────────────────────────────────────
class BM25:
    """Okapi BM25 with the non-negative (Lucene) IDF.

    Not rank_bm25.BM25Okapi: its IDF log((N-n+.5)/(n+.5)) goes negative when a term is
    in more than half the documents, which on a per-client corpus of a few chunks is the
    normal case. Measured 2026-12-01: a 1-chunk corpus scored its own matching chunk
    -0.549, and in a 2-chunk corpus the matching chunk scored 0.0 -- the same as the
    non-matching one. log(1 + (N-n+.5)/(n+.5)) is always > 0.
    """

    def __init__(self, docs_tokens: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(t) for t in docs_tokens]
        self.dl = [len(t) for t in docs_tokens]
        n = len(docs_tokens)
        self.avgdl = (sum(self.dl) / n) if n and sum(self.dl) else 1.0
        df: Counter = Counter()
        for tf in self.tf:
            df.update(tf.keys())
        self.idf = {t: math.log(1.0 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def scores(self, query_tokens: list[str]) -> list[float]:
        terms = [t for t in set(query_tokens) if t in self.idf]
        out = []
        for tf, dl in zip(self.tf, self.dl):
            s = 0.0
            norm = self.k1 * (1 - self.b + self.b * dl / self.avgdl)
            for t in terms:
                f = tf.get(t, 0)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + norm)
            out.append(s)
        return out


# ─── One client's index ──────────────────────────────────────────────────────
def normalise_vectors(vectors: list[list[float]]) -> np.ndarray:
    arr = np.asarray(vectors, dtype="float32")
    if arr.ndim != 2:
        raise MemoryIndexError(f"expected a 2-D batch of vectors, got shape {arr.shape}")
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return arr / norms


@dataclass
class ClientIndex:
    embedding_provider: str
    embedding_model: str
    dim: int
    rows: list[dict] = field(default_factory=list)   # chunk_id, session_id, text
    vectors: np.ndarray | None = None                 # (n, dim) normalised
    _faiss: object | None = None
    _bm25: BM25 | None = None

    def rebuild(self) -> None:
        """(Re)build the faiss index and this client's own BM25 from rows + vectors."""
        idx = faiss.IndexFlatIP(self.dim)
        if self.vectors is not None and len(self.vectors):
            idx.add(self.vectors)
        self._faiss = idx
        self._bm25 = BM25([cjk_aware_preprocess(r["text"]) for r in self.rows])

    def with_added(self, rows: list[dict], vectors: np.ndarray) -> "ClientIndex":
        """A NEW ClientIndex with rows appended; self is left untouched (rollback copy)."""
        if vectors.shape[1] != self.dim:
            raise EmbeddingModelMismatch(
                f"vector dim {vectors.shape[1]} != index dim {self.dim}")
        merged = vectors if self.vectors is None else np.vstack([self.vectors, vectors])
        new = ClientIndex(self.embedding_provider, self.embedding_model, self.dim,
                          self.rows + rows, merged)
        new.rebuild()
        return new

    def vector_search(self, qvec: np.ndarray, k: int) -> list[tuple[dict, float]]:
        if not self.rows:
            return []
        k = min(k, len(self.rows))
        sims, pos = self._faiss.search(qvec.reshape(1, -1), k)
        return [(self.rows[p], float(s)) for p, s in zip(pos[0], sims[0]) if p >= 0]

    def bm25_search(self, query: str, k: int) -> list[tuple[dict, float]]:
        """Only chunks sharing at least one token with the query (score > 0)."""
        if not self.rows:
            return []
        scores = self._bm25.scores(cjk_aware_preprocess(query))
        ranked = sorted((i for i, s in enumerate(scores) if s > 0),
                        key=lambda i: scores[i], reverse=True)[:k]
        return [(self.rows[i], scores[i]) for i in ranked]


# ─── Manager: directories, LRU cache, per-client locks, tombstones ───────────
class MemoryIndexManager:
    def __init__(self, root: Path, cache_size: int):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.cache_size = max(1, int(cache_size))
        self._cache: OrderedDict[str, ClientIndex] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        # Client ids are server-generated uuid4 hex and never reused, so a tombstone
        # can stay for the life of the process. It is the in-process guard that stops
        # a write which passed its DB status check just before a delete began.
        self._tombstoned: set[str] = set()
        # Writes that reached their write-time check and were refused because the
        # client was no longer active. Exposed so a race test can prove the writer
        # really did attempt its write AFTER the tombstone, not before it.
        self.refused_writes = 0

    # -- paths ---------------------------------------------------------------
    def client_dir(self, client_id: str) -> Path:
        if not _CLIENT_ID_RE.match(client_id or ""):
            # Never build a filesystem path from anything but our own id format.
            raise MemoryIndexError(f"invalid client id {client_id!r}")
        return self.root / client_id

    def _live_dir(self, client_id: str) -> Path:
        return self.client_dir(client_id) / "index"

    def base_dir(self, client_id: str, sub: str | None = None) -> Path:
        """The directory holding one index kind: the client dir (chunks) or a fixed
        sub-directory of it (sub="facts")."""
        cdir = self.client_dir(client_id)
        if sub is None:
            return cdir
        if sub not in _SUBS:
            raise MemoryIndexError(f"unknown index kind {sub!r}")
        return cdir / sub

    @staticmethod
    def _key(client_id: str, sub: str | None) -> str:
        return client_id if sub is None else f"{client_id}/{sub}"

    # -- locking / tombstones -------------------------------------------------
    def lock(self, client_id: str) -> asyncio.Lock:
        lk = self._locks.get(client_id)
        if lk is None:
            lk = self._locks[client_id] = asyncio.Lock()
        return lk

    def is_tombstoned(self, client_id: str) -> bool:
        return client_id in self._tombstoned

    # -- cache ---------------------------------------------------------------
    def cached_client_ids(self) -> list[str]:
        """Clients whose CHUNK index is cached (fact indexes: cached_keys())."""
        return [k for k in self._cache.keys() if "/" not in k]

    def cached_keys(self) -> list[str]:
        return list(self._cache.keys())

    def _cache_put(self, client_id: str, ci: ClientIndex) -> None:
        self._cache[client_id] = ci
        self._cache.move_to_end(client_id)
        # Evict least-recently-used entries, but never one whose write lock is held:
        # its writer is working from that instance. The cache may exceed its size
        # until those writers finish; the next put trims it.
        for cid in list(self._cache.keys()):
            if len(self._cache) <= self.cache_size:
                break
            if cid == client_id:
                continue
            lk = self._locks.get(cid.split("/", 1)[0])
            if lk is not None and lk.locked():
                continue
            del self._cache[cid]
            logger.debug("memory index LRU evicted %s", cid)

    # -- load / publish ------------------------------------------------------
    def _read_dir(self, d: Path) -> ClientIndex:
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        rows = json.loads((d / "chunks.json").read_text(encoding="utf-8"))
        idx = faiss.deserialize_index(np.frombuffer((d / "index.faiss").read_bytes(), dtype="uint8"))
        if meta.get("format") != INDEX_FORMAT:
            raise MemoryIndexError(f"unsupported memory index format {meta.get('format')!r} in {d}")
        if idx.ntotal != len(rows) or meta.get("count") != len(rows):
            raise MemoryIndexError(
                f"memory index in {d} is inconsistent: faiss={idx.ntotal} rows={len(rows)} "
                f"meta={meta.get('count')}")
        vectors = idx.reconstruct_n(0, idx.ntotal) if idx.ntotal else None
        ci = ClientIndex(meta["embedding_provider"], meta["embedding_model"], int(meta["dim"]),
                         rows, vectors)
        ci.rebuild()
        return ci

    def load(self, client_id: str, provider: str, model: str,
             sub: str | None = None) -> ClientIndex | None:
        """The client's index (cached or from disk), or None if it has none yet.

        Raises EmbeddingModelMismatch when the index was built with another embedding
        provider or model: mixing vectors of two models in one index silently ruins recall.
        """
        key = self._key(client_id, sub)
        ci = self._cache.get(key)
        if ci is None:
            cdir = self.base_dir(client_id, sub)
            live = cdir / "index"
            if not live.exists() and cdir.is_dir():
                # Only this client's own directory is ever scanned: a .prev- left by
                # another client cannot be adopted (contrast FAISSStoreManager, which
                # scans the PARENT of its persist dir -- faiss_store.py:55-100).
                prevs = sorted((p for p in cdir.iterdir()
                                if p.is_dir() and p.name.startswith(".prev-")
                                and all((p / n).exists() for n in _INDEX_FILES)),
                               key=lambda p: p.stat().st_mtime, reverse=True)
                if prevs:
                    logger.warning("memory index %s missing; recovering previous state from %s",
                                   live, prevs[0])
                    os.replace(prevs[0], live)
            if not live.exists():
                return None
            ci = self._read_dir(live)
            self._cache_put(key, ci)
        else:
            self._cache.move_to_end(key)
        if (ci.embedding_provider, ci.embedding_model) != (provider, model):
            raise EmbeddingModelMismatch(
                f"client memory index for {client_id} was built with embedding "
                f"{ci.embedding_provider}:{ci.embedding_model!r}, but client memory now uses "
                f"{provider}:{model!r}. The index must be rebuilt before it can be searched "
                "or extended.")
        return ci

    def publish(self, client_id: str, ci: ClientIndex | None, sub: str | None = None) -> None:
        """Write `ci` as the client's live index (atomically) and cache it.

        `ci=None` removes the live index (used to roll back a client's first ingest).
        Refuses for a tombstoned client.
        """
        if self.is_tombstoned(client_id):
            raise ClientTombstoned(client_id)
        key = self._key(client_id, sub)
        cdir = self.base_dir(client_id, sub)
        live = cdir / "index"
        if ci is None:
            self._cache.pop(key, None)
            shutil.rmtree(live, ignore_errors=True)
            return
        cdir.mkdir(parents=True, exist_ok=True)
        for leftover in cdir.iterdir():
            if leftover.name.startswith((".save-", ".prev-")):
                shutil.rmtree(leftover, ignore_errors=True)
        tmp = Path(tempfile.mkdtemp(prefix=".save-", dir=str(cdir)))
        try:
            idx = ci._faiss
            (tmp / "index.faiss").write_bytes(faiss.serialize_index(idx).tobytes())
            (tmp / "chunks.json").write_text(json.dumps(ci.rows, ensure_ascii=False), encoding="utf-8")
            (tmp / "meta.json").write_text(json.dumps({
                "format": INDEX_FORMAT,
                "embedding_provider": ci.embedding_provider,
                "embedding_model": ci.embedding_model,
                "dim": ci.dim,
                "count": len(ci.rows),
            }), encoding="utf-8")
            prev = cdir / (".prev-" + tmp.name[len(".save-"):])
            if live.exists():
                os.replace(live, prev)
            os.replace(tmp, live)
            tmp = None
            shutil.rmtree(prev, ignore_errors=True)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
        self._cache_put(key, ci)

    def new_index(self, provider: str, model: str, dim: int) -> ClientIndex:
        ci = ClientIndex(provider, model, dim)
        ci.rebuild()
        return ci

    # -- delete --------------------------------------------------------------
    def drop_client(self, client_id: str) -> None:
        """Tombstone, evict from cache, remove the client's whole directory.

        The tombstone goes first so that a writer racing this call cannot publish
        after the directory is gone. Raises if the directory cannot be removed.
        """
        cdir = self.client_dir(client_id)
        self._tombstoned.add(client_id)
        for key in [k for k in self._cache if k == client_id or k.startswith(client_id + "/")]:
            self._cache.pop(key, None)
        if cdir.exists():
            shutil.rmtree(cdir)
