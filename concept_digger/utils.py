"""
Small helpers. `convert_entity_uri_to_label` is a direct port of the
original Python 2 function — same behavior, kept intentionally dumb (no
SPARQL lookup needed) since a redirect/disambiguation source's "label" was
always derived from its own resource-local-name, never fetched separately.
"""
import asyncio
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# A server can ask for 15 minutes; a dig must not stand still that long.
MAX_RETRY_WAIT_SECONDS = 30.0


async def wait_before_retry(url: str, attempt: int, retry_after: Optional[str] = None) -> None:
    """Wait as long as the server asks, up to the limit. If it names no number of seconds: 2 s, 4 s, 6 s."""
    try:
        delay = float(retry_after) if retry_after else 2.0 * attempt
    except ValueError:
        delay = 2.0 * attempt
    delay = max(0.0, min(MAX_RETRY_WAIT_SECONDS, delay))  # in this order "nan" gives the limit
    logger.warning("lookup failed at %s: retry %d in %.0f s (it asked for: %s)", url, attempt, delay, retry_after or "nothing")
    await asyncio.sleep(delay)


def convert_entity_uri_to_label(local_name: str) -> str:
    return local_name.replace("_", " ").replace(" (disambiguation)", "").lower()
