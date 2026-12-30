"""Offline tests for GET /api/v1/describe: one name and its subject give sourced facts. The small
world below holds what Wikidata and Wikipedia said on 28 December 2026, in their answer format."""
import copy

import httpx
import pytest
from httpx import ASGITransport
from starlette.datastructures import State

from concept_digger.graph_store import GraphStore
from concept_digger.main import app
from concept_digger.wikidata_facts import WikidataFacts
from concept_digger.wikipedia_client import WikipediaTransientError

ITEMS = {  # id -> (label, description, names, {property: targets})
    "Q10998": ("potato", "species of plant", ["potato"], {"P31": ["Q16521"], "P279": ["Q11004x"]}),
    "Q16587531": ("potato", "staple food", ["potato", "spud"], {
        "P31": ["Q736427"], "P279": ["Q183319", "Q20136", "Q11004"], "P527": ["Q41534"], "P366": ["Q173265"]}),
    "Q3600041": ("88705 Potato", "asteroid", ["Potato"], {"P31": ["Q3863"]}),
    "Q177378": ("potato salad", "dish", ["potato salad"], {"P279": ["Q2095"]}),
    "Q736427": ("staple food", None, [], {"P279": ["Q2095"]}),
    "Q183319": ("tuber", None, [], {}), "Q20136": ("root vegetable", None, [], {"P279": ["Q11004"]}),
    "Q11004": ("vegetable", None, [], {"P279": ["Q2095"]}), "Q11004x": ("useful plant", None, [], {}),
    "Q16521": ("taxon", None, [], {}), "Q3863": ("asteroid", None, [], {}), "Q2095": ("food", None, [], {}),
    "Q41534": ("starch", None, [], {}), "Q173265": ("potato chip", None, [], {}),
    "Q888603": ("A2 road", "road in southern England", ["A2 road", "A2"], {"P31": ["Q34442"]}),
    "Q3600978": ("SAE 304 stainless steel", "most common stainless steel", ["A2 stainless steel"], {
        "P279": ["Q758257"], "P2079": ["Q1"]}),
    "Q758257": ("austenitic stainless steel", None, [], {"P279": ["Q172587"]}),
    "Q172587": ("stainless steel", None, [], {}), "Q34442": ("road", None, [], {"P279": ["Q83620"]}),
    "Q83620": ("road or street", None, [], {"P279": ["Q2221906"]}), "Q2221906": ("geographic location", None, [], {}),
    "Q34443": ("A2 surface", "kind of road", ["A2 surface"], {"P279": ["Q34442"]}),
    "Q2002016": ("fastener", None, [], {}), "Q1": ("smelting", None, [], {}),
    "Q13228": ("cream", "fatty dairy product", ["cream"], {"P279": ["Q2095"]}),
    "Q5790649": ("Cream", "sherry variety", ["Cream"], {"P279": ["Q2095"]}),
    "Q11254": ("table salt", None, ["table salt", "salt"], {"P279": ["Q2095"]}),
    "Q282694": ("sea salt", None, ["sea salt", "salt"], {"P279": ["Q2095"]}),
    "Q308": ("Mercury", "first planet from the Sun", ["Mercury"], {"P31": ["Q634"]}),
    "Q3855074": ("Mercury", "classical astrological planet", ["Mercury"], {"P31": ["Q634"]}),
    "Q634": ("planet", None, [], {}),
    "Q6122865": ("Jaguar", "Brazilian cartoonist", ["Jaguar"], {"P31": ["Q5"]}),
    "Q5": ("human", None, [], {"P279": ["Q729"]}), "Q729": ("animal", None, [], {}),
    "Q131605": ("Mars", "chocolate bar", ["Mars bar", "Mars"], {"P279": ["Q2095"]}),
    "Q695087": ("Mars, Incorporated", "American global food company", ["Mars, Incorporated"], {"P31": ["Q4830453"]}),
    "Q4830453": ("business", None, [], {"P279": ["Q783794"]}), "Q783794": ("company", None, [], {}),
    "Q312": ("Apple Inc.", "technology company", ["Apple Inc.", "Apple (company)"], {"P31": ["Q4830453"]}),
    "Q19939": ("tiger", "species of cat", ["tiger"], {"P31": ["Q16521"]}),
    "Q740762": ("Tiger", "sign of the Chinese zodiac", ["Tiger (zodiac)"], {"P31": ["Q6480"]}),
    "Q6480": ("sign of the zodiac", None, [], {}),
    "Q748146": ("Bristol Mercury", "British engine", ["Bristol Mercury", "Mercury"], {"P279": ["Q743004"]}),
    "Q743004": ("aircraft engine", None, [], {}),
    "Q7802000": ("Tiger", "town in Georgia", ["Tiger"], {"P31": ["Q2097994"]}),
    "Q2097994": ("municipal corporation", None, [], {"P279": ["Q167037"]}), "Q167037": ("corporation", None, [], {}),
    "Q213710": ("Apple Records", "record label", ["Apple Records", "Apple", "Apple (label)"], {"P31": ["Q783794"]}),
}
PAGES = {"Food": "Q2095", "Fastener": "Q2002016", "Stainless steel": "Q172587", "Potato": "Q10998",
         "Cream": "Q13228", "Planet": "Q634", "Mercury (planet)": "Q308", "Animal": "Q729", "Human": "Q5",
         "Aircraft engine": "Q743004", "Corporation": "Q167037", "Tiger": "Q19939", "Tiger (zodiac)": "Q740762",
         "Company": "Q783794", "Apple Inc.": "Q312", "Mars Inc.": "Q695087", "Road": "Q34442"}
