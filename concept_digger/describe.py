"""One name, described with facts that each carry their source.

Many things share a name: the potato we eat, the plant, an asteroid, a song. The subject says which
one is meant, and only a stated fact connects the two:
1. on Wikidata, the thing with exactly this name whose "is a" facts lead to the subject
   (potato -> staple food -> food);
2. else, on Wikipedia's page of the meanings of the name, a line that mentions the subject. For A2
   and fasteners it is "A2 or SAE 304, a grade of stainless steel for fasteners", and the thing whose
   "is a" facts lead to a page linked in that line is the one meant. One named thing does not count
   here: "Mars Inc., a confectioner and food company" mentions food and is not a food.
Of several that fit, the one Wikipedia keeps its page of this name for is meant (cream as food is the
dairy product, not the sherry). When that does not settle it, or nothing fits, nothing is picked: the
caller gets the candidates.
"""
import re
from typing import Dict, List, Optional, Tuple

from .category import wikipedia_entity_url
from .wikidata_facts import RELATIONS, WikidataFacts, _targets
from .wikipedia_client import WikipediaTransientError, is_valid_title

ALSO_SAYS = (("has_part", "P527"), ("has_use", "P366"))   # shown, never proposed as facts
OBTAINED = (("fabrication_method", "P2079"),)
MOST_HITS = 50   # the limit of the Wikidata search
PERSON = "Q5"
_ANY_RELATION = tuple(relation for relation, _ in RELATIONS)


class NotSettled(Exception):
    """No single thing is meant. `several`: more than one fits; else nothing connects name and subject."""

    def __init__(self, several: bool, candidates: List[dict]):
        super().__init__("more than one thing fits" if several else "no source connects them")
        self.several, self.candidates = several, candidates


async def describe(facts: WikidataFacts, name: str, subject: str) -> dict:
    hits = await _search(facts, name)
    same_name = [q for q, hit in hits.items() if name.casefold() in (
        form.casefold() for n in _names(hit) for form in (n, n.split(" (")[0]))]   # "Apple (company)" is an Apple
    found = await _leading_to(facts, same_name, [subject])
    if not found:
        for said, linked in await _meanings(facts, name, subject):
            for q, chain in (await _leading_to(facts, list(hits), linked)).items():
                if not facts.kinds(q):
                    found.setdefault(q, [said] + chain)
    if len(found) > 1:
        found = await _page_of_this_name(facts, name, subject, found) or found
    if len(found) != 1:
        raise NotSettled(bool(found), [
            {"id": q, "label": _english(hits[q], "labels"), "description": _english(hits[q], "descriptions"),
             "source_url": f"https://www.wikidata.org/wiki/{q}"} for q in found or same_name])
    [(item, why)] = found.items()
    return await _described(facts, item, why)


async def _wikidata(facts: WikidataFacts, answer: str, **params) -> dict:
    payload = await facts.wikidata._get(facts.http_client, {"format": "json", "formatversion": "2", **params})
    if answer not in payload:
        raise WikipediaTransientError(f"an answer without {answer}: {str(payload)[:200]}")
    return payload[answer]


async def _search(facts: WikidataFacts, name: str) -> Dict[str, dict]:
    """{Wikidata id: entity} for the things with a name that starts with the word `name`. The search
    reports one matching name per thing, so all its names are read from the thing itself."""
    hits = await _wikidata(facts, "search", action="wbsearchentities", search=name, language="en",
                           uselang="en", type="item", limit=str(MOST_HITS))
    if not hits:
        return {}
    things = await _wikidata(facts, "entities", action="wbgetentities", ids="|".join(hit["id"] for hit in hits),
                             props="labels|aliases|descriptions", languages="en")
    first_word = re.compile(rf"{re.escape(name)}(?!\w)", re.IGNORECASE)
    return {q: thing for q, thing in things.items() if any(first_word.match(n) for n in _names(thing))}


def _english(entity: dict, field: str) -> Optional[str]:
    return ((entity.get(field) or {}).get("en") or {}).get("value")


