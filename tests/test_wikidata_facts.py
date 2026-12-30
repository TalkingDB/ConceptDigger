"""Offline tests for `wikidata` on /dig: named things are listed apart, the rest carries sourced
"is a" facts. The two APIs answer from the small world below, in their real answer format."""
import copy

import httpx
import pytest
from httpx import ASGITransport
from starlette.datastructures import State

from concept_digger import main
from concept_digger.dig import run_dig
from concept_digger.graph_store import GraphStore
from concept_digger.hydration import HydrationService, SparqlBudget
from concept_digger.main import app
from concept_digger.wikidata_facts import WikidataFacts, _targets
from concept_digger.wikipedia_client import WikipediaTransientError
from tests.live_harness import dig_response

LOANS = "Category:Loans"
# page -> (Wikidata id, description). "Moscow_loan" redirects to a political party.
PAGES = {
    "Category:Loans": ("Q9", None), "Loans": ("Q1", "lending of money"), "Payday_loan": ("Q2", "short term loan"),
    "Loan_Shark_(film)": ("Q3", "1952 film"), "Grey_Poupon": ("Q4", "brand of mustard"),
    "Loan-to-value_ratio": ("Q5000", "financial ratio"), "Rapid_Finance": ("Q6", "lender"),
    "Moscow_loan": ("Q7", "political party"),
}
REDIRECTS = {"Loans": "Loan", "Moscow loan": "Some party"}
FACTS = {  # id -> (label, instance of, subclass of)
    "Q9": ("Category:Loans", [], []), "Q1": ("loan", [], ["Q10"]), "Q2": ("payday loan", [], ["Q20"]), "Q20": ("short term loan", [], ["Q1"]),
    "Q3": ("Loan Shark", ["Q30"], []), "Q30": ("film", [], ["Q17537576"]),
    "Q4": ("Grey Poupon", ["Q431289"], ["Q40"]), "Q6": ("Rapid Finance", ["Q60"], []),
    "Q60": ("lender", [], ["Q4830453"]), "Q7": ("a party", ["Q43229"], []),
}


class StubApi:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    async def _get(self, client, params):
        self.calls += 1
        return self.answer(params)


def wikipedia(params):
    by_title = {name.replace("_", " "): page for name, page in PAGES.items()}
    asked = params["titles"].split("|")
    normal = [{"from": t, "to": t.replace("_", " ")} for t in asked if "_" in t]
    titles = [t.replace("_", " ") for t in asked]
    return {"query": {
        "normalized": normal,
        "redirects": [{"from": t, "to": REDIRECTS[t]} for t in titles if t in REDIRECTS],
        "pages": [{"title": REDIRECTS.get(t, t), "description": by_title[t][1],
                   "pageprops": {"wikibase_item": by_title[t][0]}} for t in titles if t in by_title],
    }}


def wikidata(params):
    def claims(targets):
        return [{"rank": "normal", "mainsnak": {"datavalue": {"value": {"id": t}}}} for t in targets]
    out = {}
    for q in params["ids"].split("|"):
        label, instance_of, subclass_of = FACTS.get(q, (None, [], []))
        out[q] = {"labels": {"en": {"value": label}} if label else {},
                  "claims": {"P31": claims(instance_of), "P279": claims(subclass_of),
                             "P301": claims(["Q1"] if q == "Q9" else [])}}
    return {"entities": out}


def down(params):
    raise WikipediaTransientError("down")


def cached_loans(tmp_path):
    """A graph in which everything /dig would ask DBpedia for is already stored."""
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    store.ensure_node(LOANS, "test")
    for page in PAGES:
        if not page.endswith("Loans"):
            store.ensure_node(page, "test")
            store.ensure_edge(LOANS, page)
            store.add_synonyms(page, [(page.lower(), "rdfs:label")])
            store.mark_synonyms_hydrated(page)
            store.set_abstract(page, None, "2026-12-23")
    store.mark_structure_hydrated(LOANS)
    return store