REDIRECTS = {"Fasteners": "Fastener", "Planets": "Planet", "Companies": "Company", "Alloys of iron": "Stainless steel", "A2 (disambiguation)": "A2", "Apple (company)": "Apple Inc."}
MEANINGS = {
    "A2": """'''A2''' may refer to:
* [[A-2 tool steel]], an air-hardening SAE grade of tool steel
* A2 or SAE 304, a grade of [[stainless steel]] for fasteners
* [[A2 road (England)]], a [[road]] with few fastenings
""",
    "Mars (disambiguation)": "* [[Mars Inc.]], a confectioner and food company",
    "Tiger (disambiguation)": "* [[Tiger (zodiac)]], one of the animals in the Chinese zodiac",
}
ONLY_FOR_ALL_LANGUAGES = {"Q748146"}   # Wikidata keeps these names under "mul"


def wikidata(params):
    if params["action"] == "wbsearchentities":
        asked = params["search"].casefold()
        hits = [(q, name) for q, (_, _, names, _) in ITEMS.items()
                for name in [next((n for n in names if n.casefold().startswith(asked)), None)] if name]
        first, size = int(params.get("continue", 0)), int(params["limit"])
        more = {"search-continue": first + size} if len(hits) > first + size else {}
        return {"search": [{"id": q, "label": ITEMS[q][0], "description": ITEMS[q][1],
                            "match": {"type": "alias", "text": name}} for q, name in hits[first:first + size]], **more}
    ids, asked = params["ids"].split("|"), params["languages"].split("|")
    assert len(ids) <= 50, "Wikidata refuses more than 50"

    def language(q):
        return "mul" if q in ONLY_FOR_ALL_LANGUAGES else "en"
    return {"entities": {q: {
        "labels": {language(q): {"value": ITEMS[q][0]}} if language(q) in asked else {},
        "aliases": {language(q): [{"value": n} for n in ITEMS[q][2]]} if ITEMS[q][2] and language(q) in asked else {},
        "descriptions": {"en": {"value": ITEMS[q][1]}} if ITEMS[q][1] else {},
        "claims": {p: [{"rank": "normal", "mainsnak": {"datavalue": {"value": {"id": t}}}} for t in targets]
                   for p, targets in ITEMS[q][3].items()},
    } for q in ids}}


