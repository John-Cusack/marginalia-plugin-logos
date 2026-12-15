"""Slow down when Logos says to, and stop cleanly when it will not relent.

Walking a lexicon is thousands of requests on one person's account, and Logos
answers a long run with HTTP 429. Retrying after two and four seconds, which is
what the walk does for a dropped connection, only spends more of the allowance;
probing for neighbouring articles, which is what it does for a broken chain,
spends thirty requests and can jump the walk past text it never read.

So a 429 gets its own treatment. The fetcher waits as long as Logos asks (or
progressively longer when it does not say), then keeps a gap between requests
for the rest of the run. Past a fixed total of waiting it gives up and raises
`LogosRateLimited`, and the walk checkpoints and reports instead of guessing.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from logos.http.client import LogosRateLimited
from logos.lib.logger import log

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

#: Seconds to wait after each consecutive 429 that carries no Retry-After.
RATE_LIMIT_WAITS = (30.0, 60.0, 120.0, 240.0)

#: Most seconds one run will spend waiting out limits. The MCP client drops a
#: call that stays quiet for half an hour, and a run that stops on its own
#: terms leaves a better checkpoint than one that is cut off.
RATE_LIMIT_BUDGET = 600.0

#: Gap kept between requests once Logos has limited the run, doubled each time
#: it happens again.
MIN_GAP = 0.5
MAX_GAP = 2.0


class PacedFetcher:
    """GETs from Logos for one ingest run, waiting out rate limits.

    One instance per run: the gap and the waiting budget are the run's, so
    every request it makes — contents, rewind, articles — has to go through it.
    """

    def __init__(
        self,
        get: Callable[[str], Awaitable[Any]],
        *,
        waits: tuple[float, ...] = RATE_LIMIT_WAITS,
        budget: float = RATE_LIMIT_BUDGET,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._get = get
        self._waits = waits
        self._budget = budget
        self._sleep = sleep or asyncio.sleep
        self.gap = 0.0
        self.waited = 0.0

    async def get(self, path: str) -> Any:
        """Fetch *path*, or raise `LogosRateLimited` once waiting is no use."""
        attempt = 0
        while True:
            if self.gap:
                await self._sleep(self.gap)
            try:
                return await self._get(path)
            except LogosRateLimited as exc:
                if attempt >= len(self._waits):
                    raise
                wait = self._waits[attempt]
                if exc.retry_after is not None:
                    wait = max(exc.retry_after, 1.0)
                if self.waited + wait > self._budget:
                    log(f"Logos is limiting requests and wants {wait:.0f}s more; "
                        f"this run has already waited {self.waited:.0f}s, stopping")
                    raise
                attempt += 1
                self.gap = min(max(self.gap * 2, MIN_GAP), MAX_GAP)
                log(f"Logos is limiting requests; waiting {wait:.0f}s, then "
                    f"keeping {self.gap:.1f}s between requests")
                self.waited += wait
                await self._sleep(wait)
