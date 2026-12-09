"""Semantic search with vector index for Stash-MCP.

Provides VectorStore (numpy-based cosine similarity search with pickle persistence)
and SearchEngine (chunking → optional contextual enrichment → embedding → storage → query).
"""

import asyncio
import hashlib
import json
import logging
import math
import pickle
import re
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .embedders import (
    DEFAULT_EMBEDDER_MODEL,
    DEFAULT_ONNX_BATCH_SIZE,
    DEFAULT_RERANK_MODEL,
    ONNX_PREFIX,
    FastEmbedAdapter,
    FastEmbedReranker,
    is_onnx_model,
    onnx_model_name,
)
from .filesystem import ContentLayoutChangedError, FileSystem
from .publication_guard import LiveReadGuard, PublicationInProgressError
from .search_probes import QUESTION_PROBES, TEXT_PROBES

logger = logging.getLogger(__name__)

# Maximum characters to pass to contextual retrieval model (~200k tokens ≈ 150k chars)
MAX_CONTEXTUAL_DOCUMENT_CHARS = 150_000

# Which install extra provides pydantic-ai for each embedder-model prefix
_PYDANTIC_AI_EXTRAS = {
    "openai": "search-openai",
    "cohere": "search-cohere",
    "sentence-transformers": "search-torch",
}


# Probe sets behind SearchEngine.noise_floor, by kind of input.
NOISE_FLOOR_PROBES = {"question": QUESTION_PROBES, "text": TEXT_PROBES}

# How many robust standard deviations above the probes' median best match the
# noise floor sits. Measured on a 347-document store with the probes held out
# in halves: at 1.75, unrelated input cleared the floor in 0/40 (questions)
# and 0/18 (text) cases on bge-small-en-v1.5 and in 1/40 and 1/18 on
# all-MiniLM-L6-v2, while 1/56 covered questions and 1-2/15 covered text
# inputs fell below it. 1.5 let more unrelated input through; 2.0 began
# rejecting real matches (4/56 questions on bge-small).
NOISE_FLOOR_SIGMAS = 1.75


def _median(ordered: list[float]) -> float:
    """Median of an already-sorted, non-empty list."""
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _normalize_path(path: str) -> str:
    """Use the host filesystem's separators for a content-relative index key."""
    path = path.strip("/")
    return Path(path).as_posix().strip("/") if path else ""



@dataclass
class ChunkMetadata:
    """Metadata for a single chunk in the vector store."""

    file_path: str
    chunk_index: int
    content: str
    context: str | None = None
    content_hash: str = ""


@dataclass
class SearchResult:
    """A single search result."""

    file_path: str
    chunk_index: int
    content: str
    context: str | None
    score: float
    last_changed_at: str | None = None
    changed_by: str | None = None
    commit_message: str | None = None
    # Cosine similarity between the query and this chunk. Unlike ``score`` it
    # means the same thing across queries, so it can be held against
    # ``SearchEngine.noise_floor`` to tell a real match from a nearest neighbour.
    similarity: float | None = None


