"""
Standalone SQLite cache & snapshot manager for Instagram Views Updater.

Persists per-video view counts, profile baseline metadata, and historical
view snapshots across GitHub Actions runs so routine updates only need
a few delta requests.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ViewsCacheDB:
    """Lightweight SQLite persistence for tiered view caching and growth snapshots."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        # Use DELETE journal mode so committing a single .db file in GitHub Actions is clean
        self._conn.execute("PRAGMA journal_mode=DELETE;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS profile_meta (
                    username              TEXT PRIMARY KEY,
                    full_name             TEXT DEFAULT '',
                    followers             INTEGER DEFAULT 0,
                    profile_mediacount    INTEGER DEFAULT 0,
                    estimated_video_ratio REAL DEFAULT 1.0,
                    baseline_complete     INTEGER DEFAULT 0,
                    last_baseline_at      TEXT DEFAULT '',
                    last_longtail_at      TEXT DEFAULT '',
                    last_updated_at       TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS video_views (
                    shortcode       TEXT PRIMARY KEY,
                    username        TEXT NOT NULL,
                    content_type    TEXT NOT NULL,
                    views           INTEGER DEFAULT 0,
                    likes           INTEGER DEFAULT 0,
                    posted_at       TEXT DEFAULT '',
                    source          TEXT DEFAULT 'posts',
                    first_seen_at   TEXT NOT NULL,
                    last_updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_video_views_user_posted
                    ON video_views(username, posted_at DESC);

                CREATE INDEX IF NOT EXISTS idx_video_views_user_views
                    ON video_views(username, views DESC);

                CREATE TABLE IF NOT EXISTS views_snapshots (
                    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                    username               TEXT NOT NULL,
                    mode                   TEXT NOT NULL,
                    exact_cached_views     INTEGER DEFAULT 0,
                    estimated_unseen_views INTEGER DEFAULT 0,
                    total_views            INTEGER DEFAULT 0,
                    cached_video_count     INTEGER DEFAULT 0,
                    estimated_video_count  INTEGER DEFAULT 0,
                    profile_mediacount     INTEGER DEFAULT 0,
                    coverage_pct           REAL DEFAULT 0.0,
                    requests_made          INTEGER DEFAULT 0,
                    created_at             TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_user
                    ON views_snapshots(username, id DESC);
                """
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ViewsCacheDB":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Profile Metadata
    # ------------------------------------------------------------------
    def get_profile_meta(self, username: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM profile_meta WHERE username = ? LIMIT 1",
            (username.lower(),),
        ).fetchone()
        return dict(row) if row else None

    def upsert_profile_meta(
        self,
        *,
        username: str,
        full_name: str = "",
        followers: int = 0,
        profile_mediacount: int = 0,
        estimated_video_ratio: Optional[float] = None,
        baseline_complete: Optional[bool] = None,
        mark_baseline_now: bool = False,
        mark_longtail_now: bool = False,
    ) -> None:
        now = utc_now_iso()
        existing = self.get_profile_meta(username)
        ratio = (
            float(estimated_video_ratio)
            if estimated_video_ratio is not None
            else (float(existing["estimated_video_ratio"]) if existing else 1.0)
        )
        base_flag = (
            int(baseline_complete)
            if baseline_complete is not None
            else (int(existing["baseline_complete"]) if existing else 0)
        )
        last_base = now if mark_baseline_now else (existing["last_baseline_at"] if existing else "")
        last_lt = now if mark_longtail_now else (existing["last_longtail_at"] if existing else "")

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO profile_meta (
                    username, full_name, followers, profile_mediacount,
                    estimated_video_ratio, baseline_complete,
                    last_baseline_at, last_longtail_at, last_updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    full_name             = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE profile_meta.full_name END,
                    followers             = CASE WHEN excluded.followers > 0 THEN excluded.followers ELSE profile_meta.followers END,
                    profile_mediacount    = CASE WHEN excluded.profile_mediacount > 0 THEN excluded.profile_mediacount ELSE profile_meta.profile_mediacount END,
                    estimated_video_ratio = excluded.estimated_video_ratio,
                    baseline_complete     = MAX(profile_meta.baseline_complete, excluded.baseline_complete),
                    last_baseline_at      = excluded.last_baseline_at,
                    last_longtail_at      = excluded.last_longtail_at,
                    last_updated_at       = excluded.last_updated_at
                """,
                (
                    username.lower(),
                    full_name or "",
                    int(followers or 0),
                    int(profile_mediacount or 0),
                    round(max(0.0, min(1.0, ratio)), 4),
                    base_flag,
                    last_base,
                    last_lt,
                    now,
                ),
            )

    # ------------------------------------------------------------------
    # Per-Video View Cache (MAX protects against anonymous 0 glitches)
    # ------------------------------------------------------------------
    def upsert_video_view(
        self,
        *,
        shortcode: str,
        username: str,
        content_type: str,
        views: int,
        likes: int = 0,
        posted_at: str = "",
        source: str = "posts",
    ) -> None:
        now = utc_now_iso()
        clean_views = max(0, int(views or 0))
        clean_likes = max(0, int(likes or 0))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO video_views (
                    shortcode, username, content_type, views, likes,
                    posted_at, source, first_seen_at, last_updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shortcode) DO UPDATE SET
                    views           = MAX(video_views.views, excluded.views),
                    likes           = MAX(video_views.likes, excluded.likes),
                    content_type    = excluded.content_type,
                    posted_at       = CASE
                                        WHEN excluded.posted_at != '' THEN excluded.posted_at
                                        ELSE video_views.posted_at
                                      END,
                    source          = excluded.source,
                    last_updated_at = excluded.last_updated_at
                """,
                (
                    shortcode,
                    username.lower(),
                    content_type,
                    clean_views,
                    clean_likes,
                    posted_at or "",
                    source,
                    now,
                    now,
                ),
            )

    def get_video_views(self, username: str) -> List[Dict[str, Any]]:
        cur = self._conn.execute(
            """
            SELECT shortcode, username, content_type, views, likes,
                   posted_at, source, first_seen_at, last_updated_at
            FROM video_views
            WHERE username = ?
            ORDER BY posted_at DESC, views DESC
            """,
            (username.lower(),),
        )
        return [dict(row) for row in cur.fetchall()]

    def get_known_shortcodes(self, username: str) -> set[str]:
        cur = self._conn.execute(
            "SELECT shortcode FROM video_views WHERE username = ?",
            (username.lower(),),
        )
        return {str(row["shortcode"]) for row in cur.fetchall()}

    def get_stale_viral_videos(
        self,
        username: str,
        *,
        top_n: int = 10,
        stale_days: int = 14,
    ) -> List[Dict[str, Any]]:
        """Return top-N highest-viewed videos whose last_updated_at is older than `stale_days`."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=stale_days)).isoformat(
            timespec="seconds"
        )
        cur = self._conn.execute(
            """
            SELECT shortcode, username, content_type, views, likes, posted_at, last_updated_at
            FROM video_views
            WHERE username = ? AND last_updated_at < ?
            ORDER BY views DESC, likes DESC
            LIMIT ?
            """,
            (username.lower(), cutoff, int(top_n)),
        )
        return [dict(row) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Historical Growth Snapshots
    # ------------------------------------------------------------------
    def record_snapshot(
        self,
        *,
        username: str,
        mode: str,
        exact_cached_views: int,
        estimated_unseen_views: int,
        total_views: int,
        cached_video_count: int,
        estimated_video_count: int,
        profile_mediacount: int,
        coverage_pct: float,
        requests_made: int,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO views_snapshots (
                    username, mode, exact_cached_views, estimated_unseen_views,
                    total_views, cached_video_count, estimated_video_count,
                    profile_mediacount, coverage_pct, requests_made, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    username.lower(),
                    mode,
                    int(exact_cached_views),
                    int(estimated_unseen_views),
                    int(total_views),
                    int(cached_video_count),
                    int(estimated_video_count),
                    int(profile_mediacount),
                    round(float(coverage_pct), 2),
                    int(requests_made),
                    utc_now_iso(),
                ),
            )

    def get_previous_snapshot(self, username: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            """
            SELECT * FROM views_snapshots
            WHERE username = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (username.lower(),),
        ).fetchone()
        return dict(row) if row else None