async def dig(tmp_path, wiki=wikipedia, data=wikidata, store=None, **body):
    store = store or cached_loans(tmp_path)
    async with httpx.AsyncClient() as http_client:
        local_app = copy.copy(app)
        local_app.state = State()
        local_app.state.store = store
        local_app.state.hydration = HydrationService(store, None, http_client)
        local_app.state.wikidata = WikidataFacts(store, http_client, StubApi(wiki), StubApi(data))
        async with httpx.AsyncClient(transport=ASGITransport(app=local_app), base_url="http://test") as client:
            answer = await client.post("/api/v1/dig", json={"categories": [LOANS], "max_depth": 0, **body})
    assert answer.status_code == 200, answer.text
    return answer.json()


async def test_without_the_flag_the_answer_has_only_the_old_fields(tmp_path):
    body = await dig(tmp_path)
    assert set(body) == {"data", "status", "failed_requests", "error"}
    assert len(body["data"]) == 6
    assert all(set(d) == {"entity_url", "entity", "surface_text", "seed_category"} for d in body["data"])


async def test_named_things_are_listed_apart_with_their_kind(tmp_path):
    body = await dig(tmp_path, wikidata=True)
    assert {d["entity"]: d["kind"] for d in body["left_out"]} == {
        "Loan_Shark_(film)": "creative work", "Rapid_Finance": "organisation"}
    # The fact behind the kind, so that a person can check it.
    assert [[f["label"] for f in d["is_a"]] for d in body["left_out"] if d["kind"] == "creative work"] == [["film"]]
    # A brand that is also a kind of mustard stays; so does a page Wikidata says nothing about,
    # and a redirect, whose item describes another page.
    assert {d["entity"] for d in body["data"]} == {
        "Payday_loan", "Grey_Poupon", "Loan-to-value_ratio", "Moscow_loan"}


async def test_facts_carry_their_source_and_lead_to_the_seed(tmp_path):
    data = {d["entity"]: d for d in (await dig(tmp_path, wikidata=True))["data"]}
    payday = data["Payday_loan"]
    assert payday["wikidata_id"] == "Q2"
    assert payday["is_a"] == [{"item_id": "Q2", "relation": "subclass_of", "id": "Q20", "label": "short term loan",
                               "source_url": "https://www.wikidata.org/wiki/Q2#P279"}]
    # The second fact is about "short term loan", not about the page.
    assert [(f["item_id"], f["label"], f["source_url"]) for f in payday["kind_of_seed"]] == [
        ("Q2", "short term loan", "https://www.wikidata.org/wiki/Q2#P279"),
        ("Q20", "loan", "https://www.wikidata.org/wiki/Q20#P279")]
    assert payday["parents"] == [{"entity": LOANS, "relation": "dct:subject",
                                  "source_url": "https://en.wikipedia.org/wiki/Payday_loan"}]
    assert data["Loan-to-value_ratio"]["kind_of_seed"] is None
    assert data["Loan-to-value_ratio"]["is_a"] == []
    assert data["Moscow_loan"]["wikidata_id"] is None


@pytest.mark.parametrize("wiki, data", [(down, wikidata), (wikipedia, down)])
async def test_an_outage_keeps_every_page_and_the_next_dig_asks_again(tmp_path, wiki, data):
    store = cached_loans(tmp_path)
    body = await dig(tmp_path, wiki, data, store, wikidata=True)
    assert len(body["data"]) == 6 and body["left_out"] == []
    assert all(d["is_a"] is None for d in body["data"])   # "not read", never "nothing is known"
    assert body["status"] == "incomplete" and LOANS in body["error"] and body["failed_requests"] == 0
    assert len((await dig(tmp_path, store=store, wikidata=True))["left_out"]) == 2


async def test_a_seed_about_named_things_keeps_them(tmp_path, monkeypatch):
    monkeypatch.setitem(PAGES, "Payday_loan", ("Q3", "a second film"))
    body = await dig(tmp_path, wikidata=True)
    assert [d["entity"] for d in body["left_out"]] == ["Rapid_Finance"]


