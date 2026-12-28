"""
Core traversal logic for /api/v1/dig

The Endpoint walk the same descendant tree from each seed category, up to
max_depth, collecting categories and/or pages per the return_categories /
return_pages flags — this mirrors the legacy enumerateChild()/prepareOutput()
pair exactly, including recursing into every category regardless of whether
categories are being *returned*, since a category might still contain pages
deeper down that should be returned.
"""
import logging
from typing import Any, Dict, Iterable, List, Literal, Optional, Set, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .category import wikipedia_entity_url
from .config import settings
from .graph_store import GraphStore
from .hydration import HydrationService, SparqlBudget
from .wikidata_facts import SeedFacts, WikidataFacts

logger = logging.getLogger(__name__)

DigItem = Tuple[str, int, int, int]

class SurfaceForm(BaseModel):
    text: str
    how_this_record: str


class Parent(BaseModel):
    """`filed under`, never "is a": a loan shark is filed under Loans."""
    entity: str
    relation: Literal["skos:broader", "dct:subject"]
    source_url: str


class IsA(BaseModel):
    """One Wikidata statement: `item_id` is a kind of, or one of, `id`. In a chain, only the first
    fact is about the page itself."""
    item_id: str
    relation: Literal["instance_of", "subclass_of"]
    id: str
    label: str | None = None
    source_url: str


class DigResultItem(BaseModel):
    entity_url: str
    entity: str
    surface_text: List[SurfaceForm]
    seed_category: str
    # Only with `wikidata` in the request (wikidata_facts.py).
    wikidata_id: str | None = None
    description: str | None = None
    is_a: List[IsA] | None = Field(
        default=None, description="What Wikidata says the page is. Null: not read. Empty: no usable fact.")
    kind_of_seed: List[IsA] | None = Field(
        default=None, description="The chain of facts from the page to the seed's subject. Empty: the page is "
                                  "the subject itself. Null: no chain, or not read.")
    parents: List[Parent] | None = Field(
        default=None, description="The categories of this dig the page is filed under. Never means \"is a\".")


class LeftOut(BaseModel):
    entity_url: str
    entity: str
    kind: str = Field(description="The kind of named thing: person, organisation, creative work, ...")
    wikidata_id: str | None = None
    is_a: List[IsA] | None = Field(default=None, description="The facts the kind comes from.")
    seed_category: str


class DigResponse(BaseModel):
    data: List[DigResultItem] = Field(
        default_factory=list,
        description="Retrieved entities and their surface forms.",
    )
    left_out: List[LeftOut] | None = Field(
        default=None,
        description="With `wikidata`: the named things the dig left out, each with its kind.",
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
    facts: Optional[SeedFacts] = None,
) -> None:
    if not store.is_structure_hydrated(node):
        await hydration.hydrate_category_structure(node, budget)

    children = store.children(node)
    if facts is not None:
        facts.visited.add(node)
        if return_pages:  # before the synonyms, so none are looked up for what is left out
            children = await facts.keep(children)
    logger.info(
        "dig progress: %s depth=%s/%s children=%s collected=%s sparql=%s",
        node, cur_depth, max_depth, len(children), len(collected), budget.used,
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
                    return_categories, return_pages, budget, seed, collected, facts,
                )
        else:
            if return_pages:
                collected.append((child, seed))
                if not store.is_synonyms_hydrated(child):
                    await hydration.hydrate_synonyms(child, budget)


def parents_of(store: GraphStore, uri: str, visited: Set[str]) -> List[Dict[str, str]]:
    """The `visited` categories `uri` was found in, each with the page that says so. The graph can
    hold more: those of other digs."""
    relation = "skos:broader" if uri.startswith("Category:") else "dct:subject"
    return [{"entity": parent, "relation": relation, "source_url": wikipedia_entity_url(uri)}
            for parent in sorted(visited.intersection(store.graph.predecessors(uri)))]


def build_documents(
    store: GraphStore, matched: Iterable[Tuple[str, str]], facts: Optional[Dict[str, SeedFacts]] = None,
) -> List[Dict[str, Any]]:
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
            **({**facts[seed].describe(uri), "parents": parents_of(store, uri, facts[seed].visited)}
               if seed in (facts or {}) else {}),
        })
    return output


async def run_dig(
    hydration: HydrationService,
    store: GraphStore,
    items: List[DigItem],
    budget: SparqlBudget,
    fixed: bool,
    wikidata: Optional[WikidataFacts] = None,
) -> DigResponse:
    """`wikidata`: say what each page is and list named things apart. None digs as before."""
    facts: Dict[str, SeedFacts] = {}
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
        if wikidata is not None:
            facts[seed_category] = await wikidata.for_seed(
                seed_category,
                [c for c in store.children(seed_category) if return_pages and not c.startswith("Category:")])
        await _enumerate_descendants(
            hydration, store, seed_category, 0, max_depth,
            return_categories, return_pages, budget, seed_category, collected, facts.get(seed_category),
        )

        if fixed:
            matched_fixed.update(collected)
        else:
            matched_legacy.update(child for child, _seed in collected)

    all_uris = matched_legacy if not fixed else {child for child, _seed in matched_fixed}  
    for uri in all_uris:
        if not store.is_synonyms_hydrated(uri):
            await hydration.hydrate_synonyms(uri, budget)
    # Abstracts don't affect /dig's output or status: a Wikipedia outage only
    # leaves those nodes un-hydrated, and the next /dig or /hydrate-abstracts
    # call retries them. Capped, so a dig over a large uncached root does not
    # outlive gateway timeouts; /hydrate-abstracts fetches the rest.
    await hydration.hydrate_abstracts(all_uris, limit=settings.abstracts_per_request)

    logger.info(
        "dig batch finished: seeds=%d matched=%d sparql_calls_used=%d",
        len(items), len(all_uris), budget.used,
    )

    if fixed:
        digged_data = build_documents(store, matched_fixed, facts)
    else:
        digged_data = build_documents(store, ((uri, uri) for uri in matched_legacy))

    async with store.write_lock():  # the throttled writes may have skipped the last hydrations
        await store.persist(force=True)

    no_queries_failed = budget.failed == 0
    all_queries_failed = budget.used > 0 and budget.failed == budget.used and len(digged_data) == 0
    all_queries_failed = all_queries_failed and not any(seen.left_out for seen in facts.values())
    not_read = ", ".join(seed for seed, seen in facts.items() if seen.down)

    if all_queries_failed:
        status = "failed"
        error = f"All {budget.failed} SPARQL requests failed. Unable to retrieve results."
    elif not no_queries_failed or not_read:
        status = "incomplete"
        error = " ".join(filter(None, [
            not no_queries_failed
            and f"{budget.failed} SPARQL requests failed. The returned results may be incomplete.",
            not_read and f"Wikipedia or Wikidata did not answer for {not_read}: named things may still be in "
                         "`data`, and facts may be missing. Dig again later.",
        ]))
    else:
        status = "complete"
        error = None

    return DigResponse(
        data=digged_data,
        status=status,
        failed_requests=budget.failed,
        error=error,
        **({"left_out": [
            LeftOut(entity_url=wikipedia_entity_url(uri), entity=uri, kind=kind, seed_category=seed,
                    wikidata_id=(item := store.graph.nodes[uri].get("wikidata_id")), is_a=seen.facts.is_a(item))
            for seed, seen in facts.items() for uri, kind in seen.left_out.items()
        ]} if wikidata is not None else {}),
    )