class VectorStore:
    """Lightweight embedded vector database using numpy.

    Stores pre-computed embedding vectors and metadata, performs cosine
    similarity search, and persists to disk via pickle.
    """

    def __init__(self, store_path: Path):
        """Load existing store from disk, or start empty.

        Args:
            store_path: Path to the pickle file for persistence.
        """
        self.store_path = store_path
        self._vectors = None  # np.ndarray | None, shape: (n, dim)
        self._metadata: list[dict] = []
        # Lazy caches keyed by (file_path, chunk_index). Built on first
        # access, invalidated together on any mutation.
        self._meta_index_cache: dict[tuple[str, int], dict] | None = None
        self._pos_index_cache: dict[tuple[str, int], int] | None = None
        # Bumped on every mutation, so anything derived from the vectors can
        # tell whether it is still current.
        self.generation = 0
        self._load()

    def _invalidate_caches(self) -> None:
        self._meta_index_cache = None
        self._pos_index_cache = None
        self.generation += 1

    @property
    def metadata_index(self) -> dict[tuple[str, int], dict]:
        """Return a (file_path, chunk_index) → metadata dict, cached.

        Cached across queries between mutations; invalidated by ``add``,
        ``remove_by_file``, and ``clear``. Callers must treat the
        returned dict as read-only.
        """
        if self._meta_index_cache is None:
            self._meta_index_cache = {
                (m.get("file_path", ""), int(m.get("chunk_index", 0))): m
                for m in self._metadata
            }
        return self._meta_index_cache

    @property
    def vector_index(self) -> dict[tuple[str, int], int]:
        """Return a (file_path, chunk_index) → position-in-_vectors map.

        Same caching/invalidation contract as ``metadata_index``. Used
        by MMR reranking to locate each candidate's vector for the
        diversity term without scanning ``_metadata`` per query.
        """
        if self._pos_index_cache is None:
            self._pos_index_cache = {
                (m.get("file_path", ""), int(m.get("chunk_index", 0))): i
                for i, m in enumerate(self._metadata)
            }
        return self._pos_index_cache

    def _load(self) -> None:
        """Load vectors and metadata from disk if available."""
        if self.store_path.exists():
            try:
                with open(self.store_path, "rb") as f:
                    data = pickle.load(f)  # noqa: S301
                self._vectors = data.get("vectors")
                self._metadata = data.get("metadata", [])
                count = len(self._metadata)
                logger.info(f"Loaded {count} vectors from {self.store_path}")
            except Exception as e:
                logger.warning(f"Failed to load vector store: {e}")
                self._vectors = None
                self._metadata = []

    def save(self) -> None:
        """Persist vectors and metadata to disk."""
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.store_path, "wb") as f:
            pickle.dump({"vectors": self._vectors, "metadata": self._metadata}, f)

    async def save_async(self) -> None:
        """Persist vectors and metadata to disk without blocking the event loop."""
        await asyncio.to_thread(self.save)

    def add(self, embeddings: list[list[float]], metadata: list[dict]) -> None:
        """Append vectors and metadata.

        Note: caller is responsible for persistence (call save/save_async).

        Args:
            embeddings: List of embedding vectors.
            metadata: List of metadata dicts, one per embedding.
        """
        if len(embeddings) != len(metadata):
            raise ValueError("embeddings and metadata must have the same length")
        if not embeddings:
            return

        import numpy as np

        new_vectors = np.array(embeddings, dtype=np.float32)
        if self._vectors is None or len(self._vectors) == 0:
            self._vectors = new_vectors
        else:
            self._vectors = np.vstack([self._vectors, new_vectors])
        self._metadata.extend(metadata)
        self._invalidate_caches()

    def remove_by_file(self, file_path: str) -> int:
        """Remove all vectors belonging to a file.

        Note: caller is responsible for persistence (call save/save_async).

        Args:
            file_path: Relative file path to remove.

        Returns:
            Count of vectors removed.
        """
        return self.remove_by_files({file_path})

    def remove_by_files(self, file_paths: set[str]) -> int:
        """Remove chunks for all the given paths in one pass."""
        if not file_paths or not self._metadata:
            return 0

        keys = {_normalize_path(path) for path in file_paths}
        keep_indices = [
            i for i, m in enumerate(self._metadata)
            if _normalize_path(m.get("file_path", "")) not in keys
        ]
        removed = len(self._metadata) - len(keep_indices)

        if removed == 0:
            return 0

        if keep_indices:
            self._vectors = self._vectors[keep_indices]
            self._metadata = [self._metadata[i] for i in keep_indices]
        else:
            self._vectors = None
            self._metadata = []
        self._invalidate_caches()

        return removed

    def search(
        self, query_embedding: list[float], top_n: int = 10
    ) -> list[dict]:
        """Cosine similarity search.

        Args:
            query_embedding: The query embedding vector.
            top_n: Maximum number of results to return.

        Returns:
            List of metadata dicts with added 'score' field, sorted by
            descending similarity.
        """
        if self._vectors is None or len(self._vectors) == 0:
            return []

        import numpy as np

        query = np.array(query_embedding, dtype=np.float32)
        query_norm = np.linalg.norm(query)
        if query_norm == 0:
            return []
        query = query / query_norm

        norms = np.linalg.norm(self._vectors, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-10)
        normed = self._vectors / norms

        similarities = normed @ query
        top_k = min(top_n, len(similarities))
        top_indices = np.argsort(similarities)[-top_k:][::-1]

        results = []
        for idx in top_indices:
            score = float(similarities[idx])
            if score <= 0:
                continue
            result = dict(self._metadata[idx])
            result["score"] = score
            results.append(result)

        return results

    def search_mmr(
        self,
        query_embedding: list[float],
        *,
        top_n: int = 10,
        candidate_pool: int = 30,
        mmr_lambda: float = 0.7,
        max_per_file: int | None = 2,
    ) -> list[dict]:
        """Cosine retrieval followed by Maximal Marginal Relevance reranking.

        Pulls ``candidate_pool`` raw chunks by cosine similarity, then
        greedily picks up to ``top_n`` of them while balancing relevance
        against diversity. ``mmr_lambda=1.0`` collapses to pure cosine
        ordering; ``0.0`` ignores relevance and maximises diversity.
        ``max_per_file`` (if set) hard-caps how many chunks from any one
        file can land in the final result.

        Returns the same metadata-with-score shape as ``search``.
        """
        if self._vectors is None or len(self._vectors) == 0:
            return []
        if top_n <= 0 or candidate_pool <= 0:
            return []

        import numpy as np

        query = np.array(query_embedding, dtype=np.float32)
        q_norm = np.linalg.norm(query)
        if q_norm == 0:
            return []
        query = query / q_norm

        norms = np.linalg.norm(self._vectors, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-10)
        normed = self._vectors / norms

        similarities = normed @ query
        pool_size = min(candidate_pool, len(similarities))
        # argpartition is O(n) vs argsort's O(n log n); fine either way at
        # this scale, but argsort makes the post-sort cleaner.
        pool_indices = np.argsort(similarities)[-pool_size:][::-1]

        # Drop non-positive scores up front — they would never beat any
        # positive candidate even with the diversity term.
        pool = [int(i) for i in pool_indices if similarities[int(i)] > 0]
        if not pool:
            return []

        selected: list[int] = []
        per_file: dict[str, int] = {}

        while pool and len(selected) < top_n:
            if not selected:
                best = pool[0]
                best_pos = 0
            else:
                # Cosine sim between each remaining candidate and the
                # already-selected set, using pre-normalised vectors.
                selected_mat = normed[selected]
                cand_mat = normed[pool]
                cross_sim = cand_mat @ selected_mat.T
                max_sim = cross_sim.max(axis=1)
                rel = similarities[pool]
                mmr_scores = mmr_lambda * rel - (1 - mmr_lambda) * max_sim
                best_pos = int(np.argmax(mmr_scores))
                best = pool[best_pos]

            file_path = self._metadata[best].get("file_path", "")
            if (
                max_per_file is not None
                and per_file.get(file_path, 0) >= max_per_file
            ):
                pool.pop(best_pos)
                continue

            selected.append(best)
            per_file[file_path] = per_file.get(file_path, 0) + 1
            pool.pop(best_pos)

        results = []
        for idx in selected:
            result = dict(self._metadata[idx])
            result["score"] = float(similarities[idx])
            results.append(result)
        return results

    def mmr_rerank(
        self,
        query_embedding: list[float],
        candidates: list[dict],
        *,
        top_n: int,
        mmr_lambda: float = 0.7,
        max_per_file: int | None = 2,
        relevance: list[float] | None = None,
    ) -> list[dict]:
        """MMR over a pre-selected candidate set (used after hybrid fusion).

        Each candidate dict must carry ``file_path`` and ``chunk_index``;
        we look the vector up in the store by that key and run the same
        relevance-vs-diversity MMR loop as ``search_mmr``. Candidates
        whose vector can't be found are skipped.

        Args:
            relevance: Optional per-candidate relevance to rank on instead of
                cosine similarity — the hybrid path passes the RRF fused
                scores here. Without it, a fused ranking would be silently
                replaced by the dense one and the sparse retriever could only
                ever widen the candidate pool, never change the order. Values
                are min-max normalised to [0, 1] first so they stay
                commensurate with the cosine diversity term (raw RRF scores
                sit around 0.02 and would be swamped by it).
        """
        if not candidates or self._vectors is None or len(self._vectors) == 0:
            return []
        if top_n <= 0:
            return []
        if relevance is not None and len(relevance) != len(candidates):
            raise ValueError(
                "relevance must have one entry per candidate "
                f"({len(relevance)} != {len(candidates)})"
            )

        import numpy as np

        # Use VectorStore.vector_index — cached across queries and only
        # invalidated on mutations — so this loop is O(len(candidates))
        # rather than O(total_chunks) per call.
        key_to_idx = self.vector_index

        cand_vec_idx: list[int] = []
        cand_meta: list[dict] = []
        cand_relevance: list[float] = []
        for position, c in enumerate(candidates):
            key = (c.get("file_path", ""), int(c.get("chunk_index", 0)))
            idx = key_to_idx.get(key)
            if idx is not None:
                cand_vec_idx.append(idx)
                cand_meta.append(c)
                if relevance is not None:
                    cand_relevance.append(float(relevance[position]))
        if not cand_vec_idx:
            return []

        query = np.array(query_embedding, dtype=np.float32)
        qn = np.linalg.norm(query)
        if qn == 0:
            return []
        query = query / qn

        norms = np.linalg.norm(self._vectors, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-10)
        normed = self._vectors / norms

        similarities = normed @ query

        # Relevance term: cosine by default, or the caller's scores (e.g. RRF
        # fused) min-max normalised onto the same [0, 1] scale as the cosine
        # diversity term they are traded off against.
        if relevance is None:
            relevance_by_candidate = np.array(
                [similarities[i] for i in cand_vec_idx], dtype=np.float64
            )
        else:
            supplied = np.array(cand_relevance, dtype=np.float64)
            span = float(supplied.max() - supplied.min())
            relevance_by_candidate = (
                (supplied - supplied.min()) / span
                if span > 0
                else np.full(len(supplied), 0.5)
            )

        pool = list(range(len(cand_vec_idx)))
        selected: list[int] = []
        per_file: dict[str, int] = {}

        while pool and len(selected) < top_n:
            rel = relevance_by_candidate[pool]
            if not selected:
                # Seed with the most relevant candidate rather than whatever
                # came first in the caller's pool, so pool order never leaks
                # into the MMR seed.
                best_pos = int(np.argmax(rel))
            else:
                sel_vec = normed[[cand_vec_idx[p] for p in selected]]
                pool_vec = normed[[cand_vec_idx[p] for p in pool]]
                cross = pool_vec @ sel_vec.T
                max_sim = cross.max(axis=1)
                mmr_scores = mmr_lambda * rel - (1 - mmr_lambda) * max_sim
                best_pos = int(np.argmax(mmr_scores))

            candidate_pos = pool[best_pos]
            fp = cand_meta[candidate_pos].get("file_path", "")
            if (
                max_per_file is not None
                and per_file.get(fp, 0) >= max_per_file
            ):
                pool.pop(best_pos)
                continue
            selected.append(candidate_pos)
            per_file[fp] = per_file.get(fp, 0) + 1
            pool.pop(best_pos)

        # Report the value the list was actually ordered by, so the top hit
        # never shows a lower number than the runner-up. Without a supplied
        # relevance that is the cosine similarity (unchanged behaviour); with
        # one — the hybrid path's fused scores — it is that relevance,
        # normalised to [0, 1] within this result set.
        out: list[dict] = []
        for p in selected:
            item = dict(cand_meta[p])
            item["score"] = float(relevance_by_candidate[p])
            out.append(item)
        return out

    def cosine_similarities(
        self, query_embedding: list[float], keys: list[tuple[str, int]]
    ) -> list[float | None]:
        """Cosine similarity between the query and each named chunk.

        Args:
            query_embedding: The query embedding vector.
            keys: ``(file_path, chunk_index)`` of the chunks to score.

        Returns:
            One similarity per key, None where the chunk is not in the store.
        """
        if not keys or self._vectors is None or len(self._vectors) == 0:
            return [None] * len(keys)

        import numpy as np

        query = np.array(query_embedding, dtype=np.float32)
        query_norm = np.linalg.norm(query)
        if query_norm == 0:
            return [None] * len(keys)
        index = self.vector_index
        positions = [index.get(key) for key in keys]
        found = [pos for pos in positions if pos is not None]
        if not found:
            return [None] * len(keys)
        rows = self._vectors[found]
        norms = np.maximum(np.linalg.norm(rows, axis=1), 1e-10)
        scored = iter((rows @ (query / query_norm)) / norms)
        return [float(next(scored)) if pos is not None else None for pos in positions]

    def best_similarities(self, query_embeddings: list[list[float]]) -> list[float]:
        """Highest cosine similarity in the store for each query embedding."""
        if not query_embeddings or self._vectors is None or len(self._vectors) == 0:
            return []

        import numpy as np

        queries = np.array(query_embeddings, dtype=np.float32)
        queries = queries / np.maximum(
            np.linalg.norm(queries, axis=1, keepdims=True), 1e-10
        )
        norms = np.maximum(np.linalg.norm(self._vectors, axis=1, keepdims=True), 1e-10)
        return [float(v) for v in ((self._vectors / norms) @ queries.T).max(axis=0)]

    def clear(self) -> None:
        """Remove all vectors and metadata."""
        self._vectors = None
        self._metadata = []
        self._invalidate_caches()
        self.save()

    @property
    def count(self) -> int:
        """Number of stored vectors."""
        return len(self._metadata)