def failing_at(answer, *numbers):
    """`answer`, except that these calls (counted from 1) meet an outage."""
    seen = []

    def reply(params):
        seen.append(params)
        return down(params) if len(seen) in numbers else answer(params)
    return reply


async def test_a_short_outage_at_the_start_leaves_nothing_out(tmp_path):
    # The seed's own pages were not read, so what the seed is about is not known either.
    store = cached_loans(tmp_path)
    store.ensure_edge("Category:Loans", "Category:Lenders")
    store.ensure_edge("Category:Lenders", "Rapid_Finance")
    store.mark_structure_hydrated("Category:Lenders")
    store.mark_synonyms_hydrated("Category:Lenders")
    body = await dig(tmp_path, failing_at(wikipedia, 1), store=store, wikidata=True, max_depth=1)
    assert body["left_out"] == [] and "Rapid_Finance" in {d["entity"] for d in body["data"]}


async def test_an_outage_is_met_once_per_dig(tmp_path):
    store = cached_loans(tmp_path)
    for n in range(20):
        store.ensure_edge(LOANS, f"Category:C{n}")
        store.ensure_edge(f"Category:C{n}", f"P{n}")
        for name in (f"Category:C{n}", f"P{n}"):
            store.mark_synonyms_hydrated(name)
        store.mark_structure_hydrated(f"Category:C{n}")
        store.set_abstract(f"P{n}", None, "2026-12-23")
    calls = []
    await dig(tmp_path, lambda params: calls.append(params) or down(params), store=store, wikidata=True, max_depth=1)
    assert len(calls) == 1


async def test_an_outage_at_the_subject_is_not_a_complete_answer(tmp_path):
    # Every page has its facts, but the filter did not run and no page has `kind_of_seed`.
    body = await dig(tmp_path, failing_at(wikipedia, 2), wikidata=True)
    assert body["left_out"] == [] and body["status"] == "incomplete"


def cut_short(params, always=False):
    """Wikidata drops the last items of an answer over 12 MB, with only a warning."""
    answer = wikidata(params)
    if len(answer["entities"]) > 1 or always:
        answer["entities"] = dict(list(answer["entities"].items())[:0 if always else 1])
        answer["warnings"] = {"result": {"warnings": "This result was truncated"}}
    return answer


async def test_items_cut_from_a_large_answer_are_asked_for_again(tmp_path):
    whole = await dig(tmp_path / "a", wikidata=True)
    assert await dig(tmp_path / "b", data=cut_short, wikidata=True) == whole


async def test_items_that_never_arrive_are_not_read_instead_of_nothing_known(tmp_path):
    body = await dig(tmp_path, data=lambda params: cut_short(params, always=True), wikidata=True)
    assert body["status"] == "incomplete" and all(d["is_a"] is None for d in body["data"])


async def test_a_page_of_two_kinds_stays_when_the_seed_is_about_one_of_them(tmp_path, monkeypatch):
    # The United Kingdom is a place in four steps and an organisation in five; France is both in five.
    monkeypatch.setitem(FACTS, "Q70", ("country", [], ["Q43229", "Q71"]))
    monkeypatch.setitem(FACTS, "Q71", ("territory", [], ["Q2221906"]))
    monkeypatch.setitem(FACTS, "Q72", ("island country", [], ["Q2221906", "Q70"]))
    store = GraphStore(str(tmp_path / "g.json"))
    store.ensure_node(LOANS, "test")
    for n, kind in enumerate(["Q70", "Q70", "Q70", "Q70", "Q70", "Q72"]):
        monkeypatch.setitem(PAGES, f"Country_{n}", (f"Q80{n}", None))
        monkeypatch.setitem(FACTS, f"Q80{n}", (f"country {n}", [kind], []))
        store.ensure_node(f"Country_{n}", "test")
        store.ensure_edge(LOANS, f"Country_{n}")
        store.mark_synonyms_hydrated(f"Country_{n}")
        store.set_abstract(f"Country_{n}", None, "2026-12-23")
    store.mark_structure_hydrated(LOANS)
    assert (await dig(tmp_path, store=store, wikidata=True))["left_out"] == []


