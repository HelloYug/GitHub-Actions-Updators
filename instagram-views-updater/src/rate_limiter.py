"""
Standalone rate limiter for human-like pacing and HTTP 429 backoff.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Tuple

from src.config import ViewsConfig

logger = logging.getLogger("instagram-views-updater")


class RateLimitHitError(Exception):
    """Raised when HTTP 429 / rate limit is hit and strategy is 'exit' or retries exhausted."""


class ViewsRateLimiter:
    """Controls jitter delays between GraphQL pages, items, and creators."""

    def __init__(self, config: ViewsConfig) -> None:
        self.config = config
        self.consecutive_429s: int = 0

    @property
    def page_delay_range(self) -> Tuple[float, float]:
        if self.config.is_authenticated:
            return self.config.page_delay_auth
        return self.config.page_delay_anon

    def sleep_between_pages(self) -> float:
        low, high = self.page_delay_range
        delay = random.uniform(low, high)
        logger.debug("Page pacing: sleeping %.1fs", delay)
        time.sleep(delay)
        return delay

    def sleep_between_items(self) -> float:
        low, high = self.config.item_delay_range
        delay = random.uniform(low, high)
        logger.debug("Item pacing: sleeping %.1fs", delay)
        time.sleep(delay)
        return delay

    def sleep_between_creators(self) -> float:
        low, high = self.config.creator_gap_range
        delay = random.uniform(low, high)
        logger.info("Creator cooldown: sleeping %.1fs before next profile...", delay)
        time.sleep(delay)
        return delay

    def reset_backoff(self) -> None:
        self.consecutive_429s = 0

    def handle_rate_limit(self, reason: str) -> None:
        if self.config.rate_limit_strategy == "exit":
            raise RateLimitHitError(
                f"Rate limit encountered ({reason}). Saving partial cache and exiting cleanly."
            )

        schedule = self.config.backoff_schedule
        if self.consecutive_429s >= len(schedule):
            raise RateLimitHitError(
                f"Rate limit persisted after {len(schedule)} backoff attempts ({reason})."
            )

        wait_s = schedule[self.consecutive_429s]
        self.consecutive_429s += 1
        logger.warning(
            "Rate limit hit (attempt %d/%d): %s — backing off %ds",
            self.consecutive_429s,
            len(schedule),
            reason,
            wait_s,
        )
        time.sleep(wait_s)