def wikipedia(params):
    titles = [t[:1].upper() + t[1:] for t in params["titles"].split("|")]
    pages = {}
    for title in (REDIRECTS.get(t, t) for t in titles):
        if title in MEANINGS:
            pages[title] = {"title": title, "pageprops": {"disambiguation": "", "wikibase_item": "Q219337"},
                            "revisions": [{"slots": {"main": {"content": MEANINGS[title]}}}]}
        elif title in PAGES:
            pages[title] = {"title": title, "pageprops": {"wikibase_item": PAGES[title]},
                            "revisions": [{"slots": {"main": {"content": "* food"}}}]}
        else:
            pages[title] = {"title": title, "missing": True}
    return {"query": {"pages": list(pages.values()),
                      "normalized": [{"from": t, "to": t[:1].upper() + t[1:]} for t in params["titles"].split("|")],
                      "redirects": [{"from": t, "to": REDIRECTS[t]} for t in titles if t in REDIRECTS]}}


def down(params):
    raise WikipediaTransientError("down")


class StubApi:
    def __init__(self, answer):
        self.answer = answer

    async def _get(self, client, params):
        return self.answer(params)


async def describe(tmp_path, name, subject, wiki=wikipedia, data=wikidata):
    async with httpx.AsyncClient() as http_client:
        local_app = copy.copy(app)
        local_app.state = State()
        local_app.state.wikidata = WikidataFacts(
            GraphStore(str(tmp_path / "g.json")), http_client, StubApi(wiki), StubApi(data))
        async with httpx.AsyncClient(transport=ASGITransport(app=local_app), base_url="http://test") as client:
            return await client.get("/api/v1/describe", params={"name": name, "subject": subject})


def labels(found):
    return [f["label"] for f in found]


async def test_potato_as_food_is_the_one_we_eat_and_every_fact_has_its_link(tmp_path):
    answer = await describe(tmp_path, "Potato", "food")
    body = answer.json()
    assert answer.status_code == 200, body
    assert body["wikidata_id"] == "Q16587531"   # not Q10998, the plant
    assert sorted(labels(body["is_a"])) == ["root vegetable", "staple food", "tuber", "vegetable"]
    assert [(f["relation"], f["label"]) for f in body["also_says"]] == [("has_part", "starch"), ("has_use", "potato chip")]
    assert labels(body["chosen_because"]) == ["staple food", "food"]
    for fact in body["is_a"] + body["also_says"]:
        assert fact["source_url"].startswith("https://www.wikidata.org/wiki/Q16587531#P")


async def test_what_no_source_states_is_not_stated(tmp_path):
    body = (await describe(tmp_path, "Potato", "food")).json()
    assert body["how_it_is_obtained"] == [] and body["not_stated"] == ["how_it_is_obtained"]


async def test_a2_in_fasteners_is_the_steel_and_not_the_road(tmp_path):
    body = (await describe(tmp_path, "A2", "fasteners")).json()
    assert (body["wikidata_id"], body["label"]) == ("Q3600978", "SAE 304 stainless steel")
    assert body["chosen_because"][0] == {
        "item_id": None, "relation": "described_as", "id": None, "label": "A2 or SAE 304, a grade of stainless steel for fasteners",
        "source_url": "https://en.wikipedia.org/wiki/A2"}
    assert labels(body["chosen_because"][1:]) == ["austenitic stainless steel", "stainless steel"]
    assert labels(body["how_it_is_obtained"]) == ["smelting"] and body["not_stated"] == ["also_says"]


async def test_two_things_that_fit_are_listed_and_none_is_picked(tmp_path):
    answer = await describe(tmp_path, "salt", "food")
    assert answer.status_code == 409
    assert [c["label"] for c in answer.json()["detail"]["candidates"]] == ["table salt", "sea salt"]