async def test_a_few_pages_do_not_decide_what_a_seed_is_about(tmp_path):
    # Category:Volcanoes_of_Europe has two pages of its own, and neither is a volcano.
    store = cached_loans(tmp_path)
    store.ensure_node("Category:Money", "test")
    store.ensure_edge("Category:Money", LOANS)
    store.ensure_edge("Category:Money", "Payday_loan")
    store.mark_structure_hydrated("Category:Money")
    store.mark_synonyms_hydrated(LOANS)
    body = await dig(tmp_path, store=store, wikidata=True, categories=["Category:Money"], max_depth=1)
    assert body["left_out"] == [] and body["status"] == "complete"


async def test_only_the_preferred_statements_count_when_wikidata_marks_some():
    def statement(target, rank):
        return {"rank": rank, "mainsnak": {"datavalue": {"value": {"id": target}}}}
    # Liechtenstein: a state of a confederation that ended in 1813, and a sovereign state (preferred).
    entity = {"claims": {"P31": [statement("Q1", "normal"), statement("Q2", "preferred"), statement("Q3", "deprecated")],
                         "P279": [statement("Q4", "normal"), statement("Q5", "deprecated"),
                                  {"rank": "normal", "mainsnak": {"snaktype": "novalue"}}]}}
    assert (_targets(entity, "P31"), _targets(entity, "P279")) == (["Q2"], ["Q4"])


def test_the_live_checks_see_only_the_documented_fields():
    # They run on a push to master, and a deployment waits for them.
    document = {"entity_url": "u", "entity": "e", "surface_text": [], "seed_category": "s"}
    assert dig_response([document], used=1, failed=0)["data"] == [document]


async def test_a_seed_with_only_subcategories_leaves_nothing_out(tmp_path):
    store = cached_loans(tmp_path)
    store.ensure_node("Category:Money", "test")
    store.ensure_edge("Category:Money", LOANS)
    store.mark_structure_hydrated("Category:Money")
    store.mark_synonyms_hydrated(LOANS)
    body = await dig(tmp_path, store=store, wikidata=True, categories=["Category:Money"], max_depth=1)
    assert body["left_out"] == []
    assert {d["entity"]: d["wikidata_id"] for d in body["data"]}["Rapid_Finance"] == "Q6"


async def test_a_half_read_item_is_read_again(tmp_path):
    # The items are read and their classes are not. "Loan Shark is a Q30" alone does not say film.
    store = cached_loans(tmp_path)
    async with httpx.AsyncClient() as http_client:
        facts = WikidataFacts(store, http_client, StubApi(wikipedia), StubApi(failing_at(wikidata, 2)))
        pages = [p for p in PAGES if not p.endswith("Loans")]
        assert not await facts.hydrate(pages)
        store.graph.nodes["Loan_Shark_(film)"]["wikidata_id"] = "Q3"   # the id is known from the cache file
        assert facts.is_a("Q3") is None and facts.kinds("Q3") == []
        assert await facts.hydrate(pages)
        assert facts.kinds("Q3") == ["creative work"]


@pytest.mark.parametrize("answer", [{"error": {"code": "maxlag"}}, {"batchcomplete": True}, ValueError("not JSON")])
@pytest.mark.parametrize("api", ["wiki", "data"])
async def test_an_answer_without_content_is_an_outage(tmp_path, api, answer):
    def empty(params):
        if isinstance(answer, Exception):
            raise answer
        return answer
    store = cached_loans(tmp_path)
    body = await dig(tmp_path, store=store, wikidata=True, **{api: empty})
    assert len(body["data"]) == 6 and body["left_out"] == []
    assert len((await dig(tmp_path, store=store, wikidata=True))["left_out"]) == 2


