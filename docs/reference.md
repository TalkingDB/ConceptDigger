# ConceptDigger: full reference

[Back to the README](../README.md)

Everything that was on the front page before it was shortened, unchanged apart from links, so nothing is lost.

A [REST](https://developer.mozilla.org/en-US/docs/Glossary/REST) service that digs a DBpedia category tree and returns every category and
article under it, together with the surface-text synonyms for each one. The
output is used as training data for Named Entity Recognition ([NER](https://en.wikipedia.org/wiki/Named-entity_recognition)) models.

ConceptDigger replaces a 2015 Python 2 raw-socket service. Instead of loading
huge DBpedia dump files into RAM at startup, it queries a live SPARQL endpoint
on demand and caches what it learns.



| Start here | Go deeper |
| :--- | :--- |
| [How it works](#how-it-works) | [API](#api) and [configuration](#configuration) |
| [Running it](#running-it) | [Using it as a library](#using-it-as-a-library) |
| [Concepts in plain words](concepts.md): categories, DBpedia, SPARQL, surface texts, the cache | [All docs](README.md) |
| [What ConceptDigger is not](#what-conceptdigger-is-not) | [Troubleshooting](troubleshooting.md) |
| [Known limitations](#known-limitations) | [Related repositories](#related-repositories) |

Two terms used throughout: **[DBpedia](https://www.dbpedia.org/about/)** is a machine readable copy of Wikipedia's facts, queried here with **[SPARQL](https://www.w3.org/TR/sparql11-query/)**, the query language for that kind of linked data. A **surface text** is one way a person might write a name; the synonyms this service returns are surface texts.

## How it works

1. **Normalize** - every category you send (DBpedia URL, Wikipedia URL, or a
   `Category:` name) is turned into a graph key such as
   `Category:Food_ingredients`. Unsafe characters are rejected.
2. **Check** - one SPARQL `ASK` confirms the category exists. Unknown seeds
   return `404`.
3. **Hydrate structure** - for any category not seen before, two SPARQL calls
   fetch its sub-categories (`skos:broader`) and member articles
   (`dct:subject`). The result is stored in an in-memory graph.
4. **Walk** - the cached graph is traversed down to `max_depth`, collecting
   categories and/or pages according to the flags in the request.
5. **Hydrate synonyms** - for every collected node, four SPARQL calls fetch
   labels (`rdfs:label`), alternate names (`dbo:alias`, `dbp:name`,
   `dbp:alternateName`, `foaf:name`), redirects and disambiguations.
6. **Respond** - one document per node, with its synonyms grouped together.

The graph is saved to a JSON file after each hydration step, so a repeat dig
over the same categories needs no SPARQL calls at all, and the cache survives
restarts.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/how-a-dig-runs-dark.svg">
  <img alt="A seed category is normalised and checked with one SPARQL ASK. Unknown seeds return 404. New categories are hydrated with sub categories and member articles, the cached graph is walked to max depth, synonyms are hydrated for every collected node, and one document per node is returned. The graph is saved to a JSON cache after hydration." src="images/how-a-dig-runs.svg">
</picture>

<sub>Diagram source: [how-a-dig-runs.mmd](diagrams/how-a-dig-runs.mmd). Edit it and re-render with the steps in [docs/diagrams](diagrams/README.md).</sub>

In words: the seed is checked, its part of the category graph is fetched once and cached, the cache is walked to the requested depth, and each node comes back with every synonym DBpedia knows for it.

### Depth

`max_depth: 0` returns only the direct children of the seed. Each extra level
descends one more level of sub-categories. The traversal always descends into
sub-categories, even when `return_categories` is `false`, because pages can
live deeper down.

### Graph model

- Nodes are DBpedia local names (`Category:Birds`, `Chicken`).
- Edges point parent -> child (broader category -> narrower category or article).
- Each node carries its synonym list plus two flags, `structure_hydrated` and
  `synonyms_hydrated`. A node is only flagged once all of its lookups
  completed, so partially fetched nodes are retried on a later dig.

## API

Base path: `/api/v1`. Interactive docs: `http://localhost:5007/docs`.

### `POST /api/v1/dig`

```json
{
  "categories": ["http://dbpedia.org/resource/Category:Food_ingredients"],
  "max_depth": 1,
  "return_categories": true,
  "return_pages": true,
  "export": false
}
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `categories` | list of strings | required | At least one. DBpedia URL, Wikipedia URL or `Category:` name |
| `max_depth` | int >= 0 | `1` | Must not exceed `MAX_DEPTH_HARD_CAP`, otherwise `400` |
| `return_categories` | bool | `true` | Include sub-categories in the output |
| `return_pages` | bool | `true` | Include member articles in the output |
| `export` | bool | `false` | If true, also write JSON files under `data/exports/` |
| `wikidata` | bool | `false` | If true, say what each page is, from [Wikidata](https://www.wikidata.org/wiki/Wikidata:Introduction). See below |

`max_depth`, `return_categories` and `return_pages` apply to every category in
the request.

Accepted category formats:

- `http://dbpedia.org/resource/Category:Food_ingredients`
- `https://en.wikipedia.org/wiki/Category:Food_ingredients`
- `Category:Food_ingredients` or `Category:Food ingredients`

Response: a JSON object. `data` holds one document per (entity, seed category), with
all of the entity's synonyms grouped under `surface_text`. This is the shape
loaded into [Elasticsearch](https://en.wikipedia.org/wiki/Elasticsearch) (abridged, illustrative):

```json
{
  "data": [
    {
      "entity_url": "https://en.wikipedia.org/wiki/Ben_oil",
      "entity": "Ben_oil",
      "surface_text": [
        { "text": "ben oil", "how_this_record": "rdfs:label" },
        { "text": "behen oil", "how_this_record": "redirect" },
        { "text": "oil of ben", "how_this_record": "redirect" }
      ],
      "seed_category": "Category:Food_ingredients"
    }
  ],
  "status": "complete",
  "failed_requests": 0,
  "error": null
}
```

| Field | Meaning |
|---|---|
| `entity_url` | Wikipedia URL for the node, e.g. `https://en.wikipedia.org/wiki/Ben_oil` |
| `entity` | The node's local name (`Ben_oil`, `Category:Spices`) |
| `surface_text[].text` | A lowercase synonym for that node, unique within the document |
| `surface_text[].how_this_record` | Where the synonym came from: `rdfs:label`, `alt_name`, `redirect` or `disambiguation` |
| `seed_category` | The category you dug that led to this node |

`data` is not ordered. A node reachable from several seeds appears once per
seed. Nodes without any synonym are left out. The same documents are written to
`data/exports/<Seed>_<timestamp>_<id>.json`, one file per seed; `POST /api/v1/export`
writes that file from the cache alone.

With `"wikidata": true` each document also carries:

| Field | Meaning |
|---|---|
| `wikidata_id`, `description` | The page's Wikidata id and its short description on Wikipedia |
| `is_a[]` | What Wikidata says the page is: "`item_id` is an `instance_of` or a `subclass_of` `id`", each with a `source_url`. `null` means not read: a category, or Wikipedia or Wikidata was down. Empty means no usable fact: Wikidata says nothing, the page is a redirect, or the only facts are about Wikipedia itself |
| `kind_of_seed[]` | The chain of facts, up to six long, from the page to the seed's subject. Each fact is about its own `item_id`, and only the first is about the page. Empty when the page is the subject itself, `null` when there is no chain |
| `parents[]` | The categories of this dig the page is filed under, from DBpedia. This never means "is a" |

Single named things (a person, a company, a law, a film) are then not in `data`. The response lists
them in `left_out`, each with its `kind` and the `is_a` facts the kind comes from. The kinds are person,
organisation, brand, creative work, publication, place, building, event, law, legal case, fictional
thing and astronomical object. A kind that makes up a quarter or more of the seed's own pages stays, so
`Category:Volcanoes_of_Iceland` keeps its volcanoes. A seed with four pages of its own or fewer leaves
nothing out, because they do not say what it is about.

The split is as good as Wikidata: `Industrial_loan_company` is a type of lender, but Wikidata calls it
an organisation, so look through `left_out` before you drop it. The export file holds `data` only.

When Wikipedia or Wikidata does not answer, no more pages are left out, `status` is `incomplete` and
`error` names the seed.

Status codes:

| Code | Meaning |
|---|---|
| `200` | Success (possibly partial, see below) |
| `400` | Invalid category, unsafe characters, or `max_depth` above the cap |
| `404` | A seed category does not exist in DBpedia |
| `502` | The SPARQL endpoint was unavailable for a call that could not be skipped |


### `GET /api/v1/describe?name=Potato&subject=food`

What one name is, with facts from Wikidata that each carry a `source_url`. The subject decides which
potato is meant, the one we eat or the plant, and `chosen_because` holds the facts that say so.

| Field | Meaning |
|---|---|
| `wikidata_id`, `label`, `description`, `source_url` | The thing that is meant |
| `chosen_because[]` | What connects it to the subject: "is a" facts, a line on Wikipedia's page of the meanings of the name (`described_as`), or the Wikipedia page of this name (`page_of_this_name`) |
| `is_a[]` | What Wikidata says it is |
| `also_says[]` | Its parts and uses (`has_part`, `has_use`). Shown, never proposed as facts |
| `how_it_is_obtained[]` | How it is made (`fabrication_method`) |
| `not_stated[]` | The fields above for which Wikidata states nothing in the properties read: P31 and P279, P527 and P366, P2079 |

| Code | Meaning |
|---|---|
| `404` | No source connects the name to the subject within six "is a" steps. `detail.candidates` lists the things with this name |
| `409` | More than one thing fits. `detail.candidates` lists them; give a narrower subject |
| `502` | Wikidata or Wikipedia did not answer. This is not the same as "not stated" |

A name can carry a note, as in `Mercury (planet)` or `Mercury_(planet)`: then it is the thing that page
is about, or `404`. It never picks by similarity. Some things that are true on Wikidata are never what
is meant (a town is a corporation there); `NOT_BY_WAY_OF` in `describe.py` lists them by hand.

The first answer takes 10 to 50 seconds, because the classes above the name are read one level at a
time; they stay in memory for the next one.

### `POST /api/v1/export`

Writes cached `/dig`-format records to `data/exports/` for one category. No SPARQL.
After each write, older files are pruned so at most `EXPORT_MAX_FILES` remain.

```json
{ "category": "Category:Food_ingredients", "max_depth": 2 }
```

Returns `{ "files": ["data/exports/Food_ingredients_<timestamp>_<id>.json"] }`.
`404` if the category is not in the cache yet.


### `POST /api/v1/hydrate-category`

Pre-warms the structure (sub-categories and articles) of a category without
returning anything.

```json
{ "category": "Category:Birds", "max_depth": 2 }
```

Returns `category`, `max_depth`, `new_nodes`, `new_edges`
and `sparql_calls_used`.

### `POST /api/v1/hydrate-synonyms`

Pre-warms the synonyms of one category or article.

```json
{ "entity": "Category:Birds" }
```

Returns `entity`, `synonyms_added` and `sparql_calls_used`.

### `POST /api/v1/hydrate-abstracts`

Fetches the abstract (the Wikipedia intro text) of the pages already cached
under a category, at most `limit` pages per call. Use it to backfill a cache
built before abstracts existed: **repeat the call until `remaining` is 0**.
`/dig` also fetches abstracts for the pages it returns, up to the same limit.

```json
{ "root": "Category:Food_ingredients", "depth": 6, "refresh": false, "limit": 1000 }
```

Only reads the cached graph and never calls SPARQL; returns 404 if `root` is
not cached, and 409 while another call for the same `root` is running. Pages
that already have an abstract are skipped unless `refresh` is true; a refresh
skips pages fetched today, so repeated refresh calls also reach `remaining: 0`. Returns
`requested`, `with_abstract`, `without_abstract`, `failed`, `remaining`,
`stopped` and `wikipedia_calls_used`. The first batch Wikipedia fails on stops
the call (`stopped: "wikipedia_unavailable"`): that batch is `failed` and the
rest `remaining`, and calling again fetches only those.

Abstracts come from Wikipedia, not DBpedia: public DBpedia no longer serves
`rdfs:comment` / `dbo:abstract`. One call covers up to 20 pages. Disambiguation
pages, missing pages and category nodes get no abstract.

### `GET /api/v1/graph?root=Category:Birds&depth=6`

A self-contained HTML tree viewer for the cached graph (search, zoom, pan,
expand/collapse, synonym tooltips).

### `GET /api/v1/graph/data?root=Category:Birds&depth=6`

The same data as JSON: `{ root, depth, nodes[], edges[] }`. Used by the
knowledge-source-api gateway.

Each node has `id`, `entity_url`, `type`, `synonyms`, the hydration flags, and:

| Field | Meaning |
|---|---|
| `abstract` | The page's Wikipedia intro text, or `null` (no article text, a disambiguation page, a category, or not fetched yet). Raw and unreviewed: do not show it to end users as-is |
| `abstract_fetched_at` | Date the abstract was fetched (`YYYY-MM-DD`), or `null` |
| `abstract_hydrated` | `true` once Wikipedia was asked. Tells "has no abstract" (`true`) from "not fetched yet" (`false`) |

Both graph endpoints only read the cache. They never call SPARQL. If the root
has not been hydrated yet, the result is empty with a note; run
`/hydrate-category` or `/dig` first. `depth` is capped at
`MAX_DEPTH_HARD_CAP + 1`.

### `GET /api/v1/health`

```json
{ "status": "ok", "graph_nodes": 1234, "graph_edges": 1500 }
```

## Configuration

All settings are environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `SPARQL_ENDPOINT` | `https://dbpedia.org/sparql` | Endpoint for all queries. Point it at a self-hosted Virtuoso instance if you have one |
| `MAX_DEPTH_HARD_CAP` | `6` | Highest `max_depth` a request may use |
| `SPARQL_TIMEOUT_SECONDS` | `20` | Read timeout per SPARQL call |
| `SPARQL_MIN_INTERVAL_SECONDS` | `0.5` | Minimum gap between outgoing calls, shared by the whole process |
| `SPARQL_MAX_RETRIES` | `3` | Retries on 429/502/503/504. Timeouts get one retry |
| `WIKIPEDIA_API_URL` | `https://en.wikipedia.org/w/api.php` | MediaWiki API used for page abstracts |
| `WIKIPEDIA_USER_AGENT` | `ConceptDigger/2.0 (https://github.com/TalkingDB/ConceptDigger)` | Must include contact details (a URL is enough); Wikipedia answers 403 without them |
| `WIKIPEDIA_TIMEOUT_SECONDS` | `20` | Read timeout per Wikipedia call |
| `WIKIPEDIA_MIN_INTERVAL_SECONDS` | `0.2` | Minimum gap between Wikipedia calls |
| `WIKIPEDIA_MAX_RETRIES` | `3` | Retries on timeouts, 429/502/503/504 and API rate-limit errors. This and the three settings above also apply to Wikidata |
| `ABSTRACTS_PER_REQUEST` | `1000` | Most pages one `/dig` or `/hydrate-abstracts` call fetches abstracts for (50 Wikipedia calls), so a request stays inside gateway timeouts |
| `CACHE_FILE_PATH` | `data/graph_cache.json` | Where the graph cache is saved |
| `PERSIST_INTERVAL_SECONDS` | `30` | Minimum gap between cache writes while hydrating; a dig or hydrate request always writes once at its end. `0` writes after every hydration (slow on deep digs: each write re-serialises the whole graph) |
| `EXPORT_MAX_FILES` | `50` | Newest export JSON files to keep under `data/exports/`; `0` disables pruning |
| `PORT` | `5007` | Host port used by `start.sh` (the container always listens on 5007) |

## Running it

With [Docker](https://docs.docker.com/get-started/docker-overview/):

```bash
./start.sh
```

This builds the image, starts the container `concept-digger` on port 5007 and
mounts `./data` so the cache survives restarts. Check it with:

```bash
curl http://localhost:5007/api/v1/health
```

For development with live reload (mounts `./concept_digger` and `./data`):

```bash
docker compose up --build
```

Without Docker (Python 3.12):

```bash
pip install -r requirements.txt     # this package (editable) with the server extra
uvicorn concept_digger.main:app --host 0.0.0.0 --port 5007
```

Try a dig:

```bash
curl -X POST http://localhost:5007/api/v1/dig \
  -H "Content-Type: application/json" \
  -d '{"categories": ["Category:Food_ingredients"], "max_depth": 1}'
```

The first dig on a category is slow, because calls are throttled to about two
per second to stay under DBpedia's rate limits. Later digs on the same category
are served from the cache.

## Reliability and safety

- **Throttling and retries** - calls are spaced out and retried with backoff on
  429/502/503/504 (honouring `Retry-After`, capped at 30 s).
- **Call counting** - each request logs how many SPARQL calls it made. `MAX_DEPTH_HARD_CAP` is the only bound on a dig.
- **Skip-and-continue** - if a single lookup keeps failing, it is skipped, the
  node stays un-hydrated so it is retried next time, and the dig continues.
- **De-duplicated hydration** - concurrent requests for the same node share one
  set of SPARQL calls.
- **Safe writes** - graph updates are lock-guarded and the cache file is
  written via a temp file and rename.
- **Input validation** - category names that could alter a SPARQL query are
  rejected before any query is built.

## Using it as a library

The code is an installable Python package, `concept_digger` (distribution `concept-digger`,
`pyproject.toml`), so another service can dig in its own process instead of calling this API.
Install it from a commit:

```bash
pip install "concept-digger @ https://github.com/TalkingDB/ConceptDigger/archive/<commit>.tar.gz"
```

```python
from concept_digger.dig import run_dig
from concept_digger.graph_store import GraphStore
from concept_digger.hydration import HydrationService, SparqlBudget
from concept_digger.graph_data import build_graph_data     # the /graph/data payload
```

Settings are read from the environment when `concept_digger.config` is first imported, as for
the service. The library needs only `fastapi`, `httpx` and `networkx`; the `server` extra adds
`uvicorn`. ConceptDigger is [AGPL-3.0](https://www.gnu.org/licenses/agpl-3.0.html): a service that links it is covered by the licence too.

## Project structure

```
concept_digger/
  main.py            FastAPI app and startup wiring
  config.py          Environment-driven settings
  category.py        Input normalization and validation
  describe.py        What one name is, for one subject, for /describe
  dig.py             Traversal and output building for /dig
  export.py          JSON file export and cache-only traversal for /export
  hydration.py       SPARQL call counter and hydration of structure, synonyms and abstracts
  sparql_client.py   Async SPARQL client with throttling and retries
  wikipedia_client.py  Async client for Wikipedia and Wikidata
  wikidata_facts.py  What each page is, from Wikidata, for /dig with `wikidata`
  graph_store.py     In-memory graph, JSON cache, de-duplication
  utils.py           Label conversion and name safety checks
  routers/           dig, describe, hydrate, graph, graph_data, health
tests/               unit + functional API tests, fixtures, golden files
Dockerfile
docker-compose.yml
start.sh
```

## Tests

Functional tests talk to the [FastAPI](https://fastapi.tiangolo.com/) app with a mocked SPARQL client and
fixtures in `tests/test_data/`. They never call live DBpedia.

```bash
pip install -r requirements-dev.txt
pytest tests/
```

Run artifacts (JUnit XML, HTML report, JSON summary) are written to
`tests/records/`. Expected `/dig` and `/graph/data` payloads are stored in
`tests/test_data/golden/`.

The live tests (`tests/test_live_*.py`, marker `live`) query the public DBpedia
endpoint; run only the offline ones with `pytest tests/ -m "not live"`.

[GitHub Actions](https://docs.github.com/en/actions) runs the offline tests on every pull request, and the whole suite
(live tests included) on every push to `main`/`master` and when started by hand
(Actions tab, "Run workflow"). Pull requests skip the live tests because a slow
or unreachable DBpedia would otherwise fail them for reasons unrelated to the
change. Mark the `pytest` check as required in branch protection.

## Differences from the legacy service

| Legacy | Now |
|---|---|
| Python 2, raw TCP socket | Python 3.12, HTTP API (FastAPI) |
| Request: `[["Category:Birds", 3, 1, 1], ...]` with a per-category depth and flags | Request: JSON object with `categories`, `max_depth`, `return_categories`, `return_pages` shared by all categories |
| Response: concatenated JSON strings | Response: a JSON array |
| `seed_category` was the matched node itself (a bug) | `seed_category` is the category that was actually dug |
| Depth silently clamped | Depth above the cap returns `400` |
| Bulk `.nt` dump files held in RAM, pickled to disk | Live SPARQL with a JSON cache |
| `insert-nodes`, `assign-synonym-from-*` | `/hydrate-category`, `/hydrate-synonyms` |
| One global result list shared by all requests | Per-request state |
| Bold-keyword mining from Wikipedia dumps | Removed (still in git history) |

Clients that used the old socket protocol, such as the Training Portal, must be
updated to the new request and response format.

## Known limitations

- The cache never expires, so DBpedia changes are not picked up automatically.
  Delete the cache file to rebuild it.
- Runs as a single worker. Several workers would each keep their own graph; a
  shared store such as [Redis](https://en.wikipedia.org/wiki/Redis) would be needed to scale out.
- If lookups are skipped after repeated failures, the response is not flagged
  as incomplete.
- The public DBpedia endpoint can be slow or rate-limited; a self-hosted
  endpoint is recommended for heavy use.
- No authentication.

## What ConceptDigger is not

- **Not a synonym judge.** It returns every name DBpedia records, including redirects that are spelling variants or loosely related titles. Review before training them into a matcher.
- **Not a full Wikipedia mirror.** It fetches only the part of the category graph you dig, and keeps it in one JSON cache.
- **Not multi worker.** One process holds the graph; scaling out needs a shared store.
- **Not secured.** There is no authentication; keep it behind a gateway.

## Related repositories

| Repository | Relationship |
| :--- | :--- |
| [package-named-entity-linker](https://github.com/TalkingDB/package-named-entity-linker) | Where harvested synonyms can be trained as surface texts |
| [package-parse-tree](https://github.com/TalkingDB/package-parse-tree) | [Ontology](https://en.wikipedia.org/wiki/Ontology_(information_science)) nodes carry `alternate_names` that become surface texts |
| [Training-Portal](https://github.com/TalkingDB/Training-Portal) | The 2016 client of the old socket protocol |

## Further reading

- [DBpedia SPARQL endpoint](https://www.dbpedia.org/resources/sparql/)
- [SKOS reference](https://www.w3.org/TR/skos-reference/), for `skos:broader`
- [Wikipedia: redirects](https://en.wikipedia.org/wiki/Wikipedia:Redirect)
- [MediaWiki Action API](https://www.mediawiki.org/wiki/API:Main_page)
