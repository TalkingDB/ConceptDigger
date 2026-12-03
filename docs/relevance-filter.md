# Relevance filter for `/dig`

Wikipedia category trees drift. A few levels below `Category:Food_ingredients` a dig reaches wild
plum species, tomato-shortage news events and a TV show called *The High Fructose Adventures of
Annoying Orange*. `/dig` now scores every category and page it reaches against the seed's subject
with a local sentence-transformer, and drops what scores below a fixed threshold. A dropped
category is not traversed, so its subtree is never fetched.

The code is in [`concept_digger/relevance.py`](../concept_digger/relevance.py); the traversal calls
it from [`concept_digger/dig.py`](../concept_digger/dig.py).

## How a node is scored

| Step | What happens |
|---|---|
| Model | `BAAI/bge-base-en-v1.5` (pinned revision), run locally on CPU, no query prefix |
| Node text | page: title + first 300 characters of its Wikipedia abstract; category: title |
| Subject ("anchor") | unit(seed title embedding) + unit(centroid of the seed's direct children), normalised |
| Decision | cosine(node, anchor) >= **0.57** keeps the node |
| Direct children | always kept (they also form the anchor) |

- The seed's direct children are filed there by editors on purpose and are rarely off-topic
  (5.8% irrelevant at depth 1 in the Food_ingredients eval); drift starts below them. Keeping
  them also protects ambiguous titles: `Category:Krypton` (also Superman's planet) scores 0.61.
- Abstracts are fetched before a page is scored, within the existing `ABSTRACTS_PER_REQUEST`
  budget. Past the budget, or while Wikipedia is down, pages are scored on their title alone.
- With `return_pages` off, pages below the seed's direct children are neither scored nor fetched:
  a page leads the dig nowhere, so it would only spend the abstract budget. The seed's own pages
  are still scored, as they are part of the anchor.
- The seed is never scored against itself, even when a category cycle leads back to it, and each
  category is expanded once (again only if reached at a shallower depth, which can reach further).
- The model is loaded once at startup and baked into the Docker image.
- Nothing is deleted from the graph cache, because relevance depends on the seed: a node dropped
  from a Flavors dig may belong in a Scottish_cuisine dig. A `/dig` marks the nodes it dropped as
  off-topic for its seed (`off_topic_for` on the node). `/graph` and `/graph/data` hide them, and
  anything reachable only through them, when that seed is the root; `/export` re-applies the
  filter. Each new dig of a seed re-scores its nodes and replaces that seed's marks.
- A page dropped while its abstract was never fetched (past the budget, or during a Wikipedia
  outage) was scored on its title alone, which the threshold was not tuned for. It is left out
  of that `/dig` response but not marked, so the next dig re-scores it with its abstract.

Model, threshold and scoring are constants in code, not settings. A threshold only means
something for the model and scoring it was tuned with; change them only by re-running the
benchmark below.

## How it was chosen

Labels: gpt-4.1 judged every node of 15 dug roots with
[`Eval/relevance_eval.py`](../Eval/relevance_eval.py) (titles and abstracts): relevant /
borderline / irrelevant. OpenAI was used only for labelling; the shipped filter is fully local.

- Tuning set: 14 small roots, 2,149 nodes: Bicycle_parts, Chess_openings, Cooking_oils,
  Cricket_equipment, Edible_algae, Jazz_instruments, Leavening_agents, Lemurs, Noble_gases,
  Sauces, Sorting_algorithms, Soy_products, Taste_modifiers, Volcanoes_of_Iceland.
- Held-out set: Category:Food_ingredients to depth 3, 8,625 nodes.

Each configuration was scored by simulating a dig with pruning (a dropped category hides its
subtree) and measuring, against the labels:

- relevant kept: share of the unfiltered dig's relevant nodes still returned;
- irrelevant share: irrelevant / judged nodes in the result (borderline counts as judged but is
  neither rewarded nor penalised).

Requirement: keep at least 90% of relevant nodes.

### Models compared (tuning set, best threshold per model that keeps >= 90% relevant)

Fully scored: 10 bi-encoders (all-MiniLM-L6/L12, all-mpnet-base, multi-qa-MiniLM, bge
small/base/large, e5 small/base, gte-small) and 2 cross-encoders (ms-marco MiniLM-L6/L12), on
titles and on title + abstract, with absolute and seed-relative (factor x median of the direct
children's scores) thresholds. Runs for snowflake-arctic, gte-base, mxbai-large and the other
rerankers were stopped early to save time once bge-base had pulled ahead. What made the
difference:

| Change | Effect (irrelevant removed at >= 90% relevant kept, tuning set) |
|---|---|
| Title + abstract instead of title | gain for most models (bge-base 36% -> 40%, bge-large 38% -> 52%) |
| No query instruction prefix (bge style) | gain: both sides are short texts (bge-base abstract 40% -> 45%) |
| Anchor includes the direct children's centroid | gain (bge-base 45% -> 59%); one absolute threshold then fits across roots |
| Cross-encoders (ms-marco rerankers) | below every bi-encoder: trained on web questions, not topic membership |
| bge-large (without centroid) | 52%, at ~3.6x the encode time of bge-base; not tried with the centroid |
| bge-small (same setup as base) | close behind base (tuning 44-47%) at ~1/4 of the encode time |

### The trade-off, and why 0.57

`bge-base-en-v1.5`, abstracts, centroid anchor, direct children kept:

| Threshold | Tuning: relevant kept | Tuning: irrelevant share | Food: relevant kept | Food: irrelevant share |
|---|---:|---:|---:|---:|
| none | 100% | 16.2% | 100% | 36.5% |
| 0.555 | 99.8% | 13.9% | 95.5% | 33.9% |
| **0.57** | **99.7%** | **12.9%** | **91.9%** | **33.1%** |
| 0.60 | 99.4% | 11.9% | 78.9% | 32.9% |
| 0.665 | 95.7% | 8.4% | 35.1% | 30.7% |

0.665 is best on the tuning roots but discards two thirds of Food_ingredients' relevant nodes.
0.57 is the highest threshold that keeps >= 90% of relevant nodes on both sets.

Per tuning root at 0.57 the filter removes most drift on narrow topics (Noble_gases 62% of
irrelevant nodes removed, Volcanoes_of_Iceland 27%, Jazz_instruments 27%, Sauces 22%) and
little on topics whose off-topic nodes look like on-topic ones.

### End-to-end check

A real `run_dig` of `Category:Spices` (depth 2, a root in neither set), with the filter and with
it disabled, judged by gpt-4.1: the filter returned 597 of 618 entities, kept all 274 relevant
ones and dropped 19 irrelevant and 2 borderline (a spice-trading company, a candy bar, a celery
soda, a holiday...). Irrelevant share: 31.7% -> 29.6%.

### Limits

On broad topics similarity to the subject does not encode the distinction the labels make:
"Prunus mongolica" (a wild almond) and "Youngberry" (a cultivated berry) look equally
food-like to an embedding model; which one is "a food ingredient" is world knowledge. On
Food_ingredients no threshold keeps 90% of relevant nodes and removes more than ~26% of
irrelevant ones.

A logistic-regression head trained on the embeddings with the gpt-4.1 labels was also tried,
evaluated leave-one-root-out. It cut the tuning roots' irrelevant share to 8.8% but kept only
87% of relevant nodes, was erratic on unseen roots (Noble_gases kept 37-48%) and kept 10-17% on
Food_ingredients, so it was not shipped.

Title-only categories near the threshold are the weak spot: off-topic categories with a
look-alike title (`Category:Helium_Records_albums` 0.66, `Category:Salt_researchers` 0.61) are
kept and traversed.

## Re-running the benchmark

1. Dig and export each root with abstracts (graph-data JSON, e.g. `GET /api/v1/graph/data`).
2. Label it: `python -m Eval.relevance_eval <graph.json>` (needs `OPENAI_API_KEY`; see
   [benchmarking.md](benchmarking.md) for input formats and converting the graph cache).
3. Score candidate settings by simulating the pruned dig against the labels, on a tuning set
   and a held-out root, and keep the >= 90%-relevant constraint on both.