class BM25Store:
    """Lightweight BM25 index backed by `bm25s`.

    Indexes the same chunks as VectorStore. The persisted on-disk layout
    is a directory containing the bm25s scores plus a JSON sidecar
    mapping the bm25s integer doc IDs back to (file_path, chunk_index)
    tuples in the SearchEngine's metadata.

    Incremental updates aren't supported by BM25 cleanly — instead we
    expose a `mark_dirty` flag and the engine rebuilds from
    `VectorStore._metadata` at every save batch. This trades a small
    O(n) rebuild cost for much simpler lifecycle code.
    """

    INDEX_SUBDIR = "bm25_index"
    IDS_FILE = "chunk_ids.json"
    META_FILE = "bm25_meta.json"
    # Bump when the text fed to the index changes, so an index built from
    # different text is discarded and rebuilt instead of silently serving
    # results the current code would never produce.
    #   1: chunk content only
    #   2: heading breadcrumb + chunk content
    CORPUS_VERSION = 2

    def __init__(self, store_path: Path):
        """Initialize the store; load from disk if available.

        Args:
            store_path: Directory under which the index subdir and ID
                sidecar live (typically the engine's index_dir).
        """
        self.store_path = store_path
        self._retriever = None
        self._chunk_ids: list[tuple[str, int]] = []
        self._dirty = False
        self._load()

    def _index_dir(self) -> Path:
        return self.store_path / self.INDEX_SUBDIR

    def _ids_path(self) -> Path:
        return self.store_path / self.IDS_FILE

    def _meta_path(self) -> Path:
        return self.store_path / self.META_FILE

    def _persisted_corpus_version(self) -> int:
        """Corpus version of the index on disk (1 for pre-versioning indexes)."""
        try:
            with open(self._meta_path()) as f:
                return int(json.load(f).get("corpus_version", 1))
        except FileNotFoundError:
            return 1
        except Exception as e:
            logger.warning("Unreadable BM25 metadata (%s); rebuilding", e)
            return -1

    def _load(self) -> None:
        """Load the persisted BM25 index, or start empty."""
        index_dir = self._index_dir()
        ids_path = self._ids_path()
        if not index_dir.exists() or not ids_path.exists():
            return
        persisted = self._persisted_corpus_version()
        if persisted != self.CORPUS_VERSION:
            # Leaving the store empty makes the engine's existing
            # rebuild-from-vector-metadata path pick it up on start-up.
            logger.info(
                "BM25 index was built from a different corpus (v%s, expected v%s); "
                "it will be rebuilt",
                persisted,
                self.CORPUS_VERSION,
            )
            return
        try:
            import bm25s
            self._retriever = bm25s.BM25.load(str(index_dir), load_corpus=False)
            with open(ids_path) as f:
                raw = json.load(f)
            self._chunk_ids = [(fp, ci) for fp, ci in raw]
            logger.info(
                "Loaded BM25 index with %d chunks from %s",
                len(self._chunk_ids),
                index_dir,
            )
        except Exception as e:
            logger.warning("Failed to load BM25 index: %s", e)
            self._retriever = None
            self._chunk_ids = []

    def rebuild(self, chunks: list[dict]) -> None:
        """Rebuild the BM25 index from a list of chunk metadata.

        The chunks list is the full VectorStore metadata. Each entry must
        carry 'content', 'file_path', and 'chunk_index'. Order of chunks
        defines the integer doc IDs the retriever returns.
        """
        try:
            import bm25s
        except ImportError as e:
            raise RuntimeError(
                "bm25s is required for hybrid search. "
                "Install with: pip install 'stash-mcp[search-hybrid]'"
            ) from e

        if not chunks:
            self._retriever = None
            self._chunk_ids = []
            self._dirty = False
            return

        # Index the breadcrumb alongside the chunk. Unlike the dense vector —
        # where the breadcrumb's words dilute the chunk's own and measurably
        # hurt — BM25 scores each term independently with IDF, so this only
        # adds ways to match. It also makes file paths searchable at all:
        # without it, no keyword query can reach a document by its name.
        corpus = [
            f"{m['context']}\n{m.get('content', '')}"
            if m.get("context")
            else m.get("content", "")
            for m in chunks
        ]
        self._chunk_ids = [
            (m.get("file_path", ""), int(m.get("chunk_index", 0)))
            for m in chunks
        ]
        tokens = bm25s.tokenize(corpus, stopwords="en", show_progress=False)
        retriever = bm25s.BM25()
        retriever.index(tokens, show_progress=False)
        self._retriever = retriever
        self._dirty = False

    def mark_dirty(self) -> None:
        self._dirty = True

    @property
    def dirty(self) -> bool:
        return self._dirty

    def search(
        self, query: str, top_n: int = 30
    ) -> list[tuple[str, int, float]]:
        """Return (file_path, chunk_index, score) tuples, sorted descending."""
        if self._retriever is None or not self._chunk_ids:
            return []
        try:
            import bm25s
        except ImportError:
            return []
        if not query.strip():
            return []
        query_tokens = bm25s.tokenize([query], stopwords="en", show_progress=False)
        k = min(top_n, len(self._chunk_ids))
        if k <= 0:
            return []
        results, scores = self._retriever.retrieve(
            query_tokens, k=k, show_progress=False
        )
        out: list[tuple[str, int, float]] = []
        for doc_id, score in zip(results[0], scores[0]):
            score = float(score)
            if score <= 0:
                continue
            fp, ci = self._chunk_ids[int(doc_id)]
            out.append((fp, ci, score))
        return out

    def save(self) -> None:
        """Persist the BM25 index and ID sidecar to disk."""
        self.store_path.mkdir(parents=True, exist_ok=True)
        if self._retriever is None or not self._chunk_ids:
            # Empty state — remove any stale on-disk files.
            for path in (self._ids_path(), self._meta_path()):
                if path.exists():
                    path.unlink()
            index_dir = self._index_dir()
            if index_dir.exists():
                import shutil
                shutil.rmtree(index_dir)
            return
        self._retriever.save(str(self._index_dir()), corpus=None)
        with open(self._ids_path(), "w") as f:
            json.dump(self._chunk_ids, f)
        with open(self._meta_path(), "w") as f:
            json.dump({"corpus_version": self.CORPUS_VERSION}, f)

    async def save_async(self) -> None:
        await asyncio.to_thread(self.save)

    def clear(self) -> None:
        self._retriever = None
        self._chunk_ids = []
        self._dirty = False
        self.save()

    @property
    def count(self) -> int:
        return len(self._chunk_ids)


def _rrf_fuse(
    dense_results: list[dict],
    sparse_results: list[tuple[str, int, float]],
    *,
    k: int = 60,
) -> list[dict]:
    """Combine dense and sparse rankings via Reciprocal Rank Fusion.

    Score per item = sum(1 / (k + rank_in_each_list)). Items appearing
    in only one list still get a partial score from that list. The
    returned items carry metadata from the dense side when present;
    sparse-only items get a stub (file_path, chunk_index, score) that
    the caller must hydrate before display.
    """
    scores: dict[tuple[str, int], float] = {}
    meta_by_id: dict[tuple[str, int], dict] = {}

    for rank, r in enumerate(dense_results):
        key = (r.get("file_path", ""), int(r.get("chunk_index", 0)))
        scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
        meta_by_id[key] = r

    for rank, (fp, ci, _score) in enumerate(sparse_results):
        key = (fp, int(ci))
        scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
        meta_by_id.setdefault(key, {"file_path": fp, "chunk_index": ci})

    fused = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [{**meta_by_id[key], "score": s} for key, s in fused]


def _chunk_text_sliding_window_with_offsets(
    text: str,
    chunk_size: int = 1000,
    chunk_overlap: int = 100,
) -> list[tuple[int, str]]:
    """Split text into fixed-size overlapping chunks, keeping source offsets.

    Same windowing as :func:`_chunk_text_sliding_window`; each chunk is
    returned with the index in *text* where it starts, so callers can work
    out what section of the document a chunk came from.

    Args:
        text: The text to chunk.
        chunk_size: Number of characters per chunk.
        chunk_overlap: Number of characters to overlap between adjacent chunks.

    Returns:
        List of ``(offset, chunk)`` pairs. ``text[offset:offset + len(chunk)]``
        is the chunk.
    """
    if not text or not text.strip():
        return []

    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    step = max(1, chunk_size - max(0, chunk_overlap))

    # Offsets are tracked against the original text, so account for the
    # leading whitespace that the outer strip() would remove.
    lead = len(text) - len(text.lstrip())
    stripped = text.strip()

    if len(stripped) <= chunk_size:
        return [(lead, stripped)]

    chunks: list[tuple[int, str]] = []
    start = 0
    while start < len(stripped):
        window = stripped[start:start + chunk_size]
        inner = len(window) - len(window.lstrip())
        chunk = window.strip()
        if chunk:
            chunks.append((lead + start + inner, chunk))
        start += step

    return chunks


def _chunk_text_sliding_window(
    text: str,
    chunk_size: int = 1000,
    chunk_overlap: int = 100,
) -> list[str]:
    """Split text into fixed-size overlapping chunks.

    Simple sliding window — no structural parsing, no boundary detection.

    Args:
        text: The text to chunk.
        chunk_size: Number of characters per chunk.
        chunk_overlap: Number of characters to overlap between adjacent chunks.

    Returns:
        List of text chunks.
    """
    return [
        chunk
        for _, chunk in _chunk_text_sliding_window_with_offsets(
            text, chunk_size, chunk_overlap
        )
    ]


def _chunk_text(text: str, max_chunk_size: int = 1500) -> list[str]:
    """Split text into chunks using a markdown-aware strategy.

    .. deprecated::
        Use :func:`_chunk_text_sliding_window` instead.

    Splitting priority:
    1. Markdown headings (``#``, ``##``, etc.)
    2. Paragraph boundaries (double newline)
    3. Sentence boundaries (last-resort hard split)

    Args:
        text: The text to chunk.
        max_chunk_size: Target maximum characters per chunk.

    Returns:
        List of text chunks.
    """
    if not text or not text.strip():
        return []

    if len(text) <= max_chunk_size:
        return [text.strip()]

    # Split on markdown headings (keep heading with section)
    heading_pattern = re.compile(r"(?=^#{1,6}\s)", re.MULTILINE)
    sections = heading_pattern.split(text)
    sections = [s for s in sections if s.strip()]

    chunks: list[str] = []
    for section in sections:
        if len(section) <= max_chunk_size:
            chunks.append(section.strip())
        else:
            # Split on paragraph boundaries
            paragraphs = re.split(r"\n\s*\n", section)
            current = ""
            for para in paragraphs:
                para = para.strip()
                if not para:
                    continue
                if len(current) + len(para) + 2 <= max_chunk_size:
                    current = f"{current}\n\n{para}" if current else para
                else:
                    if current:
                        chunks.append(current)
                    if len(para) <= max_chunk_size:
                        current = para
                    else:
                        # Last resort: split on sentences
                        sentences = re.split(r"(?<=[.!?])\s+", para)
                        current = ""
                        for sent in sentences:
                            if len(current) + len(sent) + 1 <= max_chunk_size:
                                current = f"{current} {sent}" if current else sent
                            else:
                                if current:
                                    chunks.append(current)
                                current = sent
            if current:
                chunks.append(current)

    return chunks if chunks else [text.strip()]


