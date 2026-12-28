"""
GET /api/v1/describe: what one name is, for one subject. See concept_digger/describe.py for how the
one that is meant is found. Reads Wikidata and Wikipedia; never SPARQL, and never the cached graph.
"""
import logging
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..describe import NotSettled, describe
from ..wikidata_facts import OUTAGE
from ..wikipedia_client import is_valid_title

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["describe"])


class SourcedFact(BaseModel):
    item_id: Optional[str] = Field(description="The Wikidata item the fact is about. Null for what Wikipedia says.")
    relation: str
    id: Optional[str] = Field(description="The Wikidata item it names. Null for a line of text from Wikipedia.")
    label: Optional[str]
    source_url: str


class Description(BaseModel):
    name: str
    subject: str
    wikidata_id: str
    label: Optional[str]
    description: Optional[str]
    source_url: str
    chosen_because: List[SourcedFact] = Field(description="The facts that lead from this thing to the subject.")
    is_a: List[SourcedFact]
    also_says: List[SourcedFact] = Field(description="Parts and uses. Shown, never proposed as facts.")
    how_it_is_obtained: List[SourcedFact]
    not_stated: List[str] = Field(description="The fields above for which no source states anything.")


@router.get("/describe", response_model=Description)
async def describe_name(
    request: Request,
    name: str = Query(..., description="One name, e.g. 'Potato'"),
    subject: str = Query(..., description="What it is about, e.g. 'food'. It decides which potato is meant."),
):
    name, subject = (" ".join(given.replace("_", " ").split()) for given in (name, subject))   # /dig gives "Table_salt"
    for given in (name, subject):
        if not is_valid_title(given):
            raise HTTPException(status_code=400, detail=f"'{given}' cannot be the name of a page.")
    try:
        found = await describe(request.app.state.wikidata, name, subject)
    except OUTAGE as exc:
        logger.warning("%s (%s) not described: %s", name, subject, exc)
        raise HTTPException(status_code=502, detail=f"Wikidata or Wikipedia did not answer: {exc}") from exc
    except NotSettled as exc:
        raise HTTPException(
            status_code=409 if exc.several else 404,
            detail={"message": f"More than one '{name}' fits '{subject}'. Give a narrower subject." if exc.several
                    else f"No source connects '{name}' to '{subject}'.", "candidates": exc.candidates},
        ) from exc
    return {"name": name, "subject": subject, **found}