def _names(entity: dict) -> List[str]:
    also = [alias["value"] for alias in (entity.get("aliases") or {}).get("en", [])]
    return [n for n in [_english(entity, "labels"), *also] if n]


async def _leading_to(facts: WikidataFacts, items: List[str], pages: List[str]) -> Dict[str, List[dict]]:
    """{item: the chain of "is a" facts} for the `items` that are one of these Wikipedia pages, or a
    kind of one. A chain that goes on past "person" does not count: that a cartoonist called Jaguar is
    a human, and so an animal, is true and never what is meant."""
    if not items or not pages:
        return {}
    goals = {page["id"] for page in (await facts._pages(pages)).values()}
    await facts._read_up(items)
    found = {}
    for item in items:
        for goal, chain in facts._up(item, _ANY_RELATION).items():   # the nearest first
            if goal in goals and PERSON not in [fact["id"] for fact in chain[:-1]]:
                found.setdefault(item, chain)
    return found


async def _page_of_this_name(facts: WikidataFacts, name: str, subject: str,
                             found: Dict[str, List[dict]]) -> Dict[str, List[dict]]:
    """The one of `found` that the Wikipedia page "Mercury (planet)", or else "Mercury", is about."""
    titles = [name[:1].upper() + name[1:] + rest for rest in (f" ({subject})", "")]
    pages = await facts._pages(titles)
    for title in titles:
        item = pages.get(title, {}).get("id")
        if item in found:
            return {item: [_said("page_of_this_name", title, title, item)] + found[item]}
    return {}


def _said(relation: str, text: str, title: str, item: Optional[str] = None) -> dict:
    """Something Wikipedia says on the page `title`, in the shape of a Wikidata fact."""
    return {"item_id": None, "relation": relation, "id": item, "label": text,
            "source_url": wikipedia_entity_url(title.replace(" ", "_"))}


async def _meanings(facts: WikidataFacts, name: str, subject: str) -> List[Tuple[dict, List[str]]]:
    """Every line about `subject` on Wikipedia's page of the meanings of `name`, each with the pages it
    links to."""
    payload = await facts.wikipedia._get(facts.http_client, {
        "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
        "prop": "revisions|pageprops", "rvprop": "content", "rvslots": "main", "ppprop": "disambiguation",
        "titles": f"{name}|{name} (disambiguation)"})
    if "query" not in payload:
        raise WikipediaTransientError(f"an answer without pages: {str(payload)[:200]}")
    lines = []
    about = re.compile(rf"\b{re.escape(subject.removesuffix('s'))}(?:s|es)?\b", re.IGNORECASE)
    for page in payload["query"].get("pages", []):
        if "disambiguation" not in (page.get("pageprops") or {}):
            continue
        for line in page["revisions"][0]["slots"]["main"]["content"].splitlines():
            if line.startswith("*") and about.search(line):
                text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]|]*)\]\]", r"\1", line).replace("''", "").strip("* ")
                linked = [t for t in re.findall(r"\[\[([^\]|#]+)", line) if is_valid_title(t)]
                lines.append((_said("described_as", text, page["title"]), linked))
    return lines


async def _described(facts: WikidataFacts, item: str, why: List[dict]) -> dict:
    entity = (await _wikidata(facts, "entities", action="wbgetentities", ids=item,
                              props="claims|labels|descriptions", languages="en"))[item]
    found = {field: [(relation, prop, target) for relation, prop in relations for target in _targets(entity, prop)]
             for field, relations in (("also_says", ALSO_SAYS), ("how_it_is_obtained", OBTAINED))}
    await facts._read_items({target for told in found.values() for _, _, target in told})   # for their labels
    said = {"is_a": facts.is_a(item),
            **{field: [facts._fact(item, *fact) for fact in told] for field, told in found.items()}}
    return {
        "wikidata_id": item,
        "label": _english(entity, "labels"),
        "description": _english(entity, "descriptions"),
        "source_url": f"https://www.wikidata.org/wiki/{item}",
        "chosen_because": why,
        **said,
        "not_stated": [field for field, told in said.items() if not told],
    }
