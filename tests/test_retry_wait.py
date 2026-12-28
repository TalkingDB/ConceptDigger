"""A server that says "try again in 900 seconds" must not hold a dig that long (#46)."""
import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from concept_digger.sparql_client import SparqlClient, SparqlTransientError
from concept_digger.wikipedia_client import WikipediaClient, WikipediaTransientError

SPARQL_OK = {"results": {"bindings": []}}
WIKIPEDIA_OK = {"query": {"pages": []}}


async def waits(name, headers, failures=1, status=503):
    """What the client waits when the server fails `failures` times with these headers, then answers."""
    answers = [httpx.Response(status, headers=headers)] * failures
    ok = SPARQL_OK if name == "DBpedia" else WIKIPEDIA_OK
    answers.append(httpx.Response(200, json=ok))
    transport = httpx.MockTransport(lambda request: answers.pop(0))
    async with httpx.AsyncClient(transport=transport) as http:
        with patch("asyncio.sleep", new=AsyncMock()) as sleep:
            if name == "DBpedia":
                await SparqlClient("http://sparql.test", timeout=1, max_retries=3)._execute(http, "ASK {}")
            else:
                await WikipediaClient("https://wiki.test/api.php", "test", timeout=1, max_retries=3)._get(http, {})
    return [call.args[0] for call in sleep.await_args_list]


@pytest.mark.parametrize("name", ["DBpedia", "Wikipedia"])
@pytest.mark.parametrize("asked, waited", [("900", 30), ("31", 30), ("inf", 30), ("nan", 30), ("7", 7), ("-5", 0)])
async def test_a_wait_the_server_asks_for_stops_at_30_seconds(name, asked, waited):
    assert await waits(name, {"Retry-After": asked}) == [waited]


@pytest.mark.parametrize("name", ["DBpedia", "Wikipedia"])
@pytest.mark.parametrize("headers", [{}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}])
async def test_without_a_number_of_seconds_each_try_waits_longer(name, headers):
    assert await waits(name, headers, failures=3) == [2, 4, 6]


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("name, outage", [("DBpedia", SparqlTransientError), ("Wikipedia", WikipediaTransientError)])
async def test_a_server_that_stays_busy_is_an_outage_a_dig_can_skip(name, outage, status):
    with pytest.raises(outage):
        await waits(name, {"Retry-After": "900"}, failures=4, status=status)


@pytest.mark.parametrize("name", ["DBpedia", "Wikipedia"])
async def test_each_wait_writes_one_log_line_with_its_length(name, caplog):
    with caplog.at_level(logging.WARNING, logger="concept_digger"):
        await waits(name, {"Retry-After": "900"})
    [line] = [r.getMessage() for r in caplog.records]
    url = "http://sparql.test" if name == "DBpedia" else "https://wiki.test/api.php"
    assert url in line and "in 30 s" in line and "900" in line
