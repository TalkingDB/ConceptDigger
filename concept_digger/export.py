"""
Writes /dig-format documents to JSON files, one per seed category, under an
`exports/` folder next to the graph cache (e.g. data/exports/).
"""
import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set
from uuid import uuid4

from .config import settings
from .dig import build_documents, candidate_children, should_expand
from .graph_store import GraphStore
from .relevance import RelevanceFilter, default_filter

logger = logging.getLogger(__name__)


_STAMP = re.compile(r"_(\d{8}T\d{6}\d*)(?:_[0-9a-fA-F]{8})?\.json$")


def export_dir(store: GraphStore) -> str:
    return os.path.join(os.path.dirname(store.cache_file_path) or ".", "exports")


def list_export_files(store: GraphStore) -> List[str]:
    """Export file names, newest first.

    The timestamp embedded in the name is the export time. Files without that
    stamp fall back to modification time.
    """
    directory = export_dir(store)
    if not os.path.isdir(directory):
        return []

    def sort_key(name: str) -> str:
        match = _STAMP.search(name)
        if match:
            return match.group(1)
        mtime = os.path.getmtime(os.path.join(directory, name))
        return datetime.fromtimestamp(mtime).strftime("%Y%m%dT%H%M%S")

    names = [
        name for name in os.listdir(directory)
        if name.endswith(".json") and os.path.isfile(os.path.join(directory, name))
    ]
    names.sort(key=sort_key, reverse=True)
    return names


def _prune_old_exports(directory: str, keep: int, protect: List[str]) -> None:
    """Keep the newest `keep` files; never delete files written in this call."""
    if keep <= 0:
        return
    try:
        files = [
            os.path.join(directory, name)
            for name in os.listdir(directory)
            if name.endswith(".json")
        ]
    except OSError:
        logger.exception("export cleanup could not list %s", directory)
        return
    protected = {os.path.abspath(path) for path in protect}
    files.sort(key=os.path.getmtime, reverse=True)
    keep_set = {os.path.abspath(path) for path in files[:keep]} | protected
    for path in files:
        if os.path.abspath(path) in keep_set:
            continue
        try:
            os.remove(path)
        except OSError:
            logger.warning("could not remove old export %s", path, exc_info=True)


def write_exports(store: GraphStore, seeds: List[str], records: List[Dict[str, Any]]) -> List[str]:
    """Write one timestamped file per seed, e.g. Food_ingredients_20261021T153000123456_ab12cd34.json."""
    directory = export_dir(store)
    os.makedirs(directory, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    paths = []
    for seed in dict.fromkeys(seeds):
        name = re.sub(r"[^\w.-]", "_", seed.removeprefix("Category:"))
        path = os.path.join(directory, f"{name}_{stamp}_{uuid4().hex[:8]}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump([r for r in records if r["seed_category"] == seed], f, ensure_ascii=False, indent=2)
        paths.append(path)
    _prune_old_exports(directory, settings.export_max_files, paths)
    return paths


async def collect_from_cache(
    store: GraphStore, seed: str, max_depth: int, return_categories: bool, return_pages: bool,
    relevance: Optional[RelevanceFilter] = None,
) -> List[Dict[str, Any]]:
    """Same traversal and relevance filter as /dig, but over cached edges only: no SPARQL, and
    pages are scored with whatever abstract is already cached. The cache keeps every node (a node
    off-topic for one seed may belong to another), so this re-applies the filter for `seed`."""
    seed_relevance = (relevance or default_filter()).for_seed(seed)
    matched: Set[str] = set()
    expanded: Dict[str, int] = {}

    async def walk(node: str, depth: int) -> None:
        if not should_expand(expanded, node, depth):
            return
        children = candidate_children(store.children(node), seed, depth, return_pages)
        if not children:
            return
        kept = await seed_relevance.keep({c: store.abstract(c) for c in children})
        for child in children:
            if child not in kept:
                continue
            if child.startswith("Category:"):
                if return_categories:
                    matched.add(child)
                if depth < max_depth:
                    await walk(child, depth + 1)
            elif return_pages:
                matched.add(child)

    await walk(seed, 0)
    return build_documents(store, ((uri, seed) for uri in matched))
