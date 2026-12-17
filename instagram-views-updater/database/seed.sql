-- ============================================================================
-- Instagram Views Updater - Idempotent Development Seed (DML ONLY)
-- ============================================================================

INSERT OR IGNORE INTO profile_meta (
    username, full_name, followers, profile_mediacount,
    estimated_video_ratio, baseline_complete,
    last_baseline_at, last_longtail_at, last_updated_at
) VALUES (
    'sample_creator', 'Sample Creator', 150000, 120,
    0.75, 0, '', '', '2026-12-17T00:00:00+00:00'
);

INSERT OR IGNORE INTO video_views (
    shortcode, username, content_type, views, likes,
    posted_at, source, first_seen_at, last_updated_at
) VALUES (
    'DEMO001', 'sample_creator', 'reels', 125000, 8400,
    '2026-12-10T10:00:00+00:00', 'reels_tab',
    '2026-12-17T00:00:00+00:00', '2026-12-17T00:00:00+00:00'
);
