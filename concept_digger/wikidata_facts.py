"""What each page is, from Wikidata: its id, its "is a" facts, and whether it is one named thing.

A Wikipedia category files a page by topic: under "Loans" sit kinds of loan, but also a film, a
bank and a court case. Wikidata says what each page is, in two statements anyone can open and
check: "instance of" (P31) and "subclass of" (P279). With `wikidata` in the request, a dig
- gives every page `wikidata_id`, `description` and `is_a`: typed facts, each with its source;
- gives a page `kind_of_seed` when those facts lead to the seed's subject
  (bridge loan -> mortgage loan -> credit -> loan), the "is a" tree a knowledge graph needs;
- lists named things (a person, a company, a film, one bombing) apart, in `left_out`, each with
  its kind as the reason. Nothing disappears in silence.

A page stays when Wikidata does not say it is one named thing, when it is also a kind of
something (Grey Poupon is a brand and a mustard), or when a quarter or more of the seed's own
pages are of that kind (Category:Volcanoes_of_Iceland is a list of places).
"""
import logging
from collections import Counter
from typing import Dict, Iterable, List, Optional, Set

import httpx

from .graph_store import GraphStore
from .wikipedia_client import WikipediaClient, WikipediaTransientError, is_valid_title, to_title

logger = logging.getLogger(__name__)

LANGUAGES = "en|mul"  # English, and "mul" for a name that is the same in all languages
IDS_PER_REQUEST = 50  # the limit of both APIs for a client that is not a registered bot
MAX_STEPS = 6         # how far up "subclass of" to read
# A kind this common among the seed's own pages is what the category is about, so it stays.
SUBJECT_SHARE = 0.25

NAMED_THINGS = {
    "Q5": "person",
    "Q43229": "organisation", "Q4830453": "organisation",
    "Q431289": "brand", "Q167270": "brand",
    "Q17537576": "creative work", "Q732577": "publication",
    "Q2221906": "place", "Q41176": "building",
    "Q1656682": "event", "Q1174599": "event",  # the second is "attack"
    "Q820655": "law", "Q2334719": "legal case",
    "Q14897293": "fictional thing",
    "Q6999": "astronomical object",
}
# These say what a page is for Wikipedia, not what it is about: "Wikimedia list article" leads to
# "publication", but a list of screw types is still about screws.
WIKIPEDIA_PAGES = {
    "Q13406463", "Q4167410", "Q15623926",   # list, disambiguation page, set index
    "Q17362920", "Q21484471", "Q20088085",  # duplicated page, several topics, dictionary page
    "Q91615393",                            # item that needs to be split
}
RELATIONS = (("instance_of", "P31"), ("subclass_of", "P279"))
# ValueError: an error page in HTML that arrives as a normal answer.
OUTAGE = (WikipediaTransientError, httpx.HTTPError, ValueError)


