"""
HydrationService is the only thing allowed to call out to SPARQL and write
new nodes/edges/synonyms into the GraphStore. Two mechanisms live here:

  - SparqlBudget: a small mutable counter shared across every seed in one
    HTTP request. Every live SPARQL call adds 1, so the request can log how
    many calls it made. There is no upper limit.

  - De-duped hydration (via GraphStore.run_deduped): if two requests arrive
    at the same moment both wanting to hydrate "Category:Birds", only one
    actually fires the SPARQL calls; the other awaits that same result.
"""
import datetime as dt
import logging
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

import httpx

from .graph_store import GraphStore
from .sparql_client import SparqlClient, SparqlTransientError
from .utils import convert_entity_uri_to_label
from .wikipedia_client import (
    MAX_TITLES_PER_REQUEST,
    WikipediaClient,
    WikipediaTransientError,
    is_valid_title,
)

logger = logging.getLogger(__name__)

SOURCE_LABEL = "rdfs:label"
SOURCE_ALT_NAME = "alt_name"
SOURCE_REDIRECT = "redirect"

# Synonym cleaning, applied before synonyms are stored. Disambiguation pages are not read at all:
# their titles are mostly generic words ("gum", "montreal", "al") shared by many entities.
# Infobox alt names often hold several names in one string, or a botanical name with its
# author and rank ("cinnamomum burmanni var. chinense", "typha gracilis (rchb.)").
_ALT_NAME_SPLIT = re.compile(r"\s*[\n*;/]\s*")
# A comma before a space or at the end ("plantaginea,\n"): "1,2-propanediol" stays whole.
_COMMA_SPLIT = re.compile(r"\s*,(?:\s+|$)")
_TAXON_RANK = re.compile(r"\s+(?:var|subvar|subsp|ssp|f|nom|sensu)\.\s.*$")
_TRAILING_PARENS = re.compile(r"\s+\([^()]*\)$")
_TRAILING_ABBREVIATIONS = re.compile(r"(?:\s+\S+\.)+$")
# The ones that are stripped after a single word: Linnaeus, Miller, Reichenbach and company forms
_KNOWN_ABBREVIATIONS = frozenset({"l.", "mill.", "rchb.", "co.", "corp.", "inc.", "ltd.", "s.a."})
# A salt of several cations names them in a comma list before the shared anion
# ("sodium, potassium tartrate"): one name, not "sodium" plus "potassium tartrate".
_CATIONS = frozenset({
    "aluminium", "aluminum", "ammonium", "calcium", "copper", "iron", "lithium", "magnesium",
    "manganese", "potassium", "sodium", "zinc",
})
# Redirects that are not other names for the page: catalogue codes, sub-topics, and titles whose
# qualifier names a different thing ("madras (beverage)" -> Cape Codder).
_JUNK_REDIRECT = re.compile(
    r"\batc(?:vet)? code\b|^(?:lists?|history|outline) of |^former \w+ of |\s\([^()]*\)$"
)


def _split_names(raw: str) -> Iterable[str]:
    for piece in _ALT_NAME_SPLIT.split(raw):
        parts = [p for p in _COMMA_SPLIT.split(piece) if p]
        last = parts[-1].split() if parts else []
        if len(parts) > 1 and len(last) > 1 and all(p in _CATIONS for p in parts[:-1] + last[:1]):
            yield ", ".join(parts)  # a salt of several cations
        else:
            yield from parts


def _strip_trailing_abbreviations(name: str) -> str:
    """Strip trailing author, company and rank abbreviations ("granadilla mill.",
    "sorghum saccharatum pers.", "givaudan s.a."). After a single word only a known one is stripped;
    any other belongs to the name, and only its period goes ("monosodium glutamate.")."""
    match = _TRAILING_ABBREVIATIONS.search(name)
    if not match:
        return name
    rest, tail = name[:match.start()], match.group().strip()
    single_word = len(rest.split()) == 1 and not rest.endswith(".")  # "c. a." is genus + species
    if single_word and tail not in _KNOWN_ABBREVIATIONS:
        return name[:-1]
    return rest


def clean_alt_names(names: Iterable[str]) -> List[str]:
    """Split multi-name strings and strip botanical authors and ranks."""
    cleaned = []
    for raw in names:
        for name in _split_names(raw.lower()):
            name = _TAXON_RANK.sub("", " ".join(name.split()))
            name = _strip_trailing_abbreviations(_TRAILING_PARENS.sub("", name)).strip()
            if len(name.rstrip(".")) > 1:   # one letter would match almost any text
                cleaned.append(name)
    return cleaned


def keep_redirect(page: str, text: str) -> bool:
    """False for a redirect that is not another name for `page` (see _JUNK_REDIRECT). Redirects
    into a "List of ..." / "Lists of ..." page are dropped: every listed item points there."""
    return not page.startswith(("List_of", "Lists_of")) and not _JUNK_REDIRECT.search(text)

# Saving the whole graph cache is the slow part of a large abstract backfill,
# so it is saved every this many Wikipedia batches instead of after each one.
PERSIST_EVERY_BATCHES = 25


