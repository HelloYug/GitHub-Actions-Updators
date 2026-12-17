-- ============================================================================
-- Instagram Views Updater - SQLite Schema Baseline (DDL ONLY)
-- ============================================================================
-- Idempotent wipe-and-recreate DDL matching src/cache_db.py.
-- ============================================================================

PRAGMA foreign_keys = OFF;

DROP INDEX IF EXISTS idx_snapshots_user;
DROP INDEX IF EXISTS idx_video_views_user_views;
DROP INDEX IF EXISTS idx_video_views_user_posted;

DROP TABLE IF EXISTS views_snapshots;
DROP TABLE IF EXISTS video_views;
DROP TABLE IF EXISTS profile_meta;

PRAGMA foreign_keys = ON;

CREATE TABLE profile_meta (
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

CREATE TABLE video_views (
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

CREATE INDEX idx_video_views_user_posted
    ON video_views(username, posted_at DESC);

CREATE INDEX idx_video_views_user_views
    ON video_views(username, views DESC);

CREATE TABLE views_snapshots (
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

CREATE INDEX idx_snapshots_user
    ON views_snapshots(username, id DESC);
