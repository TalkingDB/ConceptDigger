"""
The /dig relevance filter (concept_digger/relevance.py).

The first group runs the scoring logic on a fake model with hand-made vectors. The second loads
the real benchmarked model (downloaded from Hugging Face on first use, then cached) and checks
it on clear-cut cases taken from the gpt-4.1 labels used to choose it, and that a /dig prunes
an off-topic subtree end to end.
"""
from __future__ import annotations

import copy

import httpx
import numpy as np
import pytest
from httpx import ASGITransport
from starlette.datastructures import State

from concept_digger import relevance as rel
from concept_digger.dig import run_dig
from concept_digger.export import collect_from_cache
from concept_digger.graph_data import build_graph_data
from concept_digger.graph_store import GraphStore
from concept_digger.hydration import HydrationService, SparqlBudget
from concept_digger.main import app


# --------------------------------------------------------------------------- fake model


class FakeModel:
    """Encodes a text to the vector registered for its first word (unit length)."""

    def __init__(self, vectors):
        self.vectors = {k: np.asarray(v, dtype=np.float32) for k, v in vectors.items()}
        self.calls = 0

    def encode(self, texts, **_):
        self.calls += 1
        out = []
        for t in texts:
            v = self.vectors[t.split()[0].rstrip(".")]
            out.append(v / np.linalg.norm(v))
        return np.vstack(out)


def fake_filter(threshold=0.5):
    return rel.RelevanceFilter(
        model=FakeModel({
            "Food": [1, 0, 0], "Spices": [1, 0.2, 0], "Salt": [0.9, 0.3, 0],
            "Tomato": [0.2, 1, 0], "Television": [0, 0, 1],
        }),
        threshold=threshold,
    )


async def test_anchor_comes_from_the_seed_title_and_its_first_children():
    seed = fake_filter().for_seed("Category:Food")
    kept = await seed.keep({"Category:Spices": None, "Salt": None})
    assert kept == {"Category:Spices", "Salt"}
    expected = rel._unit(rel._unit(np.array([1, 0, 0.0])) + rel._unit(
        np.mean([rel._unit(np.array([1, 0.2, 0])), rel._unit(np.array([0.9, 0.3, 0]))], axis=0)))
    assert np.allclose(seed.anchor, expected, atol=1e-6)


async def test_nodes_below_the_threshold_are_dropped():
    seed = fake_filter().for_seed("Category:Food")
    await seed.keep({"Category:Spices": None, "Salt": None})
    kept = await seed.keep({"Tomato_shortage": None, "Television_show": None, "Salt": None})
    assert kept == {"Salt"}
    assert seed.dropped == 2
    assert seed.scores["Television_show"] < rel.THRESHOLD


async def test_a_node_is_scored_once_per_seed_and_encoded_once_per_process():
    filt = fake_filter()
    seed = filt.for_seed("Category:Food")
    await seed.keep({"Salt": None})
    calls = filt.model.calls
    await seed.keep({"Salt": None})
    await filt.for_seed("Category:Food").keep({"Salt": None})
    assert filt.model.calls == calls  # every text (seed title included) came from the cache


def test_node_text_reads_pages_with_their_abstract_and_categories_by_title():
    assert rel.node_text("Black_pepper", "Black pepper is a flowering vine.") == \
        "Black pepper. Black pepper is a flowering vine."
    assert rel.node_text("Category:Spices", "ignored") == "Spices"
    assert rel.node_text("Salt") == "Salt"
    assert len(rel.node_text("X", "a" * 1000)) == len("X. ") + rel.ABSTRACT_CHARS


def test_the_model_and_threshold_are_fixed_in_code():
    # Chosen together by benchmark (docs/relevance-filter.md); not read from the environment.
    assert rel.MODEL_NAME == "BAAI/bge-base-en-v1.5"
    assert rel.MODEL_REVISION
    assert 0 < rel.THRESHOLD < 1


# --------------------------------------------------------------------------- real model