class SparqlBudget:
    """Counts live SPARQL calls per request."""

    def __init__(self):
        self.used = 0
        self.failed = 0

    def spend(self, n: int = 1) -> None:
        self.used += n

    def record_failure(self, n: int = 1) -> None:
        self.failed += n


@dataclass
class AbstractsReport:
    """What one abstract-hydration run did. `failed` and `remaining` nodes stay
    un-hydrated and are fetched by the next /dig or /hydrate-abstracts call."""

    requested: int = 0          # pages this call set out to fetch (at most its limit)
    with_abstract: int = 0
    without_abstract: int = 0
    failed: int = 0             # in the batch Wikipedia failed on
    remaining: int = 0          # still without an abstract: over the limit, or after a stop
    stopped: Optional[str] = None   # "wikipedia_unavailable" when the run stopped early
    wikipedia_calls_used: int = 0


class HydrationService:
    def __init__(
        self,
        store: GraphStore,
        sparql_client: SparqlClient,
        http_client: httpx.AsyncClient,
        wikipedia_client: Optional[WikipediaClient] = None,
    ):
        self.store = store
        self.sparql_client = sparql_client
        self.http_client = http_client
        self.wikipedia_client = wikipedia_client
        self.abstract_roots_running: set = set()   # roots with a /hydrate-abstracts call in progress

    async def _lookup( self, kind: str, local_name: str, fetch, budget: SparqlBudget) -> Tuple[list | None, bool]:
        """Run one SPARQL fetch and record transient failures."""
        try:
            return await fetch(self.http_client, local_name), True
        except SparqlTransientError as exc:
            budget.record_failure(1)
            logger.warning(
                "SPARQL %s failed: node=%s err=%s — skipping this lookup and continuing /dig",
                kind, local_name, exc,
            )
            return None, False
        finally:
            budget.spend(1)

    # ------------------------------------------------------------------
    # structure: skos:broader (subcategories) + dct:subject (member articles)
    # ------------------------------------------------------------------
    async def hydrate_category_structure(self, local_name: str, budget: SparqlBudget) -> Tuple[int, int]:
        key = f"structure:{local_name}"
        return await self.store.run_deduped(key, self._do_hydrate_category, local_name, budget)

    async def _do_hydrate_category(self, local_name: str, budget: SparqlBudget) -> Tuple[int, int]:
        if self.store.is_structure_hydrated(local_name):
            return (0, 0)

        structure_complete = True
        subcats, ok = await self._lookup("subcategories", local_name, self.sparql_client.fetch_subcategories, budget=budget)
        if not ok:
            return (0, 0)

        articles: List[str] = []
        fetched, ok = await self._lookup(
            "member articles", local_name, self.sparql_client.fetch_member_articles, budget=budget
        )
        if ok:
            articles = fetched or []
        else:
            structure_complete = False

        async with self.store.write_lock():
            new_nodes = 0
            new_edges = 0
            if self.store.ensure_node(local_name, SOURCE_LABEL):
                new_nodes += 1
            for child in (subcats or []):
                if self.store.ensure_node(child, SOURCE_LABEL):
                    new_nodes += 1
                if self.store.ensure_edge(local_name, child):
                    new_edges += 1
            for article in articles:
                if self.store.ensure_node(article, SOURCE_LABEL):
                    new_nodes += 1
                if self.store.ensure_edge(local_name, article):
                    new_edges += 1
            if structure_complete:
                self.store.mark_structure_hydrated(local_name)
            await self.store.persist()

        return (new_nodes, new_edges)

    async def category_exists(self, local_name: str, budget: SparqlBudget) -> bool | None:
        # Already in the graph with structure hydrated means we've proven
        # this one before — no need to ask DBpedia again.
        if self.store.is_structure_hydrated(local_name):
            return True
        key = f"exists:{local_name}"
        return await self.store.run_deduped(key, self._do_check_category_exists, local_name, budget)

    async def _do_check_category_exists(self, local_name: str, budget: SparqlBudget) -> bool | None:
        if self.store.is_structure_hydrated(local_name):
            return True

        try:
            budget.spend(1)
            return await self.sparql_client.ask_category_exists(
                self.http_client,
                local_name,
            )
        except SparqlTransientError as exc:
            budget.record_failure(1)
            logger.warning(
                "SPARQL category-existence check failed: node=%s err=%s",
                local_name,
                exc,
            )
            return None

    # ------------------------------------------------------------------
    # abstracts: Wikipedia intro text of page nodes, many pages per call
    # ------------------------------------------------------------------
    async def hydrate_abstracts(self, local_names: Iterable[str], refresh: bool = False,
                                limit: Optional[int] = None) -> AbstractsReport:
        """Fetch the abstract of the page nodes in `local_names` that do not have
        one yet (or, when `refresh`, every page not already fetched today), at most
        `limit` of them; the rest
        are reported as `remaining`. Category nodes are skipped: they are not
        ingredients and have no article.

        The first batch that fails transiently stops the run: Wikipedia is then
        likely down, and each further batch would wait out the same timeouts and
        retries. That batch is `failed`, the rest `remaining`; both stay
        un-hydrated for a later call. The cache is saved every
        PERSIST_EVERY_BATCHES batches and at the end, so a crash loses at most
        that much (re-fetchable) work.
        """
        report = AbstractsReport()
        if self.wikipedia_client is None:
            logger.warning("no Wikipedia client configured: abstracts not hydrated")
            return report

        today = dt.date.today().isoformat()
        pending = []
        for name in dict.fromkeys(local_names):
            if not self.store.has_node(name) or name.startswith("Category:"):
                continue
            # A refresh skips pages already fetched today, so repeated limited calls
            # move on to the next pages instead of re-fetching the first ones.
            if self.store.is_abstract_hydrated(name) and (
                    not refresh or (self.store.graph.nodes[name].get("abstract_fetched_at") or "") >= today):
                continue
            pending.append(name)
        if limit is not None and len(pending) > limit:
            report.remaining = len(pending) - limit
            pending = pending[:limit]
        report.requested = len(pending)

        unsaved = 0
        for start in range(0, len(pending), MAX_TITLES_PER_REQUEST):
            batch = pending[start:start + MAX_TITLES_PER_REQUEST]
            # A name Wikipedia can't take as a title has no article to fetch.
            fetchable = [name for name in batch if is_valid_title(name)]
            abstracts = {}
            if fetchable:
                report.wikipedia_calls_used += 1
                try:
                    abstracts = await self.wikipedia_client.fetch_abstracts(self.http_client, fetchable)
                except WikipediaTransientError as exc:
                    left = len(pending) - start - len(batch)
                    report.failed += len(batch)
                    report.remaining += left
                    report.stopped = "wikipedia_unavailable"
                    logger.warning("Wikipedia abstracts failed for %d nodes; stopping, %d more left for a "
                                   "later call: %s", len(batch), left, exc)
                    break

            async with self.store.write_lock():
                for name in batch:
                    abstract = abstracts.get(name)
                    self.store.set_abstract(name, abstract, today)
                    if abstract:
                        report.with_abstract += 1
                    else:
                        report.without_abstract += 1
                unsaved += 1
                if unsaved >= PERSIST_EVERY_BATCHES:
                    await self.store.persist()
                    unsaved = 0

        # Forced whenever anything was written: a throttled persist() above may have skipped
        # the last batches even when `unsaved` was just reset.
        if report.with_abstract or report.without_abstract:
            async with self.store.write_lock():
                await self.store.persist(force=True)
        logger.info(
            "abstracts hydrated: requested=%d with=%d without=%d failed=%d remaining=%d calls=%d",
            report.requested, report.with_abstract, report.without_abstract,
            report.failed, report.remaining, report.wikipedia_calls_used,
        )
        return report

    # ------------------------------------------------------------------
    # synonyms: rdfs:label, alt names, redirects
    # ------------------------------------------------------------------
    async def hydrate_synonyms(self, local_name: str, budget: SparqlBudget) -> int:
        key = f"synonyms:{local_name}"
        return await self.store.run_deduped(key, self._do_hydrate_synonyms, local_name, budget)

    async def _do_hydrate_synonyms(self, local_name: str, budget: SparqlBudget) -> int:
        if self.store.is_synonyms_hydrated(local_name):
            return 0

        collected: List[Tuple[str, str]] = []
        # Only mark the node hydrated once every one of the three lookups
        # below has completed. If one fails transiently, the node stays
        # unmarked so a later /dig retries it instead of leaving it
        # under-enriched forever.
        all_lookups_completed = True
        
        labels, ok = await self._lookup("labels", local_name, self.sparql_client.fetch_labels, budget=budget)
        if ok:
            collected += [(label.lower(), SOURCE_LABEL) for label in (labels or [])]
        else:
            all_lookups_completed = False
        
        alt_names, ok = await self._lookup("alt-names", local_name, self.sparql_client.fetch_alt_names, budget=budget)
        if ok:
            collected += [(name, SOURCE_ALT_NAME) for name in clean_alt_names(alt_names or [])]
        else:
            all_lookups_completed = False
        
        redirect_sources, ok = await self._lookup(
            "redirects", local_name, self.sparql_client.fetch_redirect_sources, budget=budget
        )
        if ok:
            redirects = [convert_entity_uri_to_label(s) for s in (redirect_sources or [])]
            collected += [(r, SOURCE_REDIRECT) for r in redirects if keep_redirect(local_name, r)]
        else:
            all_lookups_completed = False
        
        async with self.store.write_lock():
            self.store.ensure_node(local_name, SOURCE_LABEL)
            added = self.store.add_synonyms(local_name, collected)
            if all_lookups_completed:
                self.store.mark_synonyms_hydrated(local_name)
            else:
                logger.info(
                    "node left partially hydrated, will retry on a future /dig: node=%s",
                    local_name,
                )
            await self.store.persist()

        return added