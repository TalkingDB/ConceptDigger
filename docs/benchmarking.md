# Benchmarking dig relevance

[`Eval/relevance_eval.py`](../Eval/relevance_eval.py) measures how much of a dug graph is off-topic.
An OpenAI model (default `gpt-4.1`) judges every node against the root category's subject as
relevant, borderline or irrelevant. The report gives the irrelevant share overall, for pages and
categories, by depth, and by top-level branch.

OpenAI is used only here, to label benchmark data. The `/dig` relevance filter itself runs fully
locally ([relevance-filter.md](relevance-filter.md)).

## Setup

```bash
pip install -r requirements-evals.txt
```

Put `OPENAI_API_KEY=...` in the repo's `.env`, which the script loads automatically. Never pass the
key on the command line.

## Input formats

The script reads two JSON formats:

| Format | Where it comes from | Abstracts |
|---|---|---|
| graph data: `{"root", "nodes": [...], "edges": [...]}` | `GET /api/v1/graph/data` | yes |
| dig output: `{"data": [...]}` | `POST /api/v1/dig` | no, so titles only |

`data/graph_cache.json` (the graph store's own cache) is neither format. Convert it first; see
below. `GET /api/v1/graph` returns an HTML page, so it can't be used.

## Running it

Run the commands from the repo root in Git Bash. Results go to `reports/<root>_<timestamp>.md`,
with a per-node `.csv` alongside it.

### From the graph cache

The cache stores nodes as a dict and edges as pairs, and has no `root` key, so convert it into the
graph-data format, then run the eval:

```bash
python -c "
import json
d = json.load(open('data/graph_cache.json', encoding='utf-8'))
targets = {t for s, t in d['edges']}
root = [u for u in d['nodes'] if u not in targets][0]
json.dump({'root': root,
           'nodes': [{'id': u, 'type': 'category' if u.startswith('Category:') else 'page',
                      'abstract': v.get('abstract')} for u, v in d['nodes'].items()],
           'edges': [{'source': s, 'target': t} for s, t in d['edges']]},
          open('data/graph_eval.json', 'w', encoding='utf-8'))
print('root:', root)
"
python -m Eval.relevance_eval data/graph_eval.json
```

The conversion takes as the root the one node that no edge points to. That only works when the
cache holds a single dug root. With several roots, export each one from the server instead.

The raw cache keeps every node, including the ones `/dig` marked off-topic (`off_topic_for`), so
this measures the **unfiltered** graph. For the filtered one, use `/graph/data` below.

### From a running server

Graph data, with abstracts. It hides the nodes the latest `/dig` of that root marked off-topic,
so this is the filtered graph:

```bash
curl "http://localhost:5007/api/v1/graph/data?root=Category:Flavors&depth=6" -o data/graph_eval.json
python -m Eval.relevance_eval data/graph_eval.json
```

The `/dig` response itself (titles only):

```bash
curl -X POST http://localhost:5007/api/v1/dig -H "Content-Type: application/json" \
  -d '{"categories":["Category:Flavors"],"max_depth":2,"return_categories":true,"return_pages":true}' \
  -o data/dig_eval.json
python -m Eval.relevance_eval data/dig_eval.json
```

## Which numbers mean what

- `/graph/data?root=<seed>` hides what the latest `/dig` of that seed marked off-topic, so it
  shows the **filtered** graph, with abstracts. Prefer this for benchmarking.
- The raw `graph_cache.json` (converted as above), or a `/graph/data` export of a seed that
  hasn't been dug since the filter, is the **unfiltered** baseline. Digging the seed again marks
  its off-topic nodes, without new SPARQL for what is already cached.
- The `/dig` response is also filtered, but it has no abstracts, so the judge sees only titles
  and its labels are a little less reliable. Keep that in mind when you compare percentages.

## Useful options

| Option | Effect |
|---|---|
| `--dry-run` | load the file and count batches/tokens; no API calls |
| `--limit N` | judge only the first N nodes (smoke test) |
| `--topic "..."` | judge against this subject instead of the root category's name |
| `--model` | OpenAI model to judge with (or set `OPENAI_MODEL`); default `gpt-4.1` |
| `--batch-size`, `--workers` | nodes per request (40) and parallel requests (4) |
| `--reports-dir` | where reports go (default `reports/`) |

Verdicts are cached in `reports/.cache/` per root, topic and model, so re-running on the same data
only calls the API for nodes that haven't been judged yet. A verdict from a title-only input (a
`/dig` response) is judged again when the node later comes with its abstract (a `/graph/data`
export), and a `--limit` run never removes earlier verdicts from the cache.
