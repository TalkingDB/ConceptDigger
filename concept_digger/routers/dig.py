"""
POST /api/v1/dig — digs one or more DBpedia categories to a shared max_depth,
collecting subcategories and/or member articles per category, using the
corrected seed_category attribution (this used to be the separate
`/dig/fixed` endpoint; the legacy buggy `/dig` has been retired — there is
now only one dig endpoint and it's always correct).

Request body:
{
    "categories": ["Category:Birds", "Category:Fish"],
    "max_depth": 2,
    "return_categories": true,
    "return_pages": true,
    "export": false,
    "wikidata": false
}

max_depth / return_categories / return_pages apply to every category in the
batch (this is a change from the old per-item-tuple protocol, where each
category could carry its own depth/flags). max_depth may not exceed
MAX_DEPTH_HARD_CAP; values above the cap are rejected with HTTP 400.

Response body:
{
    "data": [
        {
            "entity_url": "https://en.wikipedia.org/wiki/Sodium_chloride",
            "entity": "Sodium_chloride",
            "surface_text": [
                {"text": "sodium chloride", "how_this_record": "rdfs:label"}
            ],
            "seed_category": "Category:Example"
        }
    ],
    "status": "complete",
    "failed_requests": 0,
    "error": null
}

`data` is one grouped document per entity, the shape loaded into Elasticsearch.
With `wikidata`, each document also says what the page is, and `left_out` lists the named things
that are not in `data`.
When export is true, those documents are also written to
data/exports/<Seed>_<timestamp>_<id>.json, one file per seed category.
A disk error on that write returns 500. The body is the same wrapper, plus `detail`.

POST /api/v1/export reads only the cached graph (no SPARQL) and writes that
file on demand for a single category; it returns the paths written. Its body
is just the category and an optional max_depth (categories and pages are
always included):

Status values:
- complete: All relevant SPARQL requests succeeded.
- incomplete: Some SPARQL requests failed, or Wikidata was asked for and not read, but results are available.
- failed: All relevant attempted SPARQL requests failed.
"""
import asyncio
import logging
from typing import List

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..category import require_category, require_max_depth
from ..config import settings
from ..dig import run_dig, DigResponse
from ..export import collect_from_cache, write_exports
from ..hydration import SparqlBudget

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["dig"])


class DigRequest(BaseModel):
    categories: List[str] = Field(
        ...,
        min_length=1,
        description="DBpedia/Wikipedia category URLs (or Category: local names) to dig.",
    )
    max_depth: int = Field(
        1,
        ge=0,
        description=(
            f"How many levels deep to traverse. Must not exceed "
            f"{settings.max_depth_hard_cap}."
        ),
    )
    return_categories: bool = Field(True, description="Include matched subcategories in the output.")
    return_pages: bool = Field(True, description="Include matched member articles in the output.")
    export: bool = Field(
        False,
        description="If true, also write JSON files under data/exports/. Default false.",
    )

    wikidata: bool = Field(
        False,
        description=(
            "If true, say what each page is (id, is_a and the chain to the seed's subject, from Wikidata, "
            "and the categories it was found in) and list named things such as people, companies and "
            "films apart in `left_out`. Default false."
        ),
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "categories": ["http://dbpedia.org/resource/Category:Food_ingredients"],
                "max_depth": 2,
                "return_categories": True,
                "return_pages": True,
                "export": False,
            }
        }
    }


class ExportRequest(BaseModel):
    category: str = Field(
        ...,
        description="DBpedia/Wikipedia category URL (or Category: local name) to export from the cache.",
    )
    max_depth: int = Field(
        1,
        ge=0,
        description=(
            f"How many levels deep to traverse. Must not exceed "
            f"{settings.max_depth_hard_cap}."
        ),
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "category": "http://dbpedia.org/resource/Category:Food_ingredients",
                "max_depth": 2,
            }
        }
    }


@router.post(
    "/dig", 
    response_model=DigResponse,
    response_model_exclude_unset=True,  # without `wikidata`, none of its fields appear
    responses={
        502: {
            "model": DigResponse,
            "description": "All relevant attempted SPARQL requests failed."
        }
    }
)
async def dig(body: DigRequest, request: Request, response: Response) -> DigResponse | JSONResponse:
    store = request.app.state.store
    hydration = request.app.state.hydration
    budget = SparqlBudget()

    max_depth = require_max_depth(body.max_depth)
    items = [
        (
            require_category(category),
            max_depth,
            int(body.return_categories),
            int(body.return_pages),
        )
        for category in body.categories
    ]

    result = await run_dig(
        hydration, store, items, budget, fixed=True,
        wikidata=request.app.state.wikidata if body.wikidata else None,
    )
   
    # validate the result returned by run_dig against the API schema.
    dig_response = DigResponse.model_validate(result)

    if dig_response.status == "failed":
        return JSONResponse(
            status_code=502,
            content=dig_response.model_dump(mode="json", exclude_unset=True),
        )

    if body.export:
        try:
            export_records = [
                record.model_dump(mode="json", exclude_unset=True)
                for record in dig_response.data
            ]
            await asyncio.to_thread(
                write_exports,
                store,
                [item[0] for item in items],
                export_records,
            )
        except OSError as exc:
            logger.exception("Failed to write /dig export files")
            content = dig_response.model_dump(mode="json", exclude_unset=True)
            content["detail"] = f"Could not write the export files: {exc}"
            return JSONResponse(status_code=500, content=content)

    return dig_response

@router.post("/export")
async def export(body: ExportRequest, request: Request):
    store = request.app.state.store
    max_depth = require_max_depth(body.max_depth)
    seed = require_category(body.category)
    if not store.has_node(seed):
        raise HTTPException(status_code=404, detail=f"Category not in cache: {seed}")
    records = collect_from_cache(store, seed, max_depth, return_categories=True, return_pages=True)
    try:
        files = await asyncio.to_thread(write_exports, store, [seed], records)
    except OSError as exc:
        logger.exception("Failed to write /export file")
        raise HTTPException(
            status_code=500, detail=f"Could not write the export file: {exc}",
        ) from exc
    return {"files": files}
