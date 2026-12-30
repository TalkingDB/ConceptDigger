"""One name, described with facts that each carry their source.

Many things share a name: the potato we eat, the plant, an asteroid, a song. The subject says which
one is meant, and only a stated fact connects the two:
1. on Wikidata, the thing with exactly this name whose "is a" facts lead to the subject
   (potato -> staple food -> food);
2. else, when the name alone is Wikipedia's page of its meanings, a line there that mentions the
   subject. For A2 and fasteners it is "A2 or SAE 304, a grade of stainless steel for fasteners", and
   the thing whose "is a" facts lead to a page linked in that line is the one meant. One named thing
   does not count here: a food company is not a food. And "Tiger" has a page of its own, about the
   cat, so the line "one of the animals in the Chinese zodiac" does not say what a tiger is.
Of several that fit, the one Wikipedia keeps its page of this name for is meant (cream as food is the
dairy product, not the sherry). When that does not settle it, or nothing fits, nothing is picked: the
caller gets the candidates.
"""
import re
from typing import Dict, List, Optional, Set, Tuple

from .category import wikipedia_entity_url
from .wikidata_facts import IDS_PER_REQUEST, LANGUAGES, RELATIONS, WikidataFacts, _targets, in_english
from .wikipedia_client import WikipediaTransientError, is_valid_title

ALSO_SAYS = (("has_part", "P527"), ("has_use", "P366"))   # shown, never proposed as facts
OBTAINED = (("fabrication_method", "P2079"),)
# True on Wikidata and never what is meant: a cartoonist called Jaguar is a human and so an animal, a
# town is a municipal corporation and so a corporation, a cruise ship is a hotel and so a company.
# A list by hand: add the next one here when it shows up.
NOT_BY_WAY_OF = {"Q5", "Q2097994", "Q837766", "Q39804"}   # human, municipal corporation, local authority, cruise ship
_ANY_RELATION = tuple(relation for relation, _ in RELATIONS)


class NotSettled(Exception):
    """No single thing is meant. `several`: more than one fits; else nothing connects name and subject."""

    def __init__(self, several: bool, candidates: List[dict]):
        super().__init__("more than one thing fits" if several else "no source connects them")
        self.several, self.candidates = several, candidates


async def describe(facts: WikidataFacts, name: str, subject: str) -> dict:
    bare, _, note = name.partition(" (")   # with a note, "Mercury (planet)", it is that page or nothing
    page = (await facts._pages([subject])).get(subject)
    # "planets" leads to the page Planet, and both are looked for
    subjects = list(dict.fromkeys([subject, page["title"][:1].lower() + page["title"][1:]] if page else [subject]))
    hits = await _search(facts, bare)
    same_name = [q for q, hit in hits.items() if bare.casefold() in (
        form.casefold() for n in _names(hit) for form in (n, n.split(" (")[0]))]   # "Apple (company)" is an Apple
    found = await _leading_to(facts, same_name, {page["id"]} if page else set())
    if not found and not note:
        for said, linked in await _meanings(facts, bare, subjects):
            goals = {p["id"] for p in (await facts._pages(linked)).values()}
            for q, chain in (await _leading_to(facts, list(hits), goals)).items():
                if not facts.kinds(q):
                    found.setdefault(q, [said] + chain)
    if note:
        found = await _page_of_this_name(facts, [name], found)
    elif len(found) > 1:
        found = await _page_of_this_name(facts, [*(f"{bare} ({s})" for s in subjects), bare], found) or found
    if len(found) != 1:
        raise NotSettled(bool(found), [
            {"id": q, "label": in_english(hits[q], "labels"), "description": in_english(hits[q], "descriptions"),
             "source_url": f"https://www.wikidata.org/wiki/{q}"} for q in found or same_name])
    [(item, why)] = found.items()
    return await _described(facts, item, why)


async def _wikidata(facts: WikidataFacts, answer: str, **params) -> dict:
    payload = await facts.wikidata._get(facts.http_client, {"format": "json", "formatversion": "2", **params})
    if answer not in payload:
        raise WikipediaTransientError(f"an answer without {answer}: {str(payload)[:200]}")
    return payload


