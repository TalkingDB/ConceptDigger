"""
Core traversal logic for /api/v1/dig

The Endpoint walk the same descendant tree from each seed category, up to
max_depth, collecting categories and/or pages per the return_categories /
return_pages flags — this mirrors the legacy enumerateChild()/prepareOutput()
pair exactly, including recursing into every category regardless of whether
categories are being *returned*, since a category might still contain pages
deeper down that should be returned.

Every category's children are scored by the relevance filter (relevance.py) before the dig goes
further: an off-topic category is not expanded, so no SPARQL is spent below it. Dropped nodes stay
in the graph cache, marked off-topic for that seed, so other seeds still see them.
"""
import logging
from typing import Any, Dict, Iterable, List, Literal, Optional, Set, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .category import wikipedia_entity_url
from .config import settings
from .graph_store import GraphStore
from .hydration import HydrationService, SparqlBudget
from .relevance import RelevanceFilter, SeedRelevance, default_filter

logger = logging.getLogger(__name__)

DigItem = Tuple[str, int, int, int]

class SurfaceForm(BaseModel):
    text: str
    how_this_record: str


class DigResultItem(BaseModel):
    entity_url: str
    entity: str
    surface_text: List[SurfaceForm]
    seed_category: str


class DigResponse(BaseModel):
    data: List[DigResultItem] = Field(
        default_factory=list,
        description="Retrieved entities and their surface forms.",
    )
    status: Literal["complete", "incomplete", "failed"] = Field(
        description="Whether the retrieval completed successfully.",
    )
    failed_requests: int = Field(
        ge=0,
        description="Number of SPARQL requests that failed.",
    )
    error: str | None = Field(
        default=None,
        description="Error message when retrieval failed or was incomplete.",
    )


class AbstractBudget:
    """Wikipedia abstracts one /dig may still fetch (ABSTRACTS_PER_REQUEST), shared by the
    relevance scoring during traversal and the top-up after it."""

    def __init__(self, limit: int):
        self.remaining = limit


def candidate_children(
    children: List[str], seed: str, cur_depth: int, return_pages: bool,
) -> List[str]:
    """The children worth scoring. The seed itself is left out (Wikipedia's category graph has
    cycles, and a cycle back to the seed would otherwise score it against itself). Below the
    seed's direct children, pages are left out when they are not returned: a page has no children
    to lead the dig anywhere, so scoring it, and fetching its abstract, would be wasted. The
    seed's direct pages are always scored, as their centroid is part of the anchor."""
    return [
        c for c in children
        if c != seed and (return_pages or cur_depth == 0 or c.startswith("Category:"))
    ]


def should_expand(expanded: Dict[str, int], node: str, cur_depth: int) -> bool:
    """Whether to expand `node` reached at `cur_depth`, recording it if so. Categories can be
    reached by several paths and through cycles: one already expanded at this depth or
    shallower has nothing more to give, while one reached shallower than before can now reach
    further down within max_depth."""
    if expanded.get(node, cur_depth + 1) <= cur_depth:
        return False
    expanded[node] = cur_depth
    return True


async def _relevant_children(
    hydration: HydrationService,
    store: GraphStore,
    relevance: SeedRelevance,
    children: List[str],
    abstracts: AbstractBudget,
) -> List[str]:
    """The children that are on-topic for the seed, in their original order. Pages are scored
    with their abstract, so those are fetched first while the dig's abstract budget lasts;
    past it, or during a Wikipedia outage, pages are scored on their title alone."""
    if not children:
        return []
    pages = [c for c in children if not c.startswith("Category:")]
    if pages and hydration.wikipedia_client is not None and abstracts.remaining > 0:
        report = await hydration.hydrate_abstracts(pages, limit=abstracts.remaining)
        abstracts.remaining -= report.requested
        if report.stopped:  # Wikipedia is down: don't wait out its timeouts at every category
            abstracts.remaining = 0
    kept = await relevance.keep({c: store.abstract(c) for c in children})
    return [c for c in children if c in kept]


async def _enumerate_descendants(
    hydration: HydrationService,
    store: GraphStore,
    node: str,
    cur_depth: int,
    max_depth: int,
    return_categories: bool,
    return_pages: bool,
    budget: SparqlBudget,
    seed: str,
    collected: List[Tuple[str, str]],
    relevance: SeedRelevance,
    abstracts: AbstractBudget,
    expanded: Dict[str, int],
) -> None:
    if not should_expand(expanded, node, cur_depth):
        return
    if not store.is_structure_hydrated(node):
        await hydration.hydrate_category_structure(node, budget)

    all_children = store.children(node)
    children = await _relevant_children(
        hydration, store, relevance,
        candidate_children(all_children, seed, cur_depth, return_pages), abstracts,
    )
    logger.info(
        "dig progress: %s depth=%s/%s children=%s relevant=%s collected=%s sparql=%s",
        node, cur_depth, max_depth, len(all_children), len(children), len(collected), budget.used,
    )

    for child in children:
        is_category = child.startswith("Category:")
        if is_category:
            if return_categories:
                collected.append((child, seed))
                if not store.is_synonyms_hydrated(child):
                    await hydration.hydrate_synonyms(child, budget)
            if cur_depth < max_depth:
                await _enumerate_descendants(
                    hydration, store, child, cur_depth + 1, max_depth,
                    return_categories, return_pages, budget, seed, collected, relevance, abstracts,
                    expanded,
                )
        else:
            if return_pages:
                collected.append((child, seed))
                if not store.is_synonyms_hydrated(child):
                    await hydration.hydrate_synonyms(child, budget)