@pytest.mark.parametrize("name, subject, item, page", [
    ("cream", "food", "Q13228", "https://en.wikipedia.org/wiki/Cream"),
    ("Mercury", "planet", "Q308", "https://en.wikipedia.org/wiki/Mercury_(planet)"),
    ("Apple", "company", "Q312", "https://en.wikipedia.org/wiki/Apple_(company)"),   # not the record label
])
async def test_of_several_the_one_wikipedia_gives_this_name_is_meant(tmp_path, name, subject, item, page):
    body = (await describe(tmp_path, name, subject)).json()
    assert body["wikidata_id"] == item
    assert (body["chosen_because"][0]["relation"], body["chosen_because"][0]["source_url"]) == ("page_of_this_name", page)


async def test_a_person_is_not_offered_as_an_animal(tmp_path):
    assert (await describe(tmp_path, "Jaguar", "animal")).status_code == 404
    assert (await describe(tmp_path, "Jaguar", "human")).json()["wikidata_id"] == "Q6122865"


async def test_a_company_that_makes_food_is_not_a_food(tmp_path, monkeypatch):
    # Without the bar, only "Mars Inc., a confectioner and food company" mentions food.
    monkeypatch.delitem(ITEMS, "Q131605")
    assert (await describe(tmp_path, "Mars", "food")).status_code == 404


async def test_two_lines_about_the_subject_are_not_settled_by_their_order(tmp_path, monkeypatch):
    monkeypatch.setitem(MEANINGS, "A2", MEANINGS["A2"] + "* A2, a [[road]] for fasteners\n")
    answer = await describe(tmp_path, "A2", "fasteners")
    assert answer.status_code == 409
    assert {c["id"] for c in answer.json()["detail"]["candidates"]} == {"Q3600978", "Q34443"}


async def test_a_second_name_counts_as_the_name(tmp_path):
    # The search says only that "Mars bar" matches; that "Mars" is also its name is in the item.
    assert (await describe(tmp_path, "Mars", "food")).json()["wikidata_id"] == "Q131605"


@pytest.mark.parametrize("name, subject, seen", [
    ("A2", "food", ["Q888603"]),       # there is an A2, and nothing says that it is food
    ("Potato", "fasteners", ["Q10998", "Q16587531", "Q3600041"]),
    ("Potato", "no such subject", ["Q10998", "Q16587531", "Q3600041"]),
    ("Zzyzx", "food", []),
])
async def test_when_no_source_connects_the_two_it_is_not_known(tmp_path, name, subject, seen):
    answer = await describe(tmp_path, name, subject)
    assert answer.status_code == 404
    assert [c["id"] for c in answer.json()["detail"]["candidates"]] == seen


@pytest.mark.parametrize("wiki, data", [(down, wikidata), (wikipedia, down), (wikipedia, lambda p: {"batchcomplete": True})])
async def test_an_outage_is_not_the_same_as_not_known(tmp_path, wiki, data):
    assert (await describe(tmp_path, "Potato", "food", wiki, data)).status_code == 502


@pytest.mark.parametrize("name, subject", [("", "food"), ("Potato", " "), ("Potato|Q5", "food"), ("Potato", "[[x]]")])
async def test_a_name_that_no_page_can_have_is_refused(tmp_path, name, subject):
    assert (await describe(tmp_path, name, subject)).status_code in (400, 422)


async def test_a_line_about_another_meaning_is_not_used_when_the_name_has_its_own_page(tmp_path):
    # Wikidata does not lead from the tiger to "animal". The sign of the zodiac is no answer to that.
    answer = await describe(tmp_path, "Tiger", "animal")
    assert answer.status_code == 404
    assert "Q19939" in [c["id"] for c in answer.json()["detail"]["candidates"]]