async def _search(facts: WikidataFacts, name: str) -> Dict[str, dict]:
    """{Wikidata id: entity} for the things with a name that starts with the word `name`. The search
    reports one matching name per thing, so all its names are read from the thing itself."""
    ids, start = [], 0
    while start is not None:
        found = await _wikidata(facts, "search", action="wbsearchentities", search=name, language="en", uselang="en",
                                type="item", limit=str(IDS_PER_REQUEST), **{"continue": str(start)})
        ids += [hit["id"] for hit in found["search"]]
        start = found.get("search-continue")
    things: Dict[str, dict] = {}
    for start in range(0, len(ids), IDS_PER_REQUEST):
        things.update((await _wikidata(
            facts, "entities", action="wbgetentities", ids="|".join(ids[start:start + IDS_PER_REQUEST]),
            props="labels|aliases|descriptions", languages=LANGUAGES))["entities"])
    first_word = re.compile(rf"{re.escape(name)}(?!\w)", re.IGNORECASE)
    return {q: thing for q, thing in things.items() if any(first_word.match(n) for n in _names(thing))}


def _names(entity: dict) -> List[str]:
    also = [alias["value"] for aliases in (entity.get("aliases") or {}).values() for alias in aliases]
    return [n for n in [in_english(entity, "labels"), *also] if n]


async def _leading_to(facts: WikidataFacts, items: List[str], goals: Set[str]) -> Dict[str, List[dict]]:
    """{item: the chain of "is a" facts} for the `items` that are one of the `goals`, or a kind of one."""
    if not items or not goals:
        return {}
    await facts._read_up(items)
    await facts._read_items(goals)   # the longest chain ends at a class that was not read
    found = {}
    for item in items:
        for goal, chain in facts._up(item, _ANY_RELATION).items():   # the nearest first
            if goal in goals and NOT_BY_WAY_OF.isdisjoint(fact["id"] for fact in chain[:-1]):
                found.setdefault(item, chain)
    return found


async def _page_of_this_name(facts: WikidataFacts, titles: List[str],
                             found: Dict[str, List[dict]]) -> Dict[str, List[dict]]:
    """The one of `found` that the first of these Wikipedia pages is about: "Mercury (planet)", or else "Mercury"."""
    titles = [title[:1].upper() + title[1:] for title in titles]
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


async def _meanings(facts: WikidataFacts, name: str, subjects: List[str]) -> List[Tuple[dict, List[str]]]:
    """Every line about the subject on Wikipedia's page of the meanings of `name`, each with the pages
    it links to. None when `name` alone is a page about one thing."""
    payload = await facts.wikipedia._get(facts.http_client, {
        "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
        "prop": "revisions|pageprops", "rvprop": "content", "rvslots": "main", "ppprop": "disambiguation",
        "titles": f"{name}|{name} (disambiguation)"})
    if "query" not in payload:
        raise WikipediaTransientError(f"an answer without pages: {str(payload)[:200]}")
    pages = [page for page in payload["query"].get("pages", []) if not page.get("missing")]
    if any("disambiguation" not in (page.get("pageprops") or {}) for page in pages):
        return []
    lines = []
    about = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, subjects))})(?:s|es)?(?!\w)", re.IGNORECASE)
    for page in pages:
        try:
            text = page["revisions"][0]["slots"]["main"]["content"]
        except (KeyError, IndexError) as exc:
            raise WikipediaTransientError(f"an answer without the text of {page['title']}") from exc
        for line in text.splitlines():
            if line.startswith("*") and about.search(line):
                text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]|]*)\]\]", r"\1", line).replace("''", "").strip("* ")
                linked = [t for t in re.findall(r"\[\[([^\]|#]+)", line) if is_valid_title(t)]
                lines.append((_said("described_as", text, page["title"]), linked))
    return lines


async def _described(facts: WikidataFacts, item: str, why: List[dict]) -> dict:
    entity = (await _wikidata(facts, "entities", action="wbgetentities", ids=item,
                              props="claims|labels|descriptions", languages=LANGUAGES))["entities"][item]
    found = {field: [(relation, prop, target) for relation, prop in relations for target in _targets(entity, prop)]
             for field, relations in (("also_says", ALSO_SAYS), ("how_it_is_obtained", OBTAINED))}
    await facts._read_items({target for told in found.values() for _, _, target in told})   # for their labels
    said = {"is_a": facts.is_a(item),
            **{field: [facts._fact(item, *fact) for fact in told] for field, told in found.items()}}
    return {
        "wikidata_id": item,
        "label": in_english(entity, "labels"),
        "description": in_english(entity, "descriptions"),
        "source_url": f"https://www.wikidata.org/wiki/{item}",
        "chosen_because": why,
        **said,
        "not_stated": [field for field, told in said.items() if not told],
    }