@pytest.fixture(scope="module")
def real_filter():
    return rel.default_filter()


NOBLE_GASES_CHILDREN = {
    "Helium": "Helium is a chemical element; it has symbol He and atomic number 2. It is a colorless, "
              "odorless, non-toxic, inert, monatomic gas and the first in the noble gas group.",
    "Neon": "Neon is a chemical element; it has symbol Ne and atomic number 10. It is the second "
            "noble gas in the periodic table.",
    "Argon": "Argon is a chemical element; it has symbol Ar and atomic number 18. It is in group 18 "
             "of the periodic table and is a noble gas.",
    "Category:Xenon": None,
    "Category:Krypton": None,
}


async def test_real_model_keeps_the_seeds_direct_children_and_drops_clear_drift(real_filter):
    seed = real_filter.for_seed("Category:Noble_gases")
    # direct children are always kept, even "Krypton" (also Superman's planet) with no abstract
    assert await seed.keep(NOBLE_GASES_CHILDREN) == set(NOBLE_GASES_CHILDREN)
    kept = await seed.keep({
        "Radon": "Radon is a chemical element; it has symbol Rn and atomic number 86. It is a "
                 "radioactive noble gas.",
        "Liquid_helium": None,
        "Shinji_Ikari": None,
        "Kal-El": None,
        "Category:Argentine_footballers": None,
    })
    assert kept == {"Radon", "Liquid_helium"}


async def test_real_model_on_food_ingredients_drift(real_filter):
    # Off-topic nodes from the gpt-4.1-labelled Food_ingredients dig. The filter is tuned to
    # keep >= 90% of relevant nodes, so it only drops clear drift like these; lookalikes such
    # as "Category:Salt_researchers" still pass (see docs/relevance-filter.md).
    seed = real_filter.for_seed("Category:Food_ingredients")
    await seed.keep({
        "Category:Condiments": None, "Category:Cooking_oils": None, "Category:Edible_fruits": None,
        "Category:Leavening_agents": None, "Category:Sauces": None, "Category:Food_additives": None,
    })
    kept = await seed.keep({
        "Baking_powder": "Baking powder is a dry chemical leavening agent, a mixture of a carbonate "
                         "or bicarbonate and a weak acid, used for increasing the volume of batters.",
        "Olive_oil": "Olive oil is a liquid fat obtained by pressing whole olives and is commonly "
                     "used in cooking.",
        "The_High_Fructose_Adventures_of_Annoying_Orange": "The High Fructose Adventures of "
            "Annoying Orange is an American animated television series based on a web series.",
        "Picklesburgh": "Picklesburgh is an annual pickle-themed festival held in Pittsburgh, "
                        "Pennsylvania.",
    })
    assert kept == {"Baking_powder", "Olive_oil"}


class TreeSparql:
    """Offline SPARQL stand-in serving a fixed category tree."""

    TREE = {
        "Category:Noble_gases": (["Category:Helium", "Category:Krypton"], ["Argon", "Xenon"]),
        "Category:Helium": ([], ["Helium", "Liquid_helium"]),
        # a clearly unrelated subcategory two levels down, standing in for a drifting subtree
        "Category:Krypton": (["Category:Argentine_footballers"], ["Krypton", "Kal-El"]),
        "Category:Argentine_footballers": ([], ["Lionel_Messi", "Diego_Maradona"]),
    }

    async def ask_category_exists(self, client, name):
        return name in self.TREE

    async def fetch_subcategories(self, client, name):
        return self.TREE.get(name, ([], []))[0]

    async def fetch_member_articles(self, client, name):
        return self.TREE.get(name, ([], []))[1]

    async def fetch_labels(self, client, name):
        return [name.replace("Category:", "").replace("_", " ")]

    async def fetch_alt_names(self, client, name):
        return []

    async def fetch_redirect_sources(self, client, name):
        return []

    async def fetch_disambiguation_sources(self, client, name):
        return []