class WikidataFacts:
    def __init__(self, store: GraphStore, http_client: httpx.AsyncClient,
                 wikipedia: WikipediaClient, wikidata: WikipediaClient):
        self.store = store
        self.http_client = http_client
        self.wikipedia = wikipedia
        self.wikidata = wikidata
        # In memory only, so a restart reads the classes again; keep them with the
        # graph cache if that shows up in the call counts.
        self.items: Dict[str, dict] = {}   # Wikidata id -> {"label", "instance_of", "subclass_of", "main_topic"}
        # Items whose classes were read all the way up. Only these are judged: "Loan Shark is a
        # Q11424" means nothing before Q11424 is known to be a film.
        self.complete: Set[str] = set()

    # ------------------------------------------------------------------ reading
    async def _pages(self, names: List[str]) -> Dict[str, dict]:
        """{name: {"id", "title", "description", "redirected"}} for pages that have a Wikidata item."""
        found: Dict[str, dict] = {}
        for start in range(0, len(names), IDS_PER_REQUEST):
            batch = names[start:start + IDS_PER_REQUEST]
            params = {"action": "query", "format": "json", "formatversion": "2", "redirects": "1",
                      "prop": "pageprops|description", "ppprop": "wikibase_item",
                      "titles": "|".join(dict.fromkeys(to_title(n) for n in batch))}
            normalized, redirects, pages, cont = {}, {}, {}, {}
            while True:
                payload = await self.wikipedia._get(self.http_client, {**params, **cont})
                if "query" not in payload:
                    raise WikipediaTransientError(f"an answer without pages: {str(payload)[:200]}")
                query = payload["query"]
                normalized.update({s["from"]: s["to"] for s in query.get("normalized", [])})
                redirects.update({s["from"]: s["to"] for s in query.get("redirects", [])})
                for page in query.get("pages", []):
                    pages.setdefault(page["title"], {}).update(page)
                if "continue" not in payload:
                    break
                cont = payload["continue"]
            for name in batch:
                title = normalized.get(to_title(name), to_title(name))
                page = pages.get(redirects.get(title, title)) or {}
                item = (page.get("pageprops") or {}).get("wikibase_item")
                if item:
                    found[name] = {"id": item, "title": page["title"], "description": page.get("description"),
                                   "redirected": title in redirects}
        return found

    async def _read_items(self, ids: Iterable[str]) -> None:
        while todo := sorted(set(ids) - set(self.items)):
            batch = todo[:IDS_PER_REQUEST]
            payload = await self.wikidata._get(self.http_client, {
                "action": "wbgetentities", "format": "json", "formatversion": "2",
                "ids": "|".join(batch), "props": "claims|labels", "languages": LANGUAGES})
            # Wikidata drops the last items of an answer over 12 MB, with only a warning (50 countries
            # are enough). What is missing is asked for again; a deleted item is not missing.
            arrived = {q: entity for q, entity in (payload.get("entities") or {}).items() if q in batch}
            if not arrived:
                raise WikipediaTransientError(f"an answer without items: {str(payload)[:200]}")
            for asked, entity in arrived.items():
                self.items[asked] = {
                    "label": in_english(entity, "labels"),
                    **{relation: _targets(entity, prop) for relation, prop in RELATIONS},
                    "main_topic": _targets(entity, "P301"),  # only on a category
                }

    async def _read_up(self, ids: Iterable[str]) -> None:
        asked = front = set(ids)
        for step in range(MAX_STEPS):
            await self._read_items(front)
            front = {t for q in front for t in
                     self.items[q]["subclass_of"] + (self.items[q]["instance_of"] if step == 0 else [])}
        self.complete |= asked

    async def hydrate(self, names: Iterable[str]) -> bool:
        """Read the facts of every page in `names` that was not read before. False when Wikipedia
        or Wikidata is down: the pages stay unread and the next dig asks again."""
        nodes = self.store.graph.nodes
        pending = [n for n in dict.fromkeys(names)
                   if not n.startswith("Category:") and is_valid_title(n) and self.store.has_node(n)
                   # None: read, and there is no item, or the page is a redirect. An id from the cache
                   # file: its item is not in memory yet.
                   and nodes[n].get("wikidata_id", "unread") not in self.complete
                   and nodes[n].get("wikidata_id", "unread") is not None]
        if not pending:
            return True
        try:
            pages = await self._pages(pending)
            # A redirect leads to another page, so its item describes another thing.
            pages = {name: page for name, page in pages.items() if not page["redirected"]}
            await self._read_up(page["id"] for page in pages.values())
        except OUTAGE as exc:
            logger.warning("wikidata facts not read for %d pages, all kept: %s", len(pending), exc)
            return False
        async with self.store.write_lock():
            for name in pending:
                page = pages.get(name) or {"id": None, "description": None}
                nodes[name].update(wikidata_id=page["id"], description=page["description"])
        return True

    # ------------------------------------------------------------------ answering
    def _up(self, item: Optional[str], first: Iterable[str]) -> Dict[str, List[dict]]:
        """{class: the shortest chain of facts to it}, the nearest class first. The first step uses the
        relations in `first`, the rest "subclass of" only."""
        chains: Dict[str, List[dict]] = {item: []} if item else {}
        front = list(chains)
        for step in range(MAX_STEPS):
            following = []
            for q in front:
                for relation, prop in RELATIONS:
                    if relation not in (first if step == 0 else ("subclass_of",)):
                        continue
                    for target in (self.items.get(q) or {}).get(relation, []):
                        if target not in chains:
                            chains[target] = chains[q] + [self._fact(q, relation, prop, target)]
                            following.append(target)
            front = following
        return chains

    def _fact(self, item: str, relation: str, prop: str, target: str) -> dict:
        return {"item_id": item, "relation": relation, "id": target,
                "label": (self.items.get(target) or {}).get("label"),
                "source_url": f"https://www.wikidata.org/wiki/{item}#{prop}"}

    def is_a(self, item: str) -> Optional[List[dict]]:
        """None when the item was not read (all the way up), empty when there is no usable fact."""
        if item not in self.complete:
            return None
        entity = self.items[item]
        return [self._fact(item, relation, prop, target)
                for relation, prop in RELATIONS for target in entity.get(relation, [])
                if target not in WIKIPEDIA_PAGES]

    def kinds(self, item: Optional[str]) -> List[str]:
        """"person", "organisation", ... for one named thing, the nearest first: a country is a place
        and an organisation. Empty for a concept, and for a page Wikidata does not place."""
        if item not in self.complete:
            return []
        entity = self.items[item]
        if entity["subclass_of"] or WIKIPEDIA_PAGES & set(entity["instance_of"]):
            return []
        named = sorted((len(chain), NAMED_THINGS[q])
                       for q, chain in self._up(item, ("instance_of",)).items() if q in NAMED_THINGS)
        return list(dict.fromkeys(kind for _, kind in named))

    async def for_seed(self, seed: str, own_pages: List[str]) -> "SeedFacts":
        if not await self.hydrate(own_pages):
            return SeedFacts(self, None, set(), down=True)
        # With few pages of its own (Category:Volcanoes_of_Europe has two, and neither is a volcano)
        # one page alone would decide what the seed is about, so that is not known.
        stay = None
        if SUBJECT_SHARE * len(own_pages) > 1:
            kinds = Counter(kind for p in own_pages for kind in self.kinds(self._id(p)))
            stay = {kind for kind, n in kinds.items() if n >= SUBJECT_SHARE * len(own_pages)}
        subjects: Set[str] = set()
        down = False
        try:
            # What the category is about: its "main topic" on Wikidata, and the page of the same name
            # ("Loans" redirects to "Loan"). Both, because "potato" is one item as food, one as plant.
            title = seed.removeprefix("Category:")
            pages = await self._pages([seed, title])
            await self._read_items(page["id"] for page in pages.values())
            subjects = set(self.items[pages[seed]["id"]]["main_topic"]) if seed in pages else set()
            subjects |= {pages[title]["id"]} if title in pages else set()
            await self._read_items(subjects)
        except OUTAGE as exc:
            logger.warning("subject of %s not read: %s", seed, exc)
            down = True
        return SeedFacts(self, stay, subjects, down)

    def _id(self, page: str) -> Optional[str]:
        return self.store.graph.nodes[page].get("wikidata_id") if self.store.has_node(page) else None


