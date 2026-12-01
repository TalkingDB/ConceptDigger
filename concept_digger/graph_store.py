"""
GraphStore wraps a single networkx.DiGraph that is the whole in-process
"database": nodes are DBPedia resource local names (e.g. "Category:Birds",
"Chicken"), edges point parent -> child (broader category -> narrower
category / member article), matching the direction the legacy code built.

Node attributes:
    synonyms:            list[[surface_text, source_tag]]
    structure_hydrated:   bool — have we fetched this node's children from SPARQL?
    synonyms_hydrated:    bool — have we fetched this node's labels/alt-names/
                           redirects/disambiguations from SPARQL?
    abstract:             str | None — the page's Wikipedia intro text (raw,
                           unreviewed); None if the page has none
    abstract_fetched_at:  ISO date the abstract was fetched
    abstract_hydrated:    bool — have we asked Wikipedia for this abstract?
                           Category nodes are never hydrated.
    off_topic_for:        list[str] — seeds whose latest /dig found this node
                           off-topic (relevance.py). Absent when none did.

Design notes:
- Relevance is per seed, so /dig never deletes the nodes its filter drops: it
  marks them off-topic for that seed (mark_relevance), and the graph views hide
  them only when that seed is the root. Another seed still sees them.
- The graph boots empty and is populated lazily. On startup we try to load a
  previously persisted JSON cache; if none exists, we start from nothing —
  the very first /dig naming an unseen category is what triggers hydration.
- All graph *writes* go through `write_lock()` so two coroutines can't
  interleave partial updates.
- `run_deduped` is the de-dup mechanism for hydration: if two concurrent
  requests both want to hydrate the same category/entity at the same time,
  the second one just awaits the first one's in-flight result instead of
  re-firing the same SPARQL calls.
"""
import asyncio
import json
import os
import time
from typing import Callable, Coroutine, Dict, Iterable, List, Optional, Tuple

import networkx as nx

from .utils import convert_entity_uri_to_label