async def test_dig_does_not_return_or_traverse_an_off_topic_subtree(tmp_path, real_filter):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    sparql = TreeSparql()
    async with httpx.AsyncClient() as http_client:
        local_app = copy.copy(app)
        local_app.state = State()
        local_app.state.store = store
        local_app.state.hydration = HydrationService(store, sparql, http_client)
        local_app.state.relevance = real_filter
        local_app.state.http_client = http_client
        async with httpx.AsyncClient(transport=ASGITransport(app=local_app), base_url="http://t") as c:
            resp = await c.post("/api/v1/dig", json={"categories": ["Category:Noble_gases"], "max_depth": 2})
    assert resp.status_code == 200
    entities = {d["entity"] for d in resp.json()["data"]}
    assert {"Argon", "Xenon", "Category:Helium", "Category:Krypton", "Helium", "Liquid_helium",
            "Krypton"} <= entities
    assert not entities & {"Kal-El", "Category:Argentine_footballers", "Lionel_Messi", "Diego_Maradona"}
    # pruned, not just hidden: the off-topic category was never expanded
    assert not store.is_structure_hydrated("Category:Argentine_footballers")
    assert not store.has_node("Lionel_Messi")
    # nothing is deleted: it is marked off-topic for this seed only, and the graph view of this
    # seed hides it, while another root still shows it
    assert store.is_off_topic("Category:Argentine_footballers", "Category:Noble_gases")
    assert not store.is_off_topic("Category:Argentine_footballers", "Category:Krypton")
    assert "Category:Argentine_footballers" not in _graph_ids(store, "Category:Noble_gases")
    assert "Krypton" in _graph_ids(store, "Category:Noble_gases")
    assert "Category:Argentine_footballers" in _graph_ids(store, "Category:Krypton")
    # Kal-El was dropped on its title alone (no Wikipedia client here), so it is left unmarked
    assert store.has_node("Kal-El") and not store.is_off_topic("Kal-El", "Category:Noble_gases")


def _graph_ids(store, root):
    return {n["id"] for n in build_graph_data(store, root, 3)["nodes"]}


async def test_export_filters_a_cache_written_before_the_filter(tmp_path, real_filter):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    for parent, (subcats, pages) in TreeSparql.TREE.items():
        store.ensure_node(parent, "rdfs:label")
        for child in subcats + pages:
            store.ensure_node(child, "rdfs:label")
            store.ensure_edge(parent, child)
    docs = await collect_from_cache(
        store, "Category:Noble_gases", 2, return_categories=True, return_pages=True,
        relevance=real_filter,
    )
    entities = {d["entity"] for d in docs}
    assert {"Argon", "Category:Krypton", "Liquid_helium"} <= entities
    assert not entities & {"Kal-El", "Category:Argentine_footballers", "Lionel_Messi"}


# --------------------------------------------------------------------------- cache removal


class DropListSeed:
    def __init__(self, drop):
        self.drop = drop
        self.decided = {}
        self.calls = []  # the nodes passed to each keep() call

    @property
    def dropped(self):
        return sum(not kept for kept in self.decided.values())

    async def keep(self, nodes):
        self.calls.append(list(nodes))
        self.decided.update({u: u not in self.drop for u in nodes})
        return {u for u in nodes if u not in self.drop}


class DropListRelevance:
    """Drops the listed nodes for each seed."""

    def __init__(self, drops):
        self.drops = drops
        self.seeds = []

    def for_seed(self, seed):
        self.seeds.append(DropListSeed(self.drops.get(seed, set())))
        return self.seeds[-1]

    def scored(self):
        return [u for s in self.seeds for call in s.calls for u in call]


class SharedTreeSparql(TreeSparql):
    TREE = {
        "Category:Fruits": (["Category:Berries"], ["Apple", "Shared_page", "Fruit_fly"]),
        "Category:Berries": ([], ["Strawberry"]),
        "Category:Desserts": ([], ["Pie", "Shared_page", "Fruit_fly"]),
    }


