"""
Offline checks of the /dig and /export document shape: one document per
(entity, seed category) with its synonyms grouped under surface_text.
"""
import json

from concept_digger.dig import build_documents
from concept_digger.export import collect_from_cache, write_exports
from concept_digger.graph_store import GraphStore
from concept_digger.graph_data import build_graph_data
from concept_digger.category import wikipedia_entity_url

SEED = "Category:Food_ingredients"


def _store(tmp_path) -> GraphStore:
    store = GraphStore(str(tmp_path / "graph_cache.json"))
    for uri in (SEED, "Category:Spices", "Ben_oil", "Turmeric"):
        store.ensure_node(uri, "rdfs:label")
    store.ensure_edge(SEED, "Category:Spices")
    store.ensure_edge(SEED, "Ben_oil")
    store.ensure_edge("Category:Spices", "Turmeric")
    store.add_synonyms("Ben_oil", [("behen oil", "redirect"), ("oil of ben", "redirect")])
    return store


def test_documents_group_surface_text_per_entity(tmp_path):
    docs = collect_from_cache(_store(tmp_path), SEED, 0, return_categories=True, return_pages=True)
    by_entity = {d["entity"]: d for d in docs}

    assert set(by_entity) == {"Category:Spices", "Ben_oil"}
    assert by_entity["Ben_oil"] == {
        "entity_url": wikipedia_entity_url("Ben_oil"),
        "entity": "Ben_oil",
        "surface_text": [
            {"text": "ben oil", "how_this_record": "rdfs:label"},
            {"text": "behen oil", "how_this_record": "redirect"},
            {"text": "oil of ben", "how_this_record": "redirect"},
        ],
        "seed_category": SEED,
    }


def test_entities_without_synonyms_are_omitted(tmp_path):
    store = _store(tmp_path)
    store.graph.nodes["Ben_oil"]["synonyms"] = []
    docs = collect_from_cache(store, SEED, 0, return_categories=False, return_pages=True)
    assert docs == []


def test_export_file_holds_the_documents(tmp_path):
    store = _store(tmp_path)
    docs = collect_from_cache(store, SEED, 1, return_categories=True, return_pages=True)
    [path] = write_exports(store, [SEED], docs)
    with open(path, encoding="utf-8") as f:
        written = json.load(f)
    assert sorted(d["entity"] for d in written) == ["Ben_oil", "Category:Spices", "Turmeric"]
    assert written == docs


def test_graph_nodes_include_wikipedia_entity_url(tmp_path):
    data = build_graph_data(_store(tmp_path), SEED, 1)
    by_id = {node["id"]: node for node in data["nodes"]}
    assert by_id["Ben_oil"]["entity_url"] == wikipedia_entity_url("Ben_oil")
    assert by_id["Category:Spices"]["entity_url"] == wikipedia_entity_url("Category:Spices")
    assert by_id[SEED]["entity_url"] == wikipedia_entity_url("Category:Food_ingredients")
    assert by_id["Ben_oil"]["synonyms"][0] == {"text": "ben oil", "how_this_record": "rdfs:label"}


def test_a_graph_saved_with_pairs_can_still_be_read(tmp_path):
    saved = tmp_path / "graph_cache.json"
    saved.write_text(json.dumps({"nodes": {"Ben_oil": {"synonyms": [["ben oil", "rdfs:label"]]}}, "edges": []}))
    [document] = build_documents(GraphStore(str(saved)), [("Ben_oil", SEED)])
    assert document["surface_text"] == [{"text": "ben oil", "how_this_record": "rdfs:label"}]
