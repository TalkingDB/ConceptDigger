"""Stand-ins for the relevance filter in offline tests that are about traversal, hydration or
export rather than relevance (their pages are synthetic, e.g. "Page_0", which the real model
would rightly drop). The real model is exercised in tests/test_relevance.py."""
from __future__ import annotations

from typing import Dict, Optional


class KeepAllSeed:
    def __init__(self):
        self.decided: Dict[str, bool] = {}

    @property
    def dropped(self) -> int:
        return 0

    async def keep(self, nodes: Dict[str, Optional[str]]) -> set:
        self.decided.update({u: True for u in nodes})
        return set(nodes)


class KeepAllRelevance:
    """Keeps every node: the dig behaves exactly as it did before the filter existed."""

    def for_seed(self, seed: str) -> KeepAllSeed:
        return KeepAllSeed()