def _even_split_params(
    length: int, budget: int, preferred_overlap: int
) -> tuple[int, int]:
    """Pick ``(chunk_size, chunk_overlap)`` that split *length* evenly under *budget*.

    Taking budget-sized bites out of an oversized chunk leaves a runt at the
    end (1000 chars with an 864 budget → 864 + 136), and a runt embeds to a
    weak, noisy vector. Solving for the number of pieces first — and then for
    the window that, *including its overlap*, covers the text in exactly that
    many pieces — gives evenly-sized chunks instead.

    Args:
        length: Characters to cover.
        budget: Maximum characters per piece.
        preferred_overlap: Overlap to use if the budget can afford it.

    Returns:
        ``(chunk_size, chunk_overlap)`` for the sliding window, with
        ``chunk_size <= budget``.
    """
    budget = max(1, budget)
    overlap = max(0, min(preferred_overlap, budget // 10))
    if length <= 0:
        return budget, 0
    pieces = max(1, math.ceil(length / budget))
    # The window advances by (size - overlap) per piece and emits another
    # window whenever the next start is still inside the text, so `pieces`
    # windows cover the text only when pieces * step >= length. Solving for
    # size gives ceil(length / pieces) + overlap; step the piece count up if
    # that no longer fits the budget.
    while True:
        target = math.ceil(length / pieces) + overlap
        if target <= budget:
            return target, overlap
        pieces += 1


def _content_hash(content: str) -> str:
    """Compute SHA-256 hash of content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# Extensions whose '#' lines are markdown headings (elsewhere '#' is a comment)
_MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdx"}
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
MAX_BREADCRUMB_CHARS = 200

# Bounds for re-splitting chunks that overflow the embedding model's context
# window: how many split passes to attempt, and the smallest window worth
# splitting for. A real window is hundreds of characters (256 tokens ≈ 700+
# chars); anything under this floor means the backend is misreporting, so we
# let the tokenizer truncate rather than emit a chunk per word.
_MAX_FIT_PASSES = 3
_MIN_FIT_CHARS = 64
# Characters of slack before a chunk counts as overflowing. Tokenizer
# normalisation silently drops a few trailing characters — a variation
# selector (the invisible half of ⚠️), a zero-width space, a BOM — which
# shortens the reported window by 1-2 characters with no truncation at all.
# Without slack those chunks would be split for nothing.
_FIT_SLACK_CHARS = 4


def _format_breadcrumb(file_path: str, headings: list[str]) -> str:
    """Join a path and its heading stack, capped at ``MAX_BREADCRUMB_CHARS``."""
    breadcrumb = " > ".join([file_path, *headings])
    if len(breadcrumb) > MAX_BREADCRUMB_CHARS:
        breadcrumb = breadcrumb[:MAX_BREADCRUMB_CHARS - 1].rstrip() + "…"
    return breadcrumb


def _heading_breadcrumbs(
    file_path: str, text: str, offsets: list[int]
) -> list[str]:
    """Build a ``path > H1 > H2`` breadcrumb for each chunk offset.

    A sliding-window chunk loses the document title and section it came from,
    which is exactly the context a search query tends to name ("oauth setup
    docs"). Prepending the breadcrumb to the embedded text puts that signal
    back, cheaply and without an LLM call.

    All offsets are answered in a single walk of the document — a file with
    2000 chunks would otherwise re-scan itself 2000 times, which cost seconds
    per megabyte. Headings inside fenced code blocks are ignored, so a
    ``# comment`` in a shell snippet never becomes a section. Only markdown
    files are scanned; everything else gets the path alone.

    Args:
        file_path: Normalized relative path of the file.
        text: Full document text.
        offsets: Indices in *text* where chunks start; any order, duplicates
            allowed.

    Returns:
        One breadcrumb per entry in *offsets*, in the same order.
    """
    if not offsets:
        return []
    if Path(file_path).suffix.lower() not in _MARKDOWN_SUFFIXES:
        return [_format_breadcrumb(file_path, [])] * len(offsets)

    # Walk the document once, emitting the heading stack as each requested
    # offset is passed. A heading exactly at a chunk's start still describes
    # that chunk, hence "position > offset" rather than ">=".
    pending = sorted(range(len(offsets)), key=lambda i: offsets[i])
    result: list[str] = [""] * len(offsets)
    next_pending = 0

    headings: list[tuple[int, str]] = []  # (level, title) stack
    in_fence = False
    position = 0
    for line in text.splitlines(keepends=True):
        while (
            next_pending < len(pending)
            and position > offsets[pending[next_pending]]
        ):
            result[pending[next_pending]] = _format_breadcrumb(
                file_path, [title for _, title in headings]
            )
            next_pending += 1
        if next_pending >= len(pending):
            break
        position += len(line)
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line.rstrip("\n"))
        if not match:
            continue
        level = len(match.group(1))
        title = match.group(2).strip()
        if not title:
            continue
        while headings and headings[-1][0] >= level:
            headings.pop()
        headings.append((level, title))

    # Offsets at or past the end of the document see the final heading stack.
    final = _format_breadcrumb(file_path, [title for _, title in headings])
    for index in pending[next_pending:]:
        result[index] = final
    return result


def _heading_breadcrumb(file_path: str, text: str, offset: int) -> str:
    """Breadcrumb for a single chunk offset (see :func:`_heading_breadcrumbs`)."""
    return _heading_breadcrumbs(file_path, text, [offset])[0]


@dataclass
class IndexMeta:
    """Tracks file hashes and chunk counts for incremental indexing.

    ``embedder_fingerprint`` covers every setting that changes the stored
    vectors — not just the model, but chunking and the text fed to the model
    — so a config change invalidates the index instead of leaving a mix of
    incompatible vectors behind. ``embedder_model`` is kept alongside it for
    display (``/api/search/status``) and to interpret indexes written before
    fingerprints existed.
    """

    file_hashes: dict[str, str] = field(default_factory=dict)
    chunk_counts: dict[str, int] = field(default_factory=dict)
    embedder_model: str = ""
    embedder_fingerprint: str = ""

    def save(self, path: Path) -> None:
        """Persist to JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(
                {
                    "file_hashes": self.file_hashes,
                    "chunk_counts": self.chunk_counts,
                    "embedder_model": self.embedder_model,
                    "embedder_fingerprint": self.embedder_fingerprint,
                },
                f,
                indent=2,
            )

    async def save_async(self, path: Path) -> None:
        """Persist to JSON file without blocking the event loop."""
        await asyncio.to_thread(self.save, path)

    @classmethod
    def load(cls, path: Path) -> "IndexMeta":
        """Load from JSON file, or return empty if not found."""
        if not path.exists():
            return cls()
        try:
            with open(path) as f:
                data = json.load(f)
            return cls(
                file_hashes=data.get("file_hashes", {}),
                chunk_counts=data.get("chunk_counts", {}),
                embedder_model=data.get("embedder_model", ""),
                embedder_fingerprint=data.get("embedder_fingerprint", ""),
            )
        except Exception as e:
            logger.warning(f"Failed to load index meta: {e}")
            return cls()


class SearchEngine:
    """Orchestrates the semantic search pipeline.

    Pipeline: chunking → optional contextual enrichment → embedding → storage → query.
    """

    def __init__(
        self,
        content_dir: Path,
        index_dir: Path,
        *,
        embedder_model: str = DEFAULT_EMBEDDER_MODEL,
        contextual_retrieval: bool = False,
        contextual_model: str = "claude-haiku-4-5-20251001",
        anthropic_api_key: str | None = None,
        embed_fn=None,
        model_cache_dir: Path | str | None = None,
        onnx_threads: int | None = None,
        onnx_batch_size: int = DEFAULT_ONNX_BATCH_SIZE,
        query_prefix: str | None = None,
        document_prefix: str | None = None,
        filesystem=None,
        git_backend=None,
        chunk_size: int = 1000,
        chunk_overlap: int = 100,
        heading_context: bool = True,
        mmr_enabled: bool = True,
        mmr_lambda: float = 0.7,
        max_per_file: int = 2,
        candidate_pool_multiplier: int = 6,
        recency_weight: float = 0.0,
        recency_half_life_days: float = 180.0,
        hybrid_enabled: bool = False,
        rrf_k: int = 60,
        bm25_candidate_pool: int = 30,
        rerank_enabled: bool = False,
        rerank_model: str = DEFAULT_RERANK_MODEL,
        rerank_candidates: int = 10,
        rerank_margin: float = 0.1,
        reranker=None,
        noise_floor_question: float | None = None,
        noise_floor_text: float | None = None,
    ):
        """Initialize the search engine.

        Args:
            content_dir: Root directory for content files.
            index_dir: Directory for index persistence.
            embedder_model: Embedder model string. ``onnx:<fastembed model>``
                selects the local ONNX Runtime backend (default:
                ``onnx:BAAI/bge-small-en-v1.5``, see
                :data:`~stash_mcp.embedders.DEFAULT_EMBEDDER_MODEL`); any other
                prefix (``openai:``, ``cohere:``, ``sentence-transformers:``)
                is passed to Pydantic AI's ``Embedder``.
            contextual_retrieval: Whether to use Claude-powered chunk enrichment.
            contextual_model: Model string for contextual retrieval.
            anthropic_api_key: API key for contextual retrieval (required if enabled).
            embed_fn: Optional custom embedding function for testing.
                      Signature: async (texts: list[str]) -> list[list[float]]
                      Takes precedence over ``embedder_model``.
            model_cache_dir: Root directory for locally cached model weights
                (``STASH_MODEL_CACHE_DIR``). The ONNX backend stores its files
                in a ``fastembed`` subdirectory; None lets fastembed pick.
            onnx_threads: onnxruntime intra/inter-op thread count for the
                ``onnx:`` backend (``STASH_SEARCH_ONNX_THREADS``). None keeps
                onnxruntime's default (one thread per host core, which can
                oversubscribe under container CPU limits).
            onnx_batch_size: Maximum documents per FastEmbed inference batch
                (``STASH_SEARCH_ONNX_BATCH_SIZE``). Smaller batches bound the
                ONNX Runtime workspace retained after bulk indexing.
            query_prefix: Instruction prepended to queries for the ``onnx:``
                backend (``STASH_SEARCH_QUERY_PREFIX``). None uses the model's
                documented prefix; ``""`` forces none.
            document_prefix: Same for documents (``STASH_SEARCH_DOCUMENT_PREFIX``).
            filesystem: Optional FileSystem instance for content path filtering.
            git_backend: Optional GitBackend instance for blame-enriched results.
            chunk_size: Number of characters per chunk for the sliding window.
            chunk_overlap: Number of characters to overlap between adjacent chunks.
            heading_context: Fold each chunk's ``path > H1 > H2`` breadcrumb
                into the text that gets embedded. Worth it in proportion to
                how many documents there are to tell apart — measured +0.056
                MRR over 1,097 documents but -0.055 over 52, where a chunk's
                own wording already identifies its source. On by default; turn
                it off for small collections. The breadcrumb is recorded as
                the chunk's context, returned with results, and indexed by
                BM25 regardless of this setting. Ignored when
                ``contextual_retrieval`` is on: the LLM-generated context
                takes its place and is always embedded.
            mmr_enabled: Apply MMR diversification + per-file cap to the
                cosine candidate pool before truncating to max_results.
            mmr_lambda: MMR relevance/diversity balance (1.0 = relevance-only,
                0.0 = diversity-only). Default 0.7.
            max_per_file: Hard cap on chunks from a single file in the
                final result set.
            candidate_pool_multiplier: How many cosine candidates to fetch
                per requested result (e.g. 6 means fetch 30 for max_results=5).
            recency_weight: Blend factor for the git-blame recency boost
                (0.0 = ignore recency, 1.0 = recency only). Off by default.
            recency_half_life_days: Days for the recency boost to decay
                from 1.0 to 0.5. Default 180 (6 months).
            hybrid_enabled: Run BM25 alongside dense retrieval and fuse
                via Reciprocal Rank Fusion before MMR. Requires the
                bm25s dependency. Off by default.
            rrf_k: RRF smoothing constant. 60 is the standard value
                from the original paper.
            bm25_candidate_pool: How many sparse candidates to fetch
                per query before fusion.
            rerank_enabled: Rescore the retrieved shortlist with a
                cross-encoder, which reads query and chunk together instead
                of comparing two independently-made vectors. Off by default:
                it is the biggest precision lever available but costs an
                extra model download and ~10 ms per candidate per query.
            rerank_model: fastembed cross-encoder to use.
            rerank_candidates: How many top candidates to rescore.
            rerank_margin: Only rerank when the two best retrieval scores are
                within this margin of each other — a clear winner is left
                alone. 0 reranks unconditionally.
            reranker: Pre-built reranker (used by tests); when None and
                reranking is enabled, a FastEmbedReranker is created.
        """
        self.content_dir = content_dir
        self.index_dir = index_dir
        self.embedder_model = embedder_model
        self.contextual_retrieval = contextual_retrieval
        self.contextual_model = contextual_model
        self.anthropic_api_key = anthropic_api_key
        self._embed_fn = embed_fn
        self._embedder = None
        self._filesystem = filesystem if filesystem is not None else FileSystem(content_dir)
        self._git_backend = git_backend
        self.index_read_guard: LiveReadGuard | None = None
        self.index_shutdown: asyncio.Event | None = None
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.heading_context = heading_context
        self._document_prefix = document_prefix
        self.mmr_enabled = mmr_enabled
        self.mmr_lambda = mmr_lambda
        self.max_per_file = max_per_file
        self.candidate_pool_multiplier = max(1, candidate_pool_multiplier)
        self.recency_weight = recency_weight
        self.recency_half_life_days = recency_half_life_days
        self.hybrid_enabled = hybrid_enabled
        self.rrf_k = rrf_k
        self.bm25_candidate_pool = bm25_candidate_pool
        self.rerank_enabled = rerank_enabled
        self.rerank_model = rerank_model
        self.rerank_candidates = max(1, rerank_candidates)
        self.rerank_margin = max(0.0, rerank_margin)
        self._reranker = reranker

        # Validate numpy dependency at init time so we fail fast
        # rather than crashing on first file operation.
        if self._embed_fn is None:
            try:
                import numpy as np  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "numpy is required for semantic search. "
                    "Install with: pip install 'stash-mcp[search]'"
                )

        # Fail fast if hybrid is on but the sparse backend isn't installed.
        if self.hybrid_enabled:
            try:
                import bm25s  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "bm25s is required for hybrid search. "
                    "Install with: pip install 'stash-mcp[search-hybrid]'"
                )

        # Resolve the embedding backend BEFORE touching the persisted index:
        # a typo in the model string or a missing provider package must raise
        # here, not after the model-changed check below has wiped a good index.
        #
        # Local ONNX Runtime backend: install the fastembed adapter as the
        # embed_fn so _embed/_embed_query need no provider-specific branches.
        # The adapter validates the model name now (fail fast on typos) but
        # downloads/loads the model on first use, so start-up isn't blocked.
        if self._embed_fn is None and is_onnx_model(embedder_model):
            cache_dir = (
                Path(model_cache_dir) / "fastembed"
                if model_cache_dir is not None
                else None
            )
            self._embed_fn = FastEmbedAdapter(
                onnx_model_name(embedder_model),
                cache_dir=cache_dir,
                threads=onnx_threads,
                batch_size=onnx_batch_size,
                query_prefix=query_prefix,
                document_prefix=document_prefix,
            )

        # Remote / torch providers go through Pydantic AI's Embedder
        self._embedder = self._create_embedder()

        # Same fail-fast-then-lazy-load contract as the embedding backend.
        if self.rerank_enabled and self._reranker is None:
            cache_dir = (
                Path(model_cache_dir) / "fastembed"
                if model_cache_dir is not None
                else None
            )
            self._reranker = FastEmbedReranker(
                rerank_model, cache_dir=cache_dir, threads=onnx_threads
            )

        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.store = VectorStore(index_dir / "vectors.pkl")
        self.meta = IndexMeta.load(index_dir / "index_meta.json")
        self.bm25_store = BM25Store(index_dir)

        # If anything that determines the stored vectors changed, clear the
        # stale index for rebuild — the BM25 store must be wiped in the same
        # block so the two indexes don't drift.
        stale_reason = self._stale_index_reason()
        if stale_reason:
            logger.warning("%s Clearing stale index for rebuild.", stale_reason)
            self.store.clear()
            self.bm25_store.clear()
            self.meta = IndexMeta()
            self.meta.save(self.index_dir / "index_meta.json")

        # Upgrade path: vectors.pkl exists from a pre-hybrid deployment
        # but no BM25 index yet — rebuild it now so the first query
        # doesn't need to wait.
        if (
            self.hybrid_enabled
            and self.store.count > 0
            and self.bm25_store.count == 0
        ):
            logger.info("Building BM25 index from existing vector metadata")
            self.bm25_store.rebuild(self.store._metadata)
            self.bm25_store.save()

        # Persisted chunks may belong to deleted, newly hidden or replaced files.
        # Startup reconciles them before either transport can return results.
        self._ready = False
        self._indexing = False
        self._lock = asyncio.Lock()
        # A candidate whose file identity and indexed digest still match
        # only needs a stat on subsequent queries.
        self._verified_files: dict[str, tuple[str, int, int, int, int, int]] = {}
        # Noise-floor state: probe embeddings depend only on the model, the
        # floor itself on the corpus (see noise_floor). A configured floor
        # replaces the measured one for that kind of input.
        self._noise_floor_overrides = {
            kind: floor
            for kind, floor in (
                ("question", noise_floor_question),
                ("text", noise_floor_text),
            )
            if floor is not None
        }
        self._probe_embeddings: dict[str, list[list[float]]] = {}
        self._probe_locks = {kind: asyncio.Lock() for kind in NOISE_FLOOR_PROBES}
        self._noise_floors: dict[str, tuple[int, float]] = {}

    @property
    def embedder_fingerprint(self) -> str:
        """Identity of everything that determines the stored vectors.

        Two indexes are interchangeable only if this string matches: the model
        decides the vector space, and chunking and the document prefix/heading
        breadcrumb decide what text was fed to it. Retrieval-time settings
        (MMR, recency, hybrid weights) are deliberately excluded — they change
        ranking, not vectors, so they must not force a re-index.
        """
        # Prefer the backend's resolved prefix (the ONNX adapter fills in the
        # model's documented one when the caller passed None); fall back to
        # whatever was configured for backends that don't expose it.
        document_prefix = getattr(
            self._embed_fn, "document_prefix", self._document_prefix or ""
        )
        return "|".join(
            [
                self.embedder_model,
                f"doc:{document_prefix}",
                f"head:{int(self.heading_context)}",
                f"ctx:{int(self.contextual_retrieval)}",
                f"cs:{self.chunk_size}",
                f"co:{self.chunk_overlap}",
            ]
        )

    def _stale_index_reason(self) -> str | None:
        """Explain why the persisted index can't be reused, or None if it can."""
        if not self.meta.file_hashes and self.store.count == 0:
            return None
        if self.meta.embedder_fingerprint:
            if self.meta.embedder_fingerprint == self.embedder_fingerprint:
                return None
            return (
                f"Search index settings changed from "
                f"'{self.meta.embedder_fingerprint}' to "
                f"'{self.embedder_fingerprint}'."
            )
        # Written before fingerprints existed, i.e. before heading breadcrumbs
        # and context-window splitting changed what text gets embedded. The
        # model string alone can't tell us those vectors are still current, and
        # keeping them would mix two encodings in one index forever, so rebuild.
        return (
            "Search index predates the current indexing pipeline "
            "(no fingerprint recorded)."
        )

    def _create_embedder(self):
        """Create and return the Pydantic AI embedder, or None when an embed_fn is set.

        Returns:
            Embedder instance, or None if a custom embed_fn (or the ONNX
            adapter) is in use.

        Raises:
            RuntimeError: If pydantic-ai is not installed.
        """
        if self._embed_fn is not None:
            return None
        try:
            from pydantic_ai import Embedder

            return Embedder(self.embedder_model)
        except ImportError:
            provider, separator, _ = self.embedder_model.partition(":")
            extra = _PYDANTIC_AI_EXTRAS.get(provider) if separator else None
            if extra is None:
                # An unrecognised prefix (or none at all) tells us nothing about
                # which extra to install, so name the ones that exist rather
                # than guessing -- and point at the backend that is already
                # installed, since a dropped prefix is the likeliest way here.
                known = ", ".join(
                    f"'{p}:' (stash-mcp[{e}])" for p, e in _PYDANTIC_AI_EXTRAS.items()
                )
                raise RuntimeError(
                    f"Embedder model {self.embedder_model!r} names no known "
                    f"embedding provider. Local models run on the default "
                    f"install as '{ONNX_PREFIX}<fastembed model>', e.g. "
                    f"{DEFAULT_EMBEDDER_MODEL!r}. The providers handled by "
                    f"pydantic-ai, which is not installed, are: {known}."
                )
            hint = (
                f"pydantic-ai is required for the '{provider}:' embedding provider. "
                f"Install with: pip install 'stash-mcp[{extra}]'"
            )
            if provider == "sentence-transformers":
                # sentence-transformers:<m> -> onnx:sentence-transformers/<m>
                model = self.embedder_model.partition(":")[2]
                model = model.removeprefix("sentence-transformers/")
                hint += (
                    " (Docker: build with --build-arg SEARCH_EXTRA=search-torch), "
                    f"or switch to 'onnx:sentence-transformers/{model}' to run the "
                    "same model on ONNX Runtime with the default image"
                )
            raise RuntimeError(hint)

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a list of document texts using the configured embedder.

        Args:
            texts: Texts to embed.

        Returns:
            List of embedding vectors.
        """
        if self._embed_fn is not None:
            return await self._embed_fn(texts)

        result = await self._embedder.embed_documents(texts)
        return result.embeddings

    async def _embed_query(self, text: str) -> list[float]:
        """Embed a single query text using the configured embedder.

        Uses the query-specific embedding path which some providers
        (e.g. Cohere) optimise differently from document embeddings.

        Args:
            text: Query text to embed.

        Returns:
            Single embedding vector.
        """
        if self._embed_fn is not None:
            # Backends that distinguish queries from documents (the ONNX
            # adapter's instruction prefixes) expose embed_query; a plain
            # async callable — the documented embed_fn contract — does not.
            embed_query = getattr(self._embed_fn, "embed_query", None)
            if embed_query is not None:
                return await embed_query(text)
            result = await self._embed_fn([text])
            return result[0]

        result = await self._embedder.embed_query(text)
        return result.embeddings[0]

    async def _contextualise_chunk(
        self, chunk: str, full_document: str
    ) -> str | None:
        """Generate contextual preamble for a chunk using Claude.

        Args:
            chunk: The chunk content.
            full_document: The full document content.

        Returns:
            Context string, or None if contextual retrieval is disabled/unavailable.
        """
        if not self.contextual_retrieval or not self.anthropic_api_key:
            return None

        try:
            import anthropic

            # Truncate document to stay within context window
            if len(full_document) > MAX_CONTEXTUAL_DOCUMENT_CHARS:
                full_document = full_document[:MAX_CONTEXTUAL_DOCUMENT_CHARS] + "\n...[truncated]"

            client = anthropic.AsyncAnthropic(api_key=self.anthropic_api_key)
            prompt = (
                f"<document>{full_document}</document>\n"
                f"Here is the chunk we want to situate within the whole document:\n"
                f"<chunk>{chunk}</chunk>\n"
                f"Please give a short succinct context to situate this chunk "
                f"within the overall document for the purposes of improving "
                f"search retrieval of the chunk. "
                f"Answer only with the succinct context and nothing else."
            )
            response = await client.messages.create(
                model=self.contextual_model,
                max_tokens=200,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text
        except Exception as e:
            logger.warning(f"Contextual retrieval failed: {e}")
            return None

    async def _read_index_input(self, reader, *args, **kwargs):
        """Return local input only after verifying its Git layout and checkout generation."""
        def checked():
            guard = self.index_read_guard.read() if self.index_read_guard else nullcontext()
            with guard, self._filesystem.git_metadata_snapshot():
                return reader(*args, **kwargs)

        while True:
            try:
                return await asyncio.to_thread(checked)
            except (PublicationInProgressError, ContentLayoutChangedError):
                # Never turn a refused read into an empty document or an eviction.
                if self.index_shutdown is not None and self.index_shutdown.is_set():
                    raise
                await asyncio.sleep(0.25)

    async def _index_inputs(self, paths: list[str]):
        def read_batch(start: int):
            batch = []
            characters = 0
            for path in paths[start:start + 32]:
                content = self._filesystem.try_read_text(path, discoverable_only=True)
                batch.append((path, content))
                characters += len(content) if content is not None else 0
                if characters >= 1024 * 1024:
                    break  # A large file can be read individually.
            return batch

        start = 0
        while start < len(paths):
            batch = await self._read_index_input(read_batch, start)
            for entry in batch:
                yield entry
            start += len(batch)

    async def build_index(self, file_paths: list[str] | None = None) -> int:
        """Reconcile the index against a complete list of discovered files.

        Retain matching chunks and evict entries missing from discovery.
        Reads, embedding and writes yield to the event loop while the index
        lock queues incremental changes behind the reconciliation.

        Args:
            file_paths: Relative paths to index; by default discover the current files.

        Returns:
            Total number of chunks indexed.
        """
        async with self._lock:
            if file_paths is None:
                file_paths = await self._read_index_input(self._filesystem.list_all_files)
            return await self._build_index_locked(file_paths)

    async def _build_index_locked(self, file_paths: list[str], *, force: bool = False) -> int:
        self._indexing = True
        self._ready = False
        try:
            # A saved index may have rows for files missing from discovery.
            # Remove those from both stores, including rows missing a hash.
            listed = {_normalize_path(path) for path in file_paths}
            counts = Counter(m["file_path"] for m in self.store._metadata)
            # A prior interrupted save can leave the vector file and the
            # metadata sidecar at different revisions.
            mismatched = {
                m["file_path"] for m in self.store._metadata
                if m.get("content_hash") != self.meta.file_hashes.get(m["file_path"])
            }
            cached = set(counts) | set(self.meta.file_hashes) | set(self.meta.chunk_counts)
            self._remove_files_locked(cached - listed)

            total = 0
            changed_since_save = 0
            async for path, content in self._index_inputs(file_paths):
                key = _normalize_path(path)
                if content is None or "\x00" in content:
                    # Only evict what the index knows: scanning every cached
                    # chunk for each never-indexed binary file is quadratic.
                    if key in cached or key in self._verified_files:
                        self._remove_files_locked({key})
                    continue

                count = self.meta.chunk_counts.get(key, 0)
                if (
                    not force
                    and key not in mismatched
                    and count > 0
                    and counts[key] == count
                    and self.meta.file_hashes.get(key) == _content_hash(content)
                ):
                    total += count
                    continue

                total += await self._index_file_locked(key, content)
                changed_since_save += 1
                if changed_since_save == 10:
                    await self._save_locked()
                    changed_since_save = 0

            self.meta.embedder_model = self.embedder_model
            self.meta.embedder_fingerprint = self.embedder_fingerprint
            await self._save_locked()
            self._ready = True
            return total
        finally:
            self._indexing = False

    async def _save_locked(self) -> None:
        """Persist one consistent state while all index mutations are serialized."""
        async def persist():
            await self.store.save_async()
            await self.meta.save_async(self.index_dir / "index_meta.json")
            if self.hybrid_enabled and self.bm25_store.dirty:
                await asyncio.to_thread(self.bm25_store.rebuild, self.store._metadata)
                await self.bm25_store.save_async()

        # Shutdown can cancel startup while a worker thread is writing. Keep
        # the index lock until that save finishes before allowing another writer.
        saving = asyncio.create_task(persist())
        try:
            await asyncio.shield(saving)
        except asyncio.CancelledError:
            await saving
            raise

    def _remove_files_locked(self, keys: set[str]) -> None:
        if self.store.remove_by_files(keys):
            self.bm25_store.mark_dirty()
        for key in keys:
            self._verified_files.pop(key, None)
            self.meta.file_hashes.pop(key, None)
            self.meta.chunk_counts.pop(key, None)

    async def _fit_windows_to_context(
        self,
        windows: list[tuple[int, str]],
        normalized_path: str,
        content: str,
    ) -> list[tuple[int, str]]:
        """Re-split any window the embedding model would truncate.

        ``chunk_size`` is in characters, but models cap *tokens* — markdown and
        code tokenize densely enough that the default 1000-character chunk can
        exceed a 256-token window, and the overflow is dropped silently by the
        tokenizer. Backends that can report their context window (the ONNX
        adapter's ``measure_visible_chars``) let us detect that and split the
        offending window into pieces that fit, so no text goes unembedded.

        No-op for backends without the measurement hook, and for the common
        case where everything already fits.
        """
        measure = getattr(self._embed_fn, "measure_visible_chars", None)
        if measure is None or not windows:
            return windows

        pending = list(windows)
        fitted: list[tuple[int, str]] = []
        split_count = 0
        # Each pass either accepts a window or splits it strictly smaller, and
        # the floor stops a backend that reports an absurdly small window from
        # looping forever.
        for _ in range(_MAX_FIT_PASSES):
            if not pending:
                break
            texts = self._embed_texts_for(normalized_path, content, pending)
            visible = await measure(texts)
            if visible is None:
                return windows

            still_pending: list[tuple[int, str]] = []
            for (offset, chunk), embed_text, room in zip(pending, texts, visible):
                # `room` counts characters of the *embedded* text, which may
                # carry a context prefix; charge that overhead to the chunk.
                budget = room - (len(embed_text) - len(chunk))
                if budget >= len(chunk) - _FIT_SLACK_CHARS or budget < _MIN_FIT_CHARS:
                    fitted.append((offset, chunk))
                    continue
                split_count += 1
                for inner_offset, piece in _chunk_text_sliding_window_with_offsets(
                    chunk, *_even_split_params(len(chunk), budget, self.chunk_overlap)
                ):
                    still_pending.append((offset + inner_offset, piece))
            pending = still_pending

        fitted.extend(pending)
        fitted.sort(key=lambda pair: pair[0])
        if split_count:
            logger.info(
                "Split %d oversized chunk(s) in %s to fit the embedding "
                "model's context window (%d chunks total)",
                split_count,
                normalized_path,
                len(fitted),
            )
        return fitted

    def _embed_texts_for(
        self, normalized_path: str, content: str, windows: list[tuple[int, str]]
    ) -> list[str]:
        """The texts that will actually be embedded for these windows.

        Used when measuring the context window. The contextual-retrieval
        preamble is not known until it is generated, so its (bounded, ~200
        token) length is approximated by the heading breadcrumb instead —
        with ``STASH_CONTEXTUAL_RETRIEVAL=true`` the budget is therefore
        optimistic and long chunks may still be truncated.
        """
        if not (self.contextual_retrieval or self.heading_context):
            return [chunk for _, chunk in windows]
        crumbs = _heading_breadcrumbs(
            normalized_path, content, [offset for offset, _ in windows]
        )
        return [f"{crumb}\n\n{chunk}" for crumb, (_, chunk) in zip(crumbs, windows)]

    async def _index_file_locked(self, normalized_path: str, content: str) -> int:
        """Index text read or validated by the caller while holding the index lock."""
        self._remove_files_locked({normalized_path})
        windows = _chunk_text_sliding_window_with_offsets(
            content, self.chunk_size, self.chunk_overlap
        )
        if not windows:
            return 0
        windows = await self._fit_windows_to_context(windows, normalized_path, content)

        content_h = _content_hash(content)
        metadata_list: list[dict] = []
        texts_to_embed: list[str] = []

        # Where each chunk sits in the document, computed for the whole file
        # in one pass. Always recorded so results can show it; only folded
        # into the embedding when heading_context asks for it.
        breadcrumbs = (
            [None] * len(windows)
            if self.contextual_retrieval
            else _heading_breadcrumbs(
                normalized_path, content, [offset for offset, _ in windows]
            )
        )

        for i, ((_offset, chunk), breadcrumb) in enumerate(zip(windows, breadcrumbs)):
            context = breadcrumb
            if self.contextual_retrieval:
                context = await self._contextualise_chunk(chunk, content)

            embed_text = (
                f"{context}\n\n{chunk}"
                if context and (self.contextual_retrieval or self.heading_context)
                else chunk
            )
            texts_to_embed.append(embed_text)

            meta = ChunkMetadata(
                file_path=normalized_path,
                chunk_index=i,
                content=chunk,
                context=context,
                content_hash=content_h,
            )
            metadata_list.append(asdict(meta))

        embeddings = await self._embed(texts_to_embed)
        self.store.add(embeddings, metadata_list)
        self.bm25_store.mark_dirty()

        self.meta.file_hashes[normalized_path] = content_h
        self.meta.chunk_counts[normalized_path] = len(metadata_list)
        # Record what produced these vectors so a later config change (model,
        # chunking, prefixes, breadcrumbs) is detected and the index rebuilt.
        self.meta.embedder_model = self.embedder_model
        self.meta.embedder_fingerprint = self.embedder_fingerprint

        return len(metadata_list)

    async def index_file(
        self, relative_path: str, *, content: str | None = None
    ) -> int:
        """Index or re-index a single file (public API).

        Acquires the lock, indexes the file, and persists to disk.
        Used for incremental updates from event listeners.

        Args:
            relative_path: Relative path to the file.
            content: Optional file content (read from disk if not provided).

        Returns:
            Number of chunks indexed.
        """
        async with self._lock:
            chunks = await self._refresh_file_locked(relative_path, content)
            await self._save_locked()
            return chunks

    async def _refresh_file_locked(self, path: str, content: str | None = None) -> int:
        key = _normalize_path(path)
        current = await self._read_index_input(
            self._filesystem.try_read_text, path, discoverable_only=True
        )
        if current is None or "\x00" in current:
            self._remove_files_locked({key})
            return 0
        if content is None or self.index_read_guard is not None:
            content = current
        return await self._index_file_locked(key, content)

    async def remove_file(self, relative_path: str) -> None:
        """Remove a file and its persisted hash from the index."""
        async with self._lock:
            self._remove_files_locked({_normalize_path(relative_path)})
            await self._save_locked()

    async def move_file_index(self, old_path: str, new_path: str) -> None:
        """Evict the old path and evaluate the new path under its current visibility rules."""
        async with self._lock:
            await self._refresh_file_locked(new_path)
            if _normalize_path(old_path) != _normalize_path(new_path):
                self._remove_files_locked({_normalize_path(old_path)})
            await self._save_locked()

    def _stale_paths(self, hashes: dict[str, str]) -> set[str]:
        """Find cached documents whose current visibility or content has changed."""
        with self._filesystem.git_metadata_snapshot():
            stale = set()
            for path, digest in hashes.items():
                resolved = self._filesystem._discoverable_file_path(path)
                if resolved is None:
                    stale.add(path)
                    continue
                try:
                    st = resolved.stat()
                except OSError:
                    stale.add(path)
                    continue
                version = (
                    digest, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
                )
                if self._verified_files.get(path) != version:
                    text = self._filesystem.try_read_text(path, discoverable_only=True)
                    if text is None or _content_hash(text) != digest:
                        stale.add(path)
                        continue
                    self._verified_files[path] = version
        return stale

    async def _evict_stale_locked(self, hashes: dict[str, str]) -> bool:
        """Recheck each distinct cached candidate before its text can be used."""
        invalid = await asyncio.to_thread(self._stale_paths, hashes)
        if not invalid:
            return False
        self._remove_files_locked(invalid)
        await self._save_locked()
        return True

    def _retrieve_candidates(
        self, query: str, query_embedding: list[float], fetch_n: int
    ) -> list[dict]:
        if (
            self.hybrid_enabled
            and self.bm25_store.count > 0
            and not self.bm25_store.dirty
        ):
            # Hybrid: run both retrievers, fuse via RRF, then MMR
            # over the fused candidate set. We skip BM25 (and fall
            # back to dense-only below) when the BM25 index is
            # dirty — fusing fresh dense results with a stale
            # sparse index would produce inconsistent rankings.
            dense = self.store.search(query_embedding, top_n=fetch_n)
            sparse = self.bm25_store.search(
                query, top_n=self.bm25_candidate_pool
            )
            fused = _rrf_fuse(dense, sparse, k=self.rrf_k)
            # Hydrate sparse-only entries (which lack content/context)
            # by looking up the full metadata from the vector store.
            # VectorStore.metadata_index is cached across queries and
            # only rebuilt on mutations, so the lookup is O(1) per
            # candidate without paying O(N) on every search.
            meta_lookup = self.store.metadata_index
            hydrated: list[dict] = []
            for r in fused:
                if r.get("content"):
                    hydrated.append(r)
                    continue
                key = (
                    r.get("file_path", ""),
                    int(r.get("chunk_index", 0)),
                )
                meta = meta_lookup.get(key)
                if meta is None:
                    continue
                merged = dict(meta)
                merged["score"] = r.get("score", 0.0)
                hydrated.append(merged)
            if self.mmr_enabled:
                # Rank on the fused score, not cosine: otherwise MMR
                # re-sorts by the dense signal alone and BM25 can only
                # widen the pool, never change the order.
                raw_results = self.store.mmr_rerank(
                    query_embedding,
                    hydrated,
                    top_n=fetch_n,
                    mmr_lambda=self.mmr_lambda,
                    max_per_file=self.max_per_file,
                    relevance=[r.get("score", 0.0) for r in hydrated],
                )
            else:
                raw_results = hydrated[:fetch_n]
        elif self.mmr_enabled:
            raw_results = self.store.search_mmr(
                query_embedding,
                top_n=fetch_n,
                candidate_pool=fetch_n,
                mmr_lambda=self.mmr_lambda,
                max_per_file=self.max_per_file,
            )
        else:
            raw_results = self.store.search(query_embedding, top_n=fetch_n)

        return raw_results

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        file_types: list[str] | None = None,
        min_similarity: float | None = None,
    ) -> list[SearchResult]:
        """Search for relevant content.

        Args:
            query: Search query text.
            max_results: Maximum number of results.
            file_types: Optional list of file extensions to filter (e.g. [".md", ".py"]).
            min_similarity: Drop results whose query-to-chunk cosine similarity
                is below this, so a query the store has nothing on returns
                nothing instead of its nearest neighbours. ``noise_floor``
                gives a threshold measured for this index.

        Returns:
            List of SearchResult sorted by relevance.
        """
        if not self._ready or self.store.count == 0:
            return []

        query_embedding = await self._embed_query(query)

        # Fetch a larger candidate pool so MMR + per-file cap + file_types
        # filter have room to work. file_types over-fetches further since
        # the filter happens post-retrieval.
        candidate_pool = max(
            max_results * self.candidate_pool_multiplier,
            max_results,
        )
        fetch_n = candidate_pool * 3 if file_types else candidate_pool

        async with self._lock:
            if not self._ready:
                return []
            while True:
                raw_results = self._retrieve_candidates(query, query_embedding, fetch_n)
                hashes = {r["file_path"]: r["content_hash"] for r in raw_results}
                if not await self._evict_stale_locked(hashes):
                    break

            # ``score`` is whatever this path ranked on — normalised fusion,
            # later a cross-encoder logit or a recency blend — and none of
            # those say whether the best hit is any good. The cosine does, so
            # carry it alongside from here on.
            similarities = self.store.cosine_similarities(
                query_embedding,
                [
                    (r.get("file_path", ""), int(r.get("chunk_index", 0)))
                    for r in raw_results
                ],
            )
            raw_results = [
                {**r, "similarity": similarity}
                for r, similarity in zip(raw_results, similarities)
            ]

        if min_similarity is not None:
            raw_results = [
                r
                for r in raw_results
                if r["similarity"] is not None and r["similarity"] >= min_similarity
            ]

        if file_types:
            raw_results = [
                r
                for r in raw_results
                if any(r.get("file_path", "").endswith(ext) for ext in file_types)
            ]

        # Cross-encoder rescoring of the shortlist. Runs after the file_types
        # filter (no point scoring candidates that were filtered out) and
        # before the recency blend, so recency adjusts the cross-encoder's
        # judgement rather than the retriever's.
        if (
            self.rerank_enabled
            and self._reranker is not None
            and raw_results
            and self._should_rerank(raw_results)
        ):
            raw_results = await self._rerank_results(query, raw_results)

        # Blame is needed up-front only when recency reranking is on
        # (it needs every candidate's timestamp before truncation). When
        # recency is off, defer the fetch until after truncation so we
        # only pay for the files that actually make it into the result.
        blame_cache: dict[str, list] = {}
        recency_enabled = (
            self.recency_weight > 0
            and self._git_backend is not None
            and raw_results
        )
        if recency_enabled:
            unique_paths = list({
                r.get("file_path", "")
                for r in raw_results
                if r.get("file_path")
            })
            blame_cache = await self._fetch_blame_batch(unique_paths)

            # Min-max normalize the candidate scores into [0, 1] before
            # blending with the recency boost (which is already in that
            # range). Without this, the dense path's cosine scores (~0–1)
            # and the hybrid path's RRF scores (~0.01–0.05) would blend
            # very differently against the same recency weight, letting
            # recency disproportionately dominate the fused-score path.
            scores = [float(r.get("score", 0.0)) for r in raw_results]
            smin, smax = min(scores), max(scores)
            span = smax - smin

            def _normalize(s: float) -> float:
                if span <= 0:
                    return 0.5  # all equal — treat semantic as neutral
                return (s - smin) / span

            reranked = []
            for r in raw_results:
                semantic = _normalize(float(r.get("score", 0.0)))
                ts = self._most_recent_timestamp(
                    blame_cache.get(r.get("file_path", ""), [])
                )
                recency = self._recency_boost(ts)
                final = (
                    semantic * (1 - self.recency_weight)
                    + recency * self.recency_weight
                )
                rr = dict(r)
                rr["score"] = final
                reranked.append(rr)
            reranked.sort(key=lambda d: d.get("score", 0.0), reverse=True)
            raw_results = reranked

        results: list[SearchResult] = []
        for r in raw_results:
            fp = r.get("file_path", "")
            results.append(
                SearchResult(
                    file_path=fp,
                    chunk_index=r.get("chunk_index", 0),
                    content=r.get("content", ""),
                    context=r.get("context"),
                    score=r.get("score", 0.0),
                    similarity=r.get("similarity"),
                )
            )
            if len(results) >= max_results:
                break

        if self._git_backend is not None and results:
            # Backfill blame for any final-result files not already in
            # the cache (i.e. the recency-off path that skipped the
            # candidate-pool fetch).
            missing_paths = list({
                r.file_path
                for r in results
                if r.file_path and r.file_path not in blame_cache
            })
            if missing_paths:
                fetched = await self._fetch_blame_batch(missing_paths)
                blame_cache.update(fetched)
            for result in results:
                blame_lines = blame_cache.get(result.file_path)
                if blame_lines:
                    await self._enrich_with_blame(result, blame_lines)

        # Reranking or blame may have yielded while a candidate moved or
        # disappeared. Recheck the returned paths before publishing snippets.
        if results and (self.rerank_enabled or self._git_backend is not None):
            returned = {result.file_path: hashes[result.file_path] for result in results}
            async with self._lock:
                invalid = await asyncio.to_thread(self._stale_paths, returned)
            results = [result for result in results if result.file_path not in invalid]
        return results

    async def noise_floor(self, kind: str = "question") -> float | None:
        """Similarity that input unrelated to this store still reaches.

        A raw cosine cannot be read on its own: its scale belongs to the
        embedding model (unrelated text scores ~0.65 on bge-small, ~0.25 on
        MiniLM) and shifts with the corpus and with the shape of the input. So
        the floor is measured rather than configured — a fixed set of probes on
        subjects no one store is likely to hold is run against the index, and
        the floor is a robust upper bound on their best matches: the median
        plus ``NOISE_FLOOR_SIGMAS`` robust standard deviations (1.4826 x MAD).
        Median-based because a store will be on-topic for a few of the probes,
        and a mean would let those few drag the floor above real matches.

        A result at or above the floor matches better than unrelated input
        does; one below it is a nearest neighbour, not evidence the store
        covers the query.

        Args:
            kind: ``"question"`` for natural-language queries, ``"text"`` for
                raw working text (command output, logs, diffs, source), which
                sits on a higher baseline.

        Returns:
            The configured floor for *kind* if there is one
            (``STASH_SEARCH_NOISE_FLOOR`` / ``_TEXT``); otherwise the measured
            floor, or None while the index is empty.

        Raises:
            ValueError: If *kind* is not one of the above.
        """
        probes = NOISE_FLOOR_PROBES.get(kind)
        if probes is None:
            raise ValueError(
                f"Unknown noise floor kind {kind!r}; expected one of: "
                f"{', '.join(sorted(NOISE_FLOOR_PROBES))}"
            )
        if kind in self._noise_floor_overrides:
            return self._noise_floor_overrides[kind]
        if not self._ready or self.store.count == 0:
            return None

        embeddings = self._probe_embeddings.get(kind)
        if embeddings is None:
            # Single-flight per kind: searches that arrive while the first is
            # still embedding wait for its result instead of each paying for
            # the whole probe set. A lock of its own, so the index lock is
            # never held across a (possibly remote) embedding call.
            async with self._probe_locks[kind]:
                embeddings = self._probe_embeddings.get(kind)
                if embeddings is None:
                    embeddings = [await self._embed_query(probe) for probe in probes]
                    self._probe_embeddings[kind] = embeddings

        async with self._lock:
            generation = self.store.generation
            cached = self._noise_floors.get(kind)
            if cached is not None and cached[0] == generation:
                return cached[1]
            # Calibrate on the visible corpus. Only a generation change pays
            # for a full check; a warm search checks its shortlist alone.
            await self._evict_stale_locked(self.meta.file_hashes)
            generation = self.store.generation
            tops = sorted(self.store.best_similarities(embeddings))
        if not tops:
            return None
        median = _median(tops)
        spread = _median(sorted(abs(t - median) for t in tops))
        floor = median + NOISE_FLOOR_SIGMAS * 1.4826 * spread
        self._noise_floors[kind] = (generation, floor)
        return floor

    def _decide_rerank_scores(self, results: list[dict]) -> list[float]:
        """Scores the skip decision looks at (separated out for testing)."""
        return [float(r.get("score", 0.0)) for r in results]

    def _should_rerank(self, results: list[dict]) -> bool:
        """Whether the cross-encoder is worth running on this result set.

        Reranking costs roughly 20 ms per candidate and buys nothing when
        retrieval has already produced a clear winner, so it runs only when
        the two best scores are within ``rerank_margin`` of each other — the
        contested case where a second opinion can change the answer. Measured
        on a 42-query documentation benchmark, the default margin skipped 29%
        of queries and cut mean latency from 218 ms to 160 ms with no change
        in ranking quality. Set it to 0 to rerank unconditionally.

        The two best scores are used rather than the first two entries: MMR
        returns candidates in diversity order, so the list is not necessarily
        sorted by score.
        """
        if self.rerank_margin <= 0 or len(results) < 2:
            return True
        best, runner_up = sorted(self._decide_rerank_scores(results), reverse=True)[:2]
        return (best - runner_up) < self.rerank_margin

    async def _rerank_results(self, query: str, results: list[dict]) -> list[dict]:
        """Rescore the top candidates with the cross-encoder and reorder them.

        Only ``rerank_candidates`` entries are scored — the cost is one model
        pass per candidate — and the rest keep their retrieval order behind
        them. A failure here (e.g. the model can't be downloaded) must not
        take search down, so it logs and returns the input untouched.
        """
        shortlist = results[: self.rerank_candidates]
        tail = results[self.rerank_candidates:]
        # Score the raw chunk, deliberately *without* the heading breadcrumb
        # that the embedding sees. Cross-encoders are trained on natural
        # (query, passage) pairs and the "path > heading" prefix reads as
        # noise: measured over 24 queries on this repo, including it scored
        # MRR 0.868 against 0.938 for the chunk alone (and 0.904 for no
        # reranking at all), with the damage concentrated in code chunks.
        documents = [r.get("content", "") for r in shortlist]
        try:
            scores = await self._reranker.rerank(query, documents)
        except Exception as e:
            logger.warning(
                "Reranking failed (%s); falling back to retrieval order", e
            )
            return results
        if len(scores) != len(shortlist):
            logger.warning(
                "Reranker returned %d scores for %d candidates; "
                "falling back to retrieval order",
                len(scores),
                len(shortlist),
            )
            return results

        rescored = []
        for candidate, score in zip(shortlist, scores):
            item = dict(candidate)
            item["score"] = float(score)
            rescored.append(item)
        rescored.sort(key=lambda d: d["score"], reverse=True)

        # The tail was never scored by the cross-encoder, and its retrieval
        # scores live on a different scale (cosine or normalised fusion).
        # Restate them strictly below the shortlist, preserving retrieval
        # order among themselves, so a downstream stage that compares scores
        # (the recency blend) can never float an unscored item to the top.
        floor = min((item["score"] for item in rescored), default=0.0)
        demoted = [
            {**item, "score": floor - 1.0 - position}
            for position, item in enumerate(tail)
        ]
        return rescored + demoted

    async def _fetch_blame_batch(
        self, file_paths: list[str]
    ) -> dict[str, list]:
        """Fetch blame for many files in parallel, returning {path: lines}."""

        async def _one(path: str) -> tuple[str, list]:
            try:
                lines = await asyncio.to_thread(self._git_backend.blame, path)
            except Exception as e:
                logger.debug("blame fetch failed for %s: %s", path, e)
                return path, []
            return path, lines or []

        pairs = await asyncio.gather(*(_one(p) for p in file_paths))
        return dict(pairs)

    @staticmethod
    def _most_recent_timestamp(blame_lines: list):
        """Return the most recent timestamp in a blame line list, or None."""
        if not blame_lines:
            return None
        return max(bl.timestamp for bl in blame_lines)

    def _recency_boost(self, last_changed_at) -> float:
        """Exponential-decay boost in [0, 1]. Files without history → 0.5."""
        if last_changed_at is None:
            return 0.5
        from datetime import datetime, timezone

        ts = last_changed_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - ts).days
        if self.recency_half_life_days <= 0:
            return 1.0 if age_days <= 0 else 0.0
        return math.exp(-math.log(2) * max(age_days, 0) / self.recency_half_life_days)

    async def _enrich_with_blame(
        self, result: "SearchResult", blame_lines: list
    ) -> None:
        """Populate blame fields on *result* from a pre-fetched blame list.

        Scopes blame to the chunk's line range when possible, then takes
        the most recent line in that range.
        """
        if not blame_lines:
            return

        # Find the chunk in the file to determine its line range
        relevant = blame_lines  # default: all lines
        try:
            file_content = await asyncio.to_thread(
                self._filesystem.try_read_text, result.file_path, discoverable_only=True
            )
            if file_content is None:
                return
            chunk_start = file_content.find(result.content)
            if chunk_start != -1:
                chunk_end = chunk_start + len(result.content)
                start_line = file_content[:chunk_start].count("\n") + 1
                end_line = file_content[:chunk_end].count("\n") + 1
                scoped = [
                    bl
                    for bl in blame_lines
                    if start_line <= bl.line_number <= end_line
                ]
                if scoped:
                    relevant = scoped
        except Exception as e:
            logger.debug(
                "Could not scope blame to chunk lines for %s: %s",
                result.file_path,
                e,
            )

        most_recent = max(relevant, key=lambda bl: bl.timestamp)
        result.last_changed_at = most_recent.timestamp.isoformat()
        result.changed_by = most_recent.author
        result.commit_message = most_recent.summary

    async def reindex(self) -> int:
        """Re-embed every file currently discoverable in the content store."""
        async with self._lock:
            file_paths = await self._read_index_input(self._filesystem.list_all_files)
            return await self._build_index_locked(file_paths, force=True)

    @property
    def ready(self) -> bool:
        """Whether the index is built and ready for queries."""
        return self._ready

    @property
    def indexing(self) -> bool:
        """Whether the index is currently being built."""
        return self._indexing

    @property
    def indexed_files(self) -> int:
        """Number of indexed files."""
        return len(self.meta.file_hashes)

    @property
    def indexed_chunks(self) -> int:
        """Number of indexed chunks."""
        return self.store.count