async def _record_relevance(store: GraphStore, seed: str, relevance: SeedRelevance) -> None:
    """Store this dig's decisions as per-seed marks in the graph cache: nothing is deleted, and
    the graph views hide a node only for the seeds that dropped it.

    A page dropped while its abstract was never fetched (past the abstract budget, or during a
    Wikipedia outage) was scored on its title alone, which the threshold was not tuned for. It is
    left out of this response but not marked, so the next dig re-scores it with its abstract.
    The seed is never marked off-topic for itself."""
    kept = [u for u, k in relevance.decided.items() if k and u != seed]
    dropped = [
        u for u, k in relevance.decided.items()
        if not k and u != seed and (u.startswith("Category:") or store.is_abstract_hydrated(u))
    ]
    async with store.write_lock():
        store.mark_relevance(seed, kept, dropped)
    unmarked = sum(not k and u != seed for u, k in relevance.decided.items()) - len(dropped)
    if unmarked:
        logger.info("dig relevance: seed=%s %d pages dropped on title alone, not marked", seed, unmarked)


def build_documents(store: GraphStore, matched: Iterable[Tuple[str, str]]) -> List[Dict[str, Any]]:
    """One document per (entity, seed) with all of its synonyms grouped under
    surface_text — the shape loaded into Elasticsearch. Entities without any
    synonym are left out, as they have nothing to match on."""
    output = []
    for uri, seed in matched:
        surface_text = [
            {"text": text, "how_this_record": source}
            for text, source in store.synonyms(uri)
        ]
        if not surface_text:
            continue
        output.append({
            "entity_url": wikipedia_entity_url(uri),
            "entity": uri,
            "surface_text": surface_text,
            "seed_category": seed,
        })
    return output


async def run_dig(
    hydration: HydrationService,
    store: GraphStore,
    items: List[DigItem],
    budget: SparqlBudget,
    fixed: bool,
    relevance: Optional[RelevanceFilter] = None,
) -> DigResponse:
    """Dig each seed, keeping only what is relevant to it. `relevance` defaults to the
    process-wide filter with the benchmarked model; the filter itself is not optional."""
    relevance = relevance or default_filter()
    abstracts = AbstractBudget(settings.abstracts_per_request)
    matched_legacy: Set[str] = set()
    matched_fixed: Set[Tuple[str, str]] = set()

    for seed_category, max_depth_raw, return_categories_raw, return_pages_raw in items:
        max_depth = min(int(max_depth_raw), settings.max_depth_hard_cap)
        return_categories = bool(int(return_categories_raw))
        return_pages = bool(int(return_pages_raw))

        exists = await hydration.category_exists(seed_category, budget)
        if exists is None:
            continue

        if not exists:
            logger.warning(
                "skipping seed, doesn't look like a real category: %s",
                seed_category,
            )
            raise HTTPException(
                status_code=404,
                detail=f"Category not found: {seed_category}",
            )

        if not store.is_structure_hydrated(seed_category):
            await hydration.hydrate_category_structure(seed_category, budget)
        if not store.has_node(seed_category):
            # Category doesn't exist even after a live hydration attempt
            # (unknown seed, or its lookup failed transiently) — skip it
            # rather than crash the whole batch.
            continue

        logger.info("dig started: seed=%s max_depth=%s", seed_category, max_depth)
        collected: List[Tuple[str, str]] = []
        seed_relevance = relevance.for_seed(seed_category)
        await _enumerate_descendants(
            hydration, store, seed_category, 0, max_depth,
            return_categories, return_pages, budget, seed_category, collected, seed_relevance,
            abstracts, {},
        )
        logger.info(
            "dig relevance: seed=%s kept=%d dropped=%d",
            seed_category, len(seed_relevance.decided) - seed_relevance.dropped,
            seed_relevance.dropped,
        )
        await _record_relevance(store, seed_category, seed_relevance)

        if fixed:
            matched_fixed.update(collected)
        else:
            matched_legacy.update(child for child, _seed in collected)

    all_uris = matched_legacy if not fixed else {child for child, _seed in matched_fixed}
    for uri in all_uris:
        if not store.is_synonyms_hydrated(uri):
            await hydration.hydrate_synonyms(uri, budget)
    # Abstracts don't affect /dig's status: a Wikipedia outage only means pages
    # are scored on their title, and the next /dig or /hydrate-abstracts call
    # retries them. Capped (shared with the scoring above), so a dig over a large
    # uncached root does not outlive gateway timeouts; /hydrate-abstracts fetches the rest.
    if abstracts.remaining > 0:
        await hydration.hydrate_abstracts(all_uris, limit=abstracts.remaining)

    logger.info(
        "dig batch finished: seeds=%d matched=%d sparql_calls_used=%d",
        len(items), len(all_uris), budget.used,
    )

    if fixed:
        digged_data = build_documents(store, matched_fixed)
    else:
        digged_data = build_documents(store, ((uri, uri) for uri in matched_legacy))

    async with store.write_lock():  # the throttled writes may have skipped the last hydrations
        await store.persist(force=True)

    no_queries_failed = budget.failed == 0
    all_queries_failed = budget.used > 0 and budget.failed == budget.used and len(digged_data) == 0

    if all_queries_failed:
        status = "failed"
        error = f"All {budget.failed} SPARQL requests failed. Unable to retrieve results."
    elif not no_queries_failed:
        status = "incomplete"
        error = f"{budget.failed} SPARQL requests failed. The returned results may be incomplete."
    else:
        status = "complete"
        error = None

    return DigResponse(
        data=digged_data,
        status=status,
        failed_requests=budget.failed,
        error=error,
    )