class GraphStore:
    def __init__(self, cache_file_path: str, persist_interval_seconds: float = 0.0):
        self.cache_file_path = cache_file_path
        # settings.persist_interval_seconds in the app; 0 (every write) by default
        self.persist_interval_seconds = persist_interval_seconds
        # None: not written yet by this process. Not 0.0: time.monotonic() can be
        # smaller than the interval on a freshly booted machine (a CI runner), which
        # would wrongly skip the first write.
        self._last_persist: Optional[float] = None
        self.graph = nx.DiGraph()
        self._write_lock = asyncio.Lock()
        self._inflight: Dict[str, "asyncio.Future"] = {}
        self._inflight_lock = asyncio.Lock()
        self._load()

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.cache_file_path):
            return
        with open(self.cache_file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for uri, attrs in data.get("nodes", {}).items():
            self.graph.add_node(uri, **attrs)
        for parent, child in data.get("edges", []):
            self.graph.add_edge(parent, child)

    async def persist(self, force: bool = False) -> None:
        """Caller must already hold write_lock(). Writes atomically via a
        temp-file + rename so a crash mid-write can't corrupt the cache.

        At most once per `persist_interval_seconds`, unless `force` (the end
        of a /dig or /hydrate-* request), so a deep dig doesn't re-serialise
        the whole graph after every hydration."""
        now = time.monotonic()
        recent = self._last_persist is not None and now - self._last_persist < self.persist_interval_seconds
        if not force and recent:
            return
        self._last_persist = now
        nodes = {uri: dict(attrs) for uri, attrs in self.graph.nodes(data=True)}
        edges = [[u, v] for u, v in self.graph.edges()]
        directory = os.path.dirname(self.cache_file_path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp_path = self.cache_file_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"nodes": nodes, "edges": edges}, f)
        os.replace(tmp_path, self.cache_file_path)

    # ------------------------------------------------------------------
    # write coordination
    # ------------------------------------------------------------------
    def write_lock(self) -> asyncio.Lock:
        return self._write_lock

    async def run_deduped(self, key: str, coro_fn: Callable[..., Coroutine], *args, **kwargs):
        """Run coro_fn(*args, **kwargs) at most once per `key` at a time.
        Concurrent callers with the same key await the same result."""
        async with self._inflight_lock:
            fut = self._inflight.get(key)
            owner = fut is None
            if owner:
                fut = asyncio.get_event_loop().create_future()
                self._inflight[key] = fut
        if not owner:
            return await fut
        try:
            result = await coro_fn(*args, **kwargs)
            fut.set_result(result)
            return result
        except Exception as exc:  # noqa: BLE001 - propagate to all waiters
            fut.set_exception(exc)
            raise
        finally:
            async with self._inflight_lock:
                self._inflight.pop(key, None)

    # ------------------------------------------------------------------
    # node/edge helpers (call while holding write_lock() for mutations)
    # ------------------------------------------------------------------
    def has_node(self, uri: str) -> bool:
        return self.graph.has_node(uri)

    def is_structure_hydrated(self, uri: str) -> bool:
        return self.graph.has_node(uri) and self.graph.nodes[uri].get("structure_hydrated", False)

    def is_synonyms_hydrated(self, uri: str) -> bool:
        return self.graph.has_node(uri) and self.graph.nodes[uri].get("synonyms_hydrated", False)

    def synonyms(self, uri: str) -> List[List[str]]:
        if not self.graph.has_node(uri):
            return []
        return self.graph.nodes[uri].get("synonyms", [])

    def is_abstract_hydrated(self, uri: str) -> bool:
        return self.graph.has_node(uri) and self.graph.nodes[uri].get("abstract_hydrated", False)

    def abstract(self, uri: str) -> Optional[str]:
        if not self.graph.has_node(uri):
            return None
        return self.graph.nodes[uri].get("abstract")

    def set_abstract(self, uri: str, abstract: Optional[str], fetched_at: str) -> None:
        node = self.graph.nodes[uri]
        node["abstract"] = abstract
        node["abstract_fetched_at"] = fetched_at
        node["abstract_hydrated"] = True

    def descendants(self, root: str, depth: int) -> List[str]:
        """Nodes reachable from root within `depth` levels, root included,
        read from the cache only (no hydration)."""
        if not self.graph.has_node(root):
            return []
        seen = {root}
        order = [root]
        frontier = [root]
        for _level in range(depth):
            next_frontier = []
            for node in frontier:
                for child in self.graph.successors(node):
                    if child not in seen:
                        seen.add(child)
                        order.append(child)
                        next_frontier.append(child)
            frontier = next_frontier
            if not frontier:
                break
        return order

    def children(self, uri: str) -> List[str]:
        if not self.graph.has_node(uri):
            return []
        return list(self.graph.successors(uri))

    def ensure_node(self, uri: str, source: str) -> bool:
        """Create the node (seeded with its URI-derived label as a baseline
        synonym) if it doesn't exist yet. Returns True if newly created."""
        if self.graph.has_node(uri):
            return False
        label = convert_entity_uri_to_label(uri)
        self.graph.add_node(
            uri,
            synonyms=[[label, source]],
            structure_hydrated=False,
            synonyms_hydrated=False,
        )
        return True

    def ensure_edge(self, parent: str, child: str) -> bool:
        if self.graph.has_edge(parent, child):
            return False
        self.graph.add_edge(parent, child)
        return True

    def is_off_topic(self, uri: str, seed: str) -> bool:
        """Did the latest /dig of `seed` find this node off-topic?"""
        return self.graph.has_node(uri) and seed in self.graph.nodes[uri].get("off_topic_for", ())

    def mark_relevance(self, seed: str, kept: Iterable[str], dropped: Iterable[str]) -> None:
        """Record one /dig's decisions for `seed`: `dropped` nodes become off-topic for it,
        `kept` nodes stop being so. Other seeds' marks are left alone."""
        for uri in kept:
            if self.graph.has_node(uri):
                marks = self.graph.nodes[uri].get("off_topic_for")
                if marks and seed in marks:
                    marks.remove(seed)
                    if not marks:
                        del self.graph.nodes[uri]["off_topic_for"]
        for uri in dropped:
            if self.graph.has_node(uri):
                marks = self.graph.nodes[uri].setdefault("off_topic_for", [])
                if seed not in marks:
                    marks.append(seed)

    def mark_structure_hydrated(self, uri: str) -> None:
        self.graph.nodes[uri]["structure_hydrated"] = True

    def mark_synonyms_hydrated(self, uri: str) -> None:
        self.graph.nodes[uri]["synonyms_hydrated"] = True

    def add_synonyms(self, uri: str, synonyms: List[Tuple[str, str]]) -> int:
        node = self.graph.nodes[uri]
        existing = node.setdefault("synonyms", [])
        existing_texts = {s[0] for s in existing}
        added = 0
        for text, source in synonyms:
            if not text or text in existing_texts:
                continue
            existing.append([text, source])
            existing_texts.add(text)
            added += 1
        return added