class FakeWikipedia:
    async def fetch_abstracts(self, client, local_names):
        return {name: f"{name.replace('_', ' ')} is a thing." for name in local_names}


async def _dig(store, sparql, drops, items, wikipedia=None, relevance=None):
    async with httpx.AsyncClient() as http_client:
        hydration = HydrationService(store, sparql, http_client, wikipedia)
        return await run_dig(hydration, store, items, SparqlBudget(), fixed=True,
                             relevance=relevance or DropListRelevance(drops))


async def test_dig_marks_drops_per_seed_and_deletes_nothing(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    items = [("Category:Fruits", 1, 1, 1), ("Category:Desserts", 1, 1, 1)]
    result = await _dig(store, SharedTreeSparql(), {
        "Category:Fruits": {"Fruit_fly", "Category:Berries"},
        "Category:Desserts": {"Shared_page", "Fruit_fly"},
    }, items, FakeWikipedia())
    returned = {(d.entity, d.seed_category) for d in result.data}
    assert ("Shared_page", "Category:Fruits") in returned
    assert ("Shared_page", "Category:Desserts") not in returned

    # every node stays in the cache; each seed's drops are marked for that seed only
    assert all(store.has_node(u) for u in ("Fruit_fly", "Shared_page", "Category:Berries"))
    assert store.is_off_topic("Shared_page", "Category:Desserts")
    assert not store.is_off_topic("Shared_page", "Category:Fruits")
    assert store.is_off_topic("Fruit_fly", "Category:Fruits")
    assert store.is_off_topic("Fruit_fly", "Category:Desserts")
    assert _graph_ids(store, "Category:Fruits") == {"Category:Fruits", "Apple", "Shared_page"}
    assert _graph_ids(store, "Category:Desserts") == {"Category:Desserts", "Pie"}

    # a later dig of a seed re-scores its nodes and replaces that seed's marks
    await _dig(store, SharedTreeSparql(), {"Category:Desserts": {"Fruit_fly"}},
               [("Category:Desserts", 1, 1, 1)], FakeWikipedia())
    assert not store.is_off_topic("Shared_page", "Category:Desserts")
    assert store.is_off_topic("Fruit_fly", "Category:Fruits")  # other seeds' marks untouched
    assert "Shared_page" in _graph_ids(store, "Category:Desserts")


async def test_pages_dropped_without_their_abstract_are_not_marked(tmp_path):
    # no Wikipedia client: pages are scored on their title alone, as past the abstract budget or
    # during a Wikipedia outage. They are left out of the response but not marked off-topic.
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    result = await _dig(store, SharedTreeSparql(),
                        {"Category:Fruits": {"Fruit_fly", "Category:Berries"}},
                        [("Category:Fruits", 1, 1, 1)])
    assert "Fruit_fly" not in {d.entity for d in result.data}
    assert not store.is_off_topic("Fruit_fly", "Category:Fruits")
    assert store.is_off_topic("Category:Berries", "Category:Fruits")  # categories: title by design


# --------------------------------------------------------------------------- cycles and pages


class CyclicTreeSparql(TreeSparql):
    """Wikipedia's category graph is not a tree. Here "Short" is reached at depth 2 (through
    "Deep") before depth 1, "Shared" is reached through two parents, and "Sub" links back to
    the seed."""

    TREE = {
        "Category:Root": (["Category:Deep", "Category:Short"], ["Root_page"]),
        "Category:Deep": (["Category:Short", "Category:Shared"], ["Deep_page"]),
        "Category:Short": (["Category:Sub", "Category:Shared"], ["Short_page"]),
        "Category:Shared": ([], ["Shared_page"]),
        "Category:Sub": (["Category:Root"], ["Bottom"]),
    }


SEED = "Category:Root"


async def test_a_cycle_back_to_the_seed_never_scores_or_marks_the_seed(tmp_path):
    # Reproduces the review: a relevance filter that would drop the seed if asked (as the real
    # one can, at a high threshold) used to mark the seed off-topic for itself.
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    relevance = DropListRelevance({SEED: {SEED}})
    result = await _dig(store, CyclicTreeSparql(), None, [(SEED, 3, 1, 1)], relevance=relevance)
    assert SEED not in relevance.scored()
    assert SEED not in {d.entity for d in result.data}
    assert not store.is_off_topic(SEED, SEED)


async def test_each_category_is_expanded_once_unless_reached_shallower(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    relevance = DropListRelevance({})
    result = await _dig(store, CyclicTreeSparql(), None, [(SEED, 2, 1, 1)], relevance=relevance)
    calls = [call for s in relevance.seeds for call in s.calls]
    # Shared is reached through Deep and through Short, both at depth 2: expanded once
    assert sum("Shared_page" in call for call in calls) == 1
    # Short is reached at depth 2 first, where its sub-category Sub is too deep to expand; it is
    # expanded again when reached at depth 1, so Sub's page is still found
    assert sum("Short_page" in call for call in calls) == 2
    assert "Bottom" in {d.entity for d in result.data}


async def test_collect_from_cache_handles_cycles_like_dig(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    for parent, (subcats, pages) in CyclicTreeSparql.TREE.items():
        store.ensure_node(parent, "rdfs:label")
        for child in subcats + pages:
            store.ensure_node(child, "rdfs:label")
            store.ensure_edge(parent, child)
    relevance = DropListRelevance({SEED: {SEED}})
    docs = await collect_from_cache(store, SEED, 2, return_categories=True, return_pages=True,
                                    relevance=relevance)
    entities = {d["entity"] for d in docs}
    assert SEED not in relevance.scored() and SEED not in entities
    assert "Bottom" in entities
    assert sum("Shared_page" in call for call in relevance.seeds[0].calls) == 1


class RecordingWikipedia(FakeWikipedia):
    def __init__(self):
        self.requested = []

    async def fetch_abstracts(self, client, local_names):
        self.requested += list(local_names)
        return await super().fetch_abstracts(client, local_names)


async def test_pages_below_the_seed_are_not_fetched_or_scored_when_not_returned(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    wikipedia = RecordingWikipedia()
    relevance = DropListRelevance({})
    result = await _dig(store, CyclicTreeSparql(), None, [(SEED, 3, 1, 0)], wikipedia, relevance)
    # the seed's own pages are still fetched and scored: they are part of the anchor
    assert wikipedia.requested == ["Root_page"]
    assert set(relevance.scored()) & {"Deep_page", "Short_page", "Shared_page", "Bottom"} == set()
    assert {d.entity for d in result.data} == {
        "Category:Deep", "Category:Short", "Category:Shared", "Category:Sub",
    }


async def test_pages_below_the_seed_are_fetched_and_scored_when_returned(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    wikipedia = RecordingWikipedia()
    relevance = DropListRelevance({})
    await _dig(store, CyclicTreeSparql(), None, [(SEED, 3, 1, 1)], wikipedia, relevance)
    assert set(wikipedia.requested) == {"Root_page", "Deep_page", "Short_page", "Shared_page", "Bottom"}
    assert {"Deep_page", "Short_page", "Shared_page", "Bottom"} <= set(relevance.scored())


async def test_collect_from_cache_skips_unreturned_pages_below_the_seed(tmp_path):
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    for parent, (subcats, pages) in CyclicTreeSparql.TREE.items():
        store.ensure_node(parent, "rdfs:label")
        for child in subcats + pages:
            store.ensure_node(child, "rdfs:label")
            store.ensure_edge(parent, child)
    relevance = DropListRelevance({})
    await collect_from_cache(store, SEED, 3, return_categories=True, return_pages=False,
                             relevance=relevance)
    assert "Root_page" in relevance.scored()
    assert not set(relevance.scored()) & {"Deep_page", "Short_page", "Shared_page", "Bottom"}