async def test_all_things_with_the_name_are_read_and_not_only_the_first_50(tmp_path, monkeypatch):
    for n in range(60):
        monkeypatch.setitem(ITEMS, f"Q90{n:02}", ("Cream", "album", ["Cream"], {"P31": ["Q16521"]}))
    monkeypatch.setitem(ITEMS, "Q9999", ("Cream", "a third cream", ["Cream"], {"P279": ["Q2095"]}))
    monkeypatch.delitem(PAGES, "Cream")   # so that nothing settles it
    answer = await describe(tmp_path, "cream", "food")
    assert answer.status_code == 409
    assert "Q9999" in [c["id"] for c in answer.json()["detail"]["candidates"]]


async def test_a_name_that_is_the_same_in_all_languages_counts(tmp_path):
    body = (await describe(tmp_path, "Mercury", "aircraft engine")).json()
    assert (body.get("wikidata_id"), body.get("label")) == ("Q748146", "Bristol Mercury")


async def test_a_town_is_not_offered_as_a_corporation(tmp_path):
    assert (await describe(tmp_path, "Tiger", "corporation")).status_code == 404


@pytest.mark.parametrize("name, one, many", [("Mercury", "planet", "planets"), ("Apple", "company", "companies")])
async def test_a_subject_in_the_plural_gives_the_same_thing(tmp_path, name, one, many):
    ids = {(await describe(tmp_path, name, subject)).json().get("wikidata_id") for subject in (one, many)}
    assert len(ids) == 1 and None not in ids


async def test_a_line_is_found_by_the_name_wikipedia_gives_the_subject(tmp_path):
    # "Alloys of iron" is not in any line; the page it leads to, "Stainless steel", is.
    assert (await describe(tmp_path, "A2", "alloys of iron")).json().get("wikidata_id") == "Q3600978"


async def test_the_subject_is_a_whole_word_and_may_hold_any_sign(tmp_path, monkeypatch):
    monkeypatch.setitem(MEANINGS, "A2", "* A2, a grade of [[stainless steel]] seen in New York\n* A2, a [[road]] for C++\n")
    assert (await describe(tmp_path, "A2", "news")).status_code == 404
    assert (await describe(tmp_path, "A2", "C++")).json().get("wikidata_id") == "Q34443"


@pytest.mark.parametrize("name, subject, item", [
    ("Mercury_(planet)", "planet", "Q308"), ("Mercury (planet)", "planets", "Q308"), ("table_salt", "food", "Q11254")])
async def test_a_name_can_be_written_as_dig_gives_it(tmp_path, name, subject, item):
    assert (await describe(tmp_path, name, subject)).json().get("wikidata_id") == item


async def test_a_name_with_a_note_is_that_page_or_nothing(tmp_path):
    # There are two planets called Mercury, and the page asked for is about neither.
    assert (await describe(tmp_path, "Mercury (planet)", "food")).status_code == 404
    assert (await describe(tmp_path, "Mercury (mythology)", "planet")).status_code == 404


async def test_the_last_fact_of_the_longest_chain_has_its_name(tmp_path, monkeypatch):
    for n in range(1, 6):
        monkeypatch.setitem(ITEMS, f"Q70{n}", (f"class {n}", None, [], {"P279": [f"Q70{n + 1}" if n < 5 else "Q2095"]}))
    monkeypatch.setitem(ITEMS, "Q700", ("Zog", None, ["Zog"], {"P279": ["Q701"]}))
    body = (await describe(tmp_path, "Zog", "food")).json()
    assert labels(body["chosen_because"]) == ["class 1", "class 2", "class 3", "class 4", "class 5", "food"]


async def test_a_page_that_arrives_without_its_text_is_an_outage(tmp_path):
    def cut(params):
        answer = wikipedia(params)
        for page in answer["query"]["pages"]:
            page.pop("revisions", None)
        return answer
    assert (await describe(tmp_path, "A2", "fasteners", cut)).status_code == 502
