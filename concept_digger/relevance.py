"""
Relevance filter for /dig: a local sentence-transformer scores every category and page a dig
reaches against the seed category's subject, and the dig drops what scores below THRESHOLD.

A dropped category is not traversed, so the off-topic subtrees a Wikipedia category tree drifts
into (a few levels below "Food ingredients": tomato shortages, wild plum species, TV shows) are
neither returned nor hydrated.

How a node is scored
- The subject ("anchor") is the seed's title embedding plus the centroid of its direct
  children's embeddings. A title like "Food ingredients" is two words; the seed's own children
  (almost all on-topic) say much better what the category is about.
- A page is read as its title plus the start of its Wikipedia abstract; a category by its title.
- The score is the cosine similarity to the anchor; below THRESHOLD the node is dropped.
- The seed's direct children are always kept: drift starts below them, and an ambiguous title
  ("Category:Krypton", also Superman's planet) would otherwise cut a whole on-topic subtree.
- THRESHOLD keeps >= 90% of on-topic nodes on every benchmark set, so the filter removes clear
  drift, not every off-topic node.

The model, threshold and scoring above are fixed here on purpose, not configured: they were
chosen together by benchmarking against LLM relevance labels (docs/relevance-filter.md), and a
threshold only means something for the model and scoring it was tuned with. Change them only by
re-running that benchmark.

Relevance is relative to the seed, so nothing is deleted from the graph cache: a /dig marks the
nodes it dropped as off-topic for its seed (GraphStore.mark_relevance), /graph and /graph/data
hide them when that seed is the root, and /export re-applies the filter. Another seed's dig still
finds and scores them. Pages dropped on their title alone (abstract not fetched) are not marked.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from typing import Dict, Optional, Sequence

import numpy as np

logger = logging.getLogger(__name__)

MODEL_NAME = "BAAI/bge-base-en-v1.5"
MODEL_REVISION = "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a"  # the commit that was benchmarked
THRESHOLD = 0.57
ABSTRACT_CHARS = 300  # the start of an abstract is enough to tell what a page is about
EMBEDDING_CACHE_SIZE = 100_000  # node texts kept in memory (768 float32 each: ~300 MB at most)


def display_name(uri: str) -> str:
    return uri.replace("Category:", "").replace("_", " ")


def node_text(uri: str, abstract: Optional[str] = None) -> str:
    """What the model reads for a node: its title, plus the start of its abstract when known."""
    title = display_name(uri)
    if abstract and not uri.startswith("Category:"):
        return f"{title}. {abstract[:ABSTRACT_CHARS]}"
    return title


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n else v


class RelevanceFilter:
    """A loaded sentence-transformer plus an in-memory cache of node embeddings."""

    def __init__(self, model=None, threshold: float = THRESHOLD):
        if model is None:
            from sentence_transformers import SentenceTransformer  # heavy import (torch)

            model = SentenceTransformer(MODEL_NAME, revision=MODEL_REVISION, device="cpu")
            logger.info("relevance model loaded: %s (threshold %.3f)", MODEL_NAME, threshold)
        self.model = model
        self.threshold = threshold
        self._cache: "OrderedDict[str, np.ndarray]" = OrderedDict()
        self._lock = threading.Lock()  # one encode at a time: torch already uses every core

    def embed_sync(self, texts: Sequence[str]) -> np.ndarray:
        """Unit-length embeddings of `texts`, one row each."""
        with self._lock:
            missing = [t for t in dict.fromkeys(texts) if t not in self._cache]
            if missing:
                vectors = self.model.encode(
                    missing, batch_size=64, normalize_embeddings=True, show_progress_bar=False,
                )
                for text, vec in zip(missing, vectors):
                    self._cache[text] = np.asarray(vec, dtype=np.float32)
            rows = []
            for t in texts:
                self._cache.move_to_end(t)
                rows.append(self._cache[t])
            while len(self._cache) > EMBEDDING_CACHE_SIZE:
                self._cache.popitem(last=False)
        return np.vstack(rows) if rows else np.zeros((0, 0), dtype=np.float32)

    async def embed(self, texts: Sequence[str]) -> np.ndarray:
        """embed_sync, off the event loop."""
        return await asyncio.to_thread(self.embed_sync, texts)

    def for_seed(self, seed: str) -> "SeedRelevance":
        return SeedRelevance(self, seed)


class SeedRelevance:
    """Relevance decisions for one seed within one dig.

    The first call to keep() must be for the seed's direct children (the order a dig visits
    them in). Those are always kept: editors filed them under the seed on purpose, and the drift
    starts below them. Their centroid becomes part of the anchor every later node is compared to.
    """

    def __init__(self, relevance: RelevanceFilter, seed: str):
        self.relevance = relevance
        self.seed = seed
        self.anchor: Optional[np.ndarray] = None
        self.decided: Dict[str, bool] = {}
        self.scores: Dict[str, float] = {}

    @property
    def dropped(self) -> int:
        return sum(not kept for kept in self.decided.values())

    async def keep(self, nodes: Dict[str, Optional[str]]) -> set:
        """The subset of `nodes` (uri -> abstract or None) that is on-topic for the seed."""
        pending = [u for u in nodes if u not in self.decided]
        if pending:
            vectors = await self.relevance.embed([node_text(u, nodes[u]) for u in pending])
            direct_children = self.anchor is None
            if direct_children:
                title = (await self.relevance.embed([display_name(self.seed)]))[0]
                self.anchor = _unit(_unit(title) + _unit(vectors.mean(axis=0)))
            for uri, score in zip(pending, (vectors @ self.anchor).astype(float).tolist()):
                self.scores[uri] = score
                self.decided[uri] = direct_children or score >= self.relevance.threshold
        return {u for u in nodes if self.decided[u]}


_default: Optional[RelevanceFilter] = None
_default_lock = threading.Lock()


def default_filter() -> RelevanceFilter:
    """The process-wide filter with the benchmarked model, loaded on first use."""
    global _default
    with _default_lock:
        if _default is None:
            _default = RelevanceFilter()
        return _default