async def test_a_restart_during_an_outage_says_not_read(tmp_path):
    store = cached_loans(tmp_path)
    await dig(tmp_path, store=store, wikidata=True)   # the ids are now in the cache
    body = await dig(tmp_path, down, down, store, wikidata=True)
    assert {d["entity"]: d["is_a"] for d in body["data"]}["Payday_loan"] is None


async def test_without_pages_none_are_read_or_listed(tmp_path):
    asked = []
    body = await dig(tmp_path, lambda p: asked.append(p["titles"]) or wikipedia(p), wikidata=True, return_pages=False)
    assert body["left_out"] == [] and asked == ["Category:Loans|Loans"]   # only what the seed is about


async def test_parents_are_the_categories_this_dig_went_through(tmp_path):
    store = cached_loans(tmp_path)
    store.ensure_node("Category:Another_dig", "test")
    store.ensure_edge("Category:Another_dig", "Payday_loan")
    data = {d["entity"]: d for d in (await dig(tmp_path, store=store, wikidata=True))["data"]}
    assert [p["entity"] for p in data["Payday_loan"]["parents"]] == [LOANS]


async def test_a_failed_lookup_with_everything_left_out_is_incomplete_not_failed(tmp_path, monkeypatch):
    kinds = ["Q5", "Q43229", "Q431289", "Q17537576", "Q820655"]   # five kinds, so none is what the seed is about
    store = GraphStore(str(tmp_path / "g.json"))
    store.ensure_node(LOANS, "test")
    for n, kind in enumerate(kinds):
        monkeypatch.setitem(PAGES, f"Thing_{n}", (f"Q90{n}", None))
        monkeypatch.setitem(FACTS, f"Q90{n}", (f"thing {n}", [kind], []))
        store.ensure_node(f"Thing_{n}", "test")
        store.ensure_edge(LOANS, f"Thing_{n}")
    store.mark_structure_hydrated(LOANS)
    budget = SparqlBudget()
    budget.used = budget.failed = 1   # one DBpedia lookup was made, and it failed
    async with httpx.AsyncClient() as http_client:
        hydration = HydrationService(store, None, http_client)

        async def exists(*args):
            return True
        hydration.category_exists = exists
        answer = await run_dig(hydration, store, [(LOANS, 0, 0, 1)], budget, fixed=True, wikidata=WikidataFacts(
            store, http_client, StubApi(wikipedia), StubApi(wikidata)))
    assert answer.data == [] and len(answer.left_out) == 5
    assert answer.status == "incomplete"


async def test_facts_about_wikipedia_itself_are_not_given(tmp_path, monkeypatch):
    # "List of loan types" is a "Wikimedia list article": true of the page, nothing about loans.
    monkeypatch.setitem(FACTS, "Q2", ("types of loan", ["Q13406463"], []))
    data = {d["entity"]: d for d in (await dig(tmp_path, wikidata=True))["data"]}
    assert data["Payday_loan"]["is_a"] == []


async def test_a_name_kept_for_all_languages_is_read(tmp_path):
    def data(params):   # Wikidata keeps some names, mostly of people and things sold, only under "mul"
        answer = wikidata(params)
        for entity in answer["entities"].values():
            entity["labels"] = {"mul": entity["labels"]["en"]} if entity["labels"] and "mul" in params["languages"].split("|") else {}
        return answer
    [payday] = [d for d in (await dig(tmp_path, data=data, wikidata=True))["data"] if d["entity"] == "Payday_loan"]
    assert [f["label"] for f in payday["is_a"]] == ["short term loan"]


async def test_a_list_page_stays(tmp_path, monkeypatch):
    # On Wikidata a list article is, further up, a publication.
    monkeypatch.setitem(FACTS, "Q13406463", ("Wikimedia list article", [], ["Q732577"]))
    monkeypatch.setitem(FACTS, "Q2", ("types of loan", ["Q13406463"], []))
    assert "Payday_loan" in {d["entity"] for d in (await dig(tmp_path, wikidata=True))["data"]}


