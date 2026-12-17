"""
Centralized configuration for the standalone Instagram Views Updater flow.

All paths are anchored dynamically to the `instagram-views-updater/` root so the
flow runs cleanly both locally and inside GitHub Actions with zero external links.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

# ---------------------------------------------------------------------------
# Project Paths (Anchored to instagram-views-updater/ root)
# ---------------------------------------------------------------------------
BASE_DIR: Path = Path(__file__).resolve().parent.parent
CREATORS_PATH: Path = BASE_DIR / "creators.json"
OUTPUT_PATH: Path = BASE_DIR / "output.json"
DB_PATH: Path = BASE_DIR / "database" / "views_cache.db"
LOG_PATH: Path = BASE_DIR / "updater.log"

# ---------------------------------------------------------------------------
# 3-Tier Adaptive Caching & Freshness Windows
# ---------------------------------------------------------------------------
# Phase 1 (Cold Seed): Max posts to scan on first run in 'auto' mode
# (Use mode='baseline' for a full 100%-exact historical seed.)
AUTO_COLD_SEED_LIMIT: int = 180

# Phase 2 (Routine 2-3 Day Delta): Stop paginating once posts are ALREADY cached
# AND older than this many days (after inspecting at least MIN_DELTA_CHECK items
# to skip pinned posts).
HOT_WINDOW_DAYS: int = 30
MIN_DELTA_ITEMS: int = 12
MAX_DELTA_ITEMS: int = 60

# Phase 3 (Long-Tail Viral Maintenance): Refresh top N highest-viewed cold reels
# whose last_updated_at is older than LONGTAIL_STALE_DAYS.
LONGTAIL_TOP_N: int = 10
LONGTAIL_STALE_DAYS: int = 14

# Trimmed mean trim fraction (0.10 = drop top 10% & bottom 10% outliers)
TRIM_FRACTION: float = 0.10

# ---------------------------------------------------------------------------
# Request Safety & Pacing (seconds)
# ---------------------------------------------------------------------------
PAGE_DELAY_RANGE_ANON: Tuple[float, float] = (3.0, 6.0)
PAGE_DELAY_RANGE_AUTH: Tuple[float, float] = (5.0, 10.0)
ITEM_DELAY_RANGE: Tuple[float, float] = (4.0, 8.0)
CREATOR_GAP_RANGE: Tuple[float, float] = (10.0, 20.0)
BACKOFF_SCHEDULE_SECONDS: Tuple[int, ...] = (60, 180, 300)
REQUEST_TIMEOUT_SECONDS: int = 30

USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class ViewsConfig:
    """Runtime configuration built from defaults, env vars, and CLI flags."""

    creators_path: Path = CREATORS_PATH
    output_path: Path = OUTPUT_PATH
    db_path: Path = DB_PATH

    # Modes: "auto" | "baseline" | "delta" | "longtail" | "cached"
    mode: str = "auto"

    auto_cold_seed_limit: int = AUTO_COLD_SEED_LIMIT
    hot_window_days: int = HOT_WINDOW_DAYS
    min_delta_items: int = MIN_DELTA_ITEMS
    max_delta_items: int = MAX_DELTA_ITEMS
    longtail_top_n: int = LONGTAIL_TOP_N
    longtail_stale_days: int = LONGTAIL_STALE_DAYS
    trim_fraction: float = TRIM_FRACTION

    page_delay_anon: Tuple[float, float] = PAGE_DELAY_RANGE_ANON
    page_delay_auth: Tuple[float, float] = PAGE_DELAY_RANGE_AUTH
    item_delay_range: Tuple[float, float] = ITEM_DELAY_RANGE
    creator_gap_range: Tuple[float, float] = CREATOR_GAP_RANGE
    backoff_schedule: Tuple[int, ...] = BACKOFF_SCHEDULE_SECONDS
    rate_limit_strategy: str = "exit"  # "exit" (save partial & move on) or "backoff"

    user_agent: str = USER_AGENT
    request_timeout: int = REQUEST_TIMEOUT_SECONDS

    # Optional burner Instagram sessionid cookie (recommended via IG_SESSION_ID secret)
    session_id_cookie: str | None = None

    @classmethod
    def from_env(cls, **overrides: object) -> "ViewsConfig":
        cfg = cls(session_id_cookie=os.environ.get("IG_SESSION_ID") or None)
        for key, value in overrides.items():
            if value is not None and hasattr(cfg, key):
                setattr(cfg, key, value)
        return cfg

    @property
    def is_authenticated(self) -> bool:
        return bool(self.session_id_cookie)

    def ensure_paths(self) -> None:
        self.db_path = Path(self.db_path).expanduser().resolve()
        self.output_path = Path(self.output_path).expanduser().resolve()
        self.creators_path = Path(self.creators_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