class SeedFacts:
    """The facts as seen from one seed, for one dig.

    `stay`: the kinds of named thing the seed is about; None when that is not known, and then
    nothing is left out. `down`: an outage was met, so the rest of the dig keeps every page and
    does not ask again. One outage costs one round of retries per seed, not one per category."""

    def __init__(self, facts: WikidataFacts, stay: Optional[Set[str]], subjects: Set[str], down: bool = False):
        self.facts, self.stay, self.subjects, self.down = facts, stay, subjects, down
        self.visited: Set[str] = set()       # the categories this dig went through
        self.left_out: Dict[str, str] = {}   # page -> the kind it was left out for

    async def keep(self, children: List[str]) -> List[str]:
        """`children` without the named things, in the same order. Categories always stay."""
        self.down = self.down or not await self.facts.hydrate(children)
        if self.stay is not None and not self.down:
            kinds = {c: self.facts.kinds(self.facts._id(c)) for c in children}
            self.left_out.update({c: k[0] for c, k in kinds.items() if k and not self.stay & set(k)})
        return [c for c in children if c not in self.left_out]

    def describe(self, page: str) -> dict:
        """The extra fields of one /dig entity. `is_a` is None when Wikidata was not read for it
        (an outage, or a category) and empty when there is no usable fact: Wikidata says nothing, the
        page has no item or is a redirect, or the only facts are about Wikipedia itself."""
        node = self.facts.store.graph.nodes[page]
        item = node.get("wikidata_id")
        chains = self.facts._up(item, ("instance_of", "subclass_of")) if item in self.facts.complete else {}
        return {"wikidata_id": item, "description": node.get("description"),
                "is_a": self.facts.is_a(item) if item else [] if "wikidata_id" in node else None,
                "kind_of_seed": next((chain for q, chain in chains.items() if q in self.subjects), None)}


def in_english(entity: dict, field: str) -> Optional[str]:
    texts = entity.get(field) or {}
    return (texts.get("en") or texts.get("mul") or {}).get("value")


def _targets(entity: dict, prop: str) -> List[str]:
    """The items a property points to, by Wikidata's own ranks: only the preferred statements when
    there are any (what is true today, not in 1813), and never a deprecated one."""
    told = [s for s in (entity.get("claims") or {}).get(prop, []) if s.get("rank") != "deprecated"]
    told = [s for s in told if s.get("rank") == "preferred"] or told
    values = [((s.get("mainsnak") or {}).get("datavalue") or {}).get("value") for s in told]
    return [value["id"] for value in values if isinstance(value, dict) and value.get("id")]