async def test_the_server_asks_wikipedia_for_pages_and_wikidata_for_items(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "settings", type("Settings", (), {
        "cache_file_path": str(tmp_path / "g.json"), "persist_interval_seconds": 0, "sparql_timeout_seconds": 1}))
    async with main.lifespan(app):
        facts = app.state.wikidata
    assert "wikipedia.org" in facts.wikipedia.api_url and "wikidata.org" in facts.wikidata.api_url


async def test_every_page_of_a_big_category_is_read_and_50_are_asked_for_at_a_time(tmp_path, monkeypatch):
    store, asked = cached_loans(tmp_path), []
    for n in range(120):
        monkeypatch.setitem(PAGES, f"Lender_{n}", (f"Q7{n:03}", None))
        monkeypatch.setitem(FACTS, f"Q7{n:03}", (f"lender {n}", [], ["Q1"]))
        store.ensure_node(f"Lender_{n}", "test")
        store.ensure_edge(LOANS, f"Lender_{n}")
        store.mark_synonyms_hydrated(f"Lender_{n}")
        store.set_abstract(f"Lender_{n}", None, "2026-12-23")
    body = await dig(tmp_path, lambda p: asked.append(p) or wikipedia(p), lambda p: asked.append(p) or wikidata(p),
                     store, wikidata=True)
    assert all(d["is_a"] for d in body["data"] if d["entity"].startswith("Lender_"))
    assert max(len((p.get("titles") or p["ids"]).split("|")) for p in asked) == 50
    # What the answers are read for is asked for.
    for p in asked:
        if p["action"] == "query":
            assert (p["redirects"], p["ppprop"], p["prop"]) == ("1", "wikibase_item", "pageprops|description")
        else:
            assert p["props"] == "claims|labels"


async def test_the_shortest_chain_wins_and_a_circle_ends(tmp_path, monkeypatch):
    monkeypatch.setitem(FACTS, "Q2", ("payday loan", [], ["Q20", "Q1"]))   # straight, and by way of Q20
    monkeypatch.setitem(FACTS, "Q10", ("lending", [], ["Q1"]))             # a circle
    data = {d["entity"]: d for d in (await dig(tmp_path, wikidata=True))["data"]}
    assert [f["id"] for f in data["Payday_loan"]["kind_of_seed"]] == ["Q1"]


async def test_the_subject_is_the_main_topic_and_the_page_of_the_same_name(tmp_path, monkeypatch):
    monkeypatch.setitem(PAGES, "Loans", ("Q77", None))   # "potato": one item as food, one as plant
    monkeypatch.setitem(FACTS, "Q5000", ("ratio", [], ["Q77"]))
    data = {d["entity"]: d for d in (await dig(tmp_path, wikidata=True))["data"]}
    assert data["Payday_loan"]["kind_of_seed"][-1]["id"] == "Q1"           # the category's main topic
    assert data["Loan-to-value_ratio"]["kind_of_seed"][-1]["id"] == "Q77"  # the page "Loans" leads to
    assert data["Payday_loan"]["description"] == "short term loan"


async def test_each_seed_is_judged_on_its_own(tmp_path):
    store = cached_loans(tmp_path)
    store.ensure_node("Category:Lenders", "test")
    store.ensure_edge("Category:Lenders", "Rapid_Finance")
    store.mark_structure_hydrated("Category:Lenders")
    body = await dig(tmp_path, store=store, wikidata=True, categories=[LOANS, "Category:Lenders"])
    assert {d["seed_category"] for d in body["left_out"] if d["entity"] == "Rapid_Finance"} == {LOANS}
    assert {d["seed_category"] for d in body["data"] if d["entity"] == "Rapid_Finance"} == {"Category:Lenders"}
