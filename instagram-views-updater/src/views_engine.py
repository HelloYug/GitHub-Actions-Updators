"""
3-Tier Adaptive Instagram Profile Views Engine (Metadata-Only, Zero Video Downloads).
Adapted from GramVault: https://github.com/HelloYug/GramVault

Balances Caching, Request Safety, and Accuracy:
  - Phase 1 (Cold Seed / Baseline): Metadata-only pagination of Reels & Posts
    (12 items per GraphQL page, zero .mp4 downloads). Checkpointed to SQLite per item.
  - Phase 2 (Routine 2-3 Day Delta): Smart early-stop at the 30-day Hot Window
    once posts are both already cached AND older than `hot_window_days`.
  - Phase 3 (Periodic Long-Tail Maintenance): Refreshes only the Top-N highest-viewed
    cold reels whose `last_updated_at` exceeds `longtail_stale_days`.
  - Tail Estimation (when partially seeded): Uses Video-Ratio + 10% Trimmed Mean
    only for unseen older videos, reporting exact `coverage_pct`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import instaloader
from instaloader.exceptions import (
    ConnectionException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    ProfileNotExistsException,
    TooManyRequestsException,
)
from instaloader.nodeiterator import NodeIterator

from src.cache_db import ViewsCacheDB, utc_now_iso
from src.config import ViewsConfig
from src.rate_limiter import RateLimitHitError, ViewsRateLimiter

logger = logging.getLogger("instagram-views-updater")

# Reels tab GraphQL doc_id (matches instaloader 4.14+ Profile.get_reels)
_REELS_TAB_DOC_ID = "7845543455542541"


def format_compact_number(value: int) -> str:
    """Format an integer compactly (e.g., 12450320 -> '12.5M', 84200 -> '84.2K')."""
    sign = "-" if value < 0 else ""
    n = abs(int(value))
    if n >= 1_000_000_000:
        return f"{sign}{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{sign}{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{sign}{n / 1_000:.1f}K"
    return f"{sign}{n}"


def compute_trimmed_mean(values: List[int], trim_fraction: float = 0.10) -> float:
    """
    Compute a two-sided trimmed mean (drops top and bottom `trim_fraction` outliers)
    so 1-2 viral Reels do not distort the baseline estimate for unseen older videos.
    """
    clean = sorted(int(v) for v in values if v is not None and v >= 0)
    if not clean:
        return 0.0
    n = len(clean)
    cut = int(n * trim_fraction)
    if cut * 2 >= n:
        return sum(clean) / float(n)
    trimmed = clean[cut : n - cut]
    return sum(trimmed) / float(len(trimmed))


def _is_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, TooManyRequestsException):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "too many requests", "please wait a few minutes", "rate limit"))


def _is_login_wall_error(exc: Exception) -> bool:
    if isinstance(exc, (LoginRequiredException, PrivateProfileNotFollowedException)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("login required", "redirected to login", "/accounts/login", "401 unauthorized"))


@dataclass
class ViewsReport:
    username: str
    mode_used: str
    exact_cached_views: int = 0
    estimated_unseen_views: int = 0
    total_views: int = 0
    views_growth: int = 0
    cached_video_count: int = 0
    estimated_video_count: int = 0
    profile_mediacount: int = 0
    video_ratio: float = 1.0
    avg_views: int = 0
    trimmed_mean_views: int = 0
    coverage_pct: float = 0.0
    baseline_complete: bool = False
    requests_made: int = 0
    top_reels: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    last_updated: str = field(default_factory=utc_now_iso)


class InstagramViewsEngine:
    """Metadata-only 3-tier views tracker with SQLite caching and tail estimation."""

    def __init__(self, config: ViewsConfig, db: ViewsCacheDB) -> None:
        self.config = config
        self.db = db
        self.limiter = ViewsRateLimiter(config)
        self.loader = self._build_loader()

    def _build_loader(self) -> instaloader.Instaloader:
        loader = instaloader.Instaloader(
            sleep=False,
            user_agent=self.config.user_agent,
            download_pictures=False,
            download_videos=False,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            max_connection_attempts=1,
            request_timeout=float(self.config.request_timeout),
            quiet=True,
        )
        if self.config.session_id_cookie:
            cleaned = unquote(self.config.session_id_cookie.strip().strip('"').strip("'"))
            if cleaned:
                loader.context._session.cookies.set(
                    "sessionid", cleaned, domain=".instagram.com", path="/"
                )
                logged_user = loader.test_login()
                if logged_user:
                    loader.context.username = logged_user
                    logger.info("Authenticated burner session as @%s", logged_user)
                else:
                    logger.warning(
                        "IG_SESSION_ID provided but test_login() failed — continuing anonymously."
                    )
        return loader

    # ------------------------------------------------------------------
    # Lightweight Reels Tab Iterator (12 Reels per 1 HTTP Request!)
    # ------------------------------------------------------------------
    def _iter_reels_tab_raw(self, profile: instaloader.Profile) -> NodeIterator:
        """
        Paginate the Reels/Clips tab reading `node['media']` directly (12 Reels per
        request, ZERO per-reel Post.from_shortcode() calls).
        """
        return NodeIterator(
            context=self.loader.context,
            edge_extractor=lambda d: d["data"]["xdt_api__v1__clips__user__connection_v2"],
            node_wrapper=lambda n: n.get("media", n),
            query_variables={
                "data": {
                    "page_size": 12,
                    "include_feed_video": True,
                    "target_user_id": str(profile.userid),
                }
            },
            query_referer=f"https://www.instagram.com/{profile.username}/",
            is_first=instaloader.Profile._make_is_newest_checker(),
            doc_id=_REELS_TAB_DOC_ID,
            query_hash=None,
        )

    @staticmethod
    def _extract_raw_reel_fields(media: Dict[str, Any]) -> Optional[Tuple[str, int, int, str]]:
        code = media.get("code") or media.get("shortcode")
        if not code:
            return None
        views = int(media.get("play_count") or media.get("view_count") or 0)
        likes = int(media.get("like_count") or 0)
        ts = media.get("taken_at")
        posted_at = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
            if ts
            else ""
        )
        return str(code), views, likes, posted_at

    @staticmethod
    def _extract_post_fields(post: instaloader.Post) -> Tuple[str, bool, str, int, int, str]:
        node = getattr(post, "_node", None) or {}
        is_video = bool(post.is_video)
        typename = node.get("__typename") or getattr(post, "typename", "") or ""
        is_carousel = typename == "GraphSidecar"
        product_type = (node.get("product_type") or "").lower()
        is_reel = bool(is_video and not is_carousel and product_type in ("clips", ""))
        category = "reels" if is_reel else ("videos" if is_video else "posts")

        raw_views = (
            node.get("video_play_count")
            or node.get("video_view_count")
            or node.get("play_count")
            or 0
        )
        views = int(raw_views or 0)
        likes = int(getattr(post, "likes", 0) or 0)
        dt = getattr(post, "date_utc", None)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            posted_at = dt.isoformat(timespec="seconds")
        else:
            posted_at = ""
        return post.shortcode, is_video, category, views, likes, posted_at

    # ------------------------------------------------------------------
    # Phase 1 / Phase 2: Scan Reels Tab & Posts Grid
    # ------------------------------------------------------------------
    def _scan_reels_tab(
        self,
        profile: instaloader.Profile,
        *,
        max_items: Optional[int],
        stop_on_cold_cached: bool,
        known_shortcodes: set[str],
    ) -> Tuple[int, int, bool]:
        """
        Scan the Reels tab for exact `play_count` values.
        Returns (reels_seen, requests_estimated, reached_end_of_feed).
        """
        username = profile.username.lower()
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=self.config.hot_window_days)
        seen = 0
        requests_est = 0
        reached_end = False

        try:
            iterator = self._iter_reels_tab_raw(profile)
        except Exception as exc:
            logger.debug("Reels tab iterator init failed for @%s: %s", username, exc)
            return 0, 0, False

        while max_items is None or seen < max_items:
            try:
                media = next(iterator)
                self.limiter.reset_backoff()
            except StopIteration:
                reached_end = True
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.limiter.handle_rate_limit(str(exc))
                    continue
                if _is_login_wall_error(exc):
                    logger.warning("Reels tab hit login wall for @%s after %d reels.", username, seen)
                    break
                logger.warning("Reels tab stopped early for @%s: %s", username, exc)
                break

            seen += 1
            if seen % 12 == 1:
                requests_est += 1
                if seen > 1:
                    self.limiter.sleep_between_pages()

            extracted = self._extract_raw_reel_fields(media)
            if not extracted:
                continue
            code, views, likes, posted_at = extracted

            self.db.upsert_video_view(
                shortcode=code,
                username=username,
                content_type="reels",
                views=views,
                likes=likes,
                posted_at=posted_at,
                source="reels_tab",
            )

            # Phase 2 Smart Early-Stop: stop once past min_delta_items, already cached, and older than hot_window_days
            if stop_on_cold_cached and seen >= self.config.min_delta_items and code in known_shortcodes:
                if posted_at:
                    try:
                        post_dt = datetime.fromisoformat(posted_at)
                        if post_dt < cutoff_dt:
                            logger.info(
                                "Reached 30-day cached boundary on Reels tab for @%s at %d items.",
                                username,
                                seen,
                            )
                            break
                    except ValueError:
                        pass

        return seen, requests_est, reached_end

    def _scan_posts_grid(
        self,
        profile: instaloader.Profile,
        *,
        max_items: Optional[int],
        stop_on_cold_cached: bool,
        known_shortcodes: set[str],
    ) -> Tuple[int, int, int, bool]:
        """
        Scan main profile grid (`get_posts()`) to:
          1) Capture video/reel ratio (videos / total_posts) for accurate tail estimation
          2) Capture legacy feed videos & fallback views if Reels tab wasn't accessible
        Returns (posts_seen, videos_seen, requests_estimated, reached_end_of_feed).
        """
        username = profile.username.lower()
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=self.config.hot_window_days)
        posts_seen = 0
        videos_seen = 0
        requests_est = 0
        reached_end = False

        posts_iter = profile.get_posts()
        while max_items is None or posts_seen < max_items:
            try:
                post = next(posts_iter)
                self.limiter.reset_backoff()
            except StopIteration:
                reached_end = True
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.limiter.handle_rate_limit(str(exc))
                    continue
                if _is_login_wall_error(exc):
                    logger.warning("Posts grid hit login wall for @%s after %d posts.", username, posts_seen)
                    break
                logger.warning("Posts grid stopped early for @%s: %s", username, exc)
                break

            posts_seen += 1
            if posts_seen % 12 == 1:
                requests_est += 1
                if posts_seen > 1:
                    self.limiter.sleep_between_pages()

            code, is_video, category, views, likes, posted_at = self._extract_post_fields(post)
            if is_video:
                videos_seen += 1
                self.db.upsert_video_view(
                    shortcode=code,
                    username=username,
                    content_type=category,
                    views=views,
                    likes=likes,
                    posted_at=posted_at,
                    source="posts_grid",
                )

            if stop_on_cold_cached and posts_seen >= self.config.min_delta_items:
                if (not is_video or code in known_shortcodes) and posted_at:
                    try:
                        post_dt = datetime.fromisoformat(posted_at)
                        if post_dt < cutoff_dt:
                            logger.info(
                                "Reached 30-day cached boundary on Posts grid for @%s at %d items.",
                                username,
                                posts_seen,
                            )
                            break
                    except ValueError:
                        pass

        return posts_seen, videos_seen, requests_est, reached_end

    # ------------------------------------------------------------------
    # Phase 3: Periodic Long-Tail Viral Refresh
    # ------------------------------------------------------------------
    def _refresh_longtail_virals(self, username: str) -> int:
        """Refresh Top-N highest-viewed cold videos whose cache entry is stale."""
        stale = self.db.get_stale_viral_videos(
            username,
            top_n=self.config.longtail_top_n,
            stale_days=self.config.longtail_stale_days,
        )
        if not stale:
            return 0

        logger.info("Refreshing %d stale viral video(s) for @%s...", len(stale), username)
        requests_made = 0
        for idx, row in enumerate(stale):
            if idx > 0:
                self.limiter.sleep_between_items()
            try:
                post = instaloader.Post.from_shortcode(self.loader.context, row["shortcode"])
                requests_made += 1
                self.limiter.reset_backoff()
                _, _, category, views, likes, posted_at = self._extract_post_fields(post)
                self.db.upsert_video_view(
                    shortcode=row["shortcode"],
                    username=username,
                    content_type=category,
                    views=views,
                    likes=likes,
                    posted_at=posted_at,
                    source="longtail_refresh",
                )
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.limiter.handle_rate_limit(str(exc))
                    continue
                if _is_login_wall_error(exc):
                    logger.warning("Long-tail refresh hit login wall for @%s.", username)
                    break
                logger.warning("Failed refreshing viral %s: %s", row["shortcode"], exc)

        if requests_made > 0:
            self.db.upsert_profile_meta(username=username, mark_longtail_now=True)
        return requests_made

    # ------------------------------------------------------------------
    # Public Entrypoint: Run Adaptive Tracker for a Creator
    # ------------------------------------------------------------------
    def track_profile(self, username: str) -> ViewsReport:
        clean_user = username.strip().lstrip("@").lower()
        mode = self.config.mode.lower()
        notes: List[str] = []
        requests_made = 0

        existing_meta = self.db.get_profile_meta(clean_user)
        known_shortcodes = self.db.get_known_shortcodes(clean_user)
        prev_snapshot = self.db.get_previous_snapshot(clean_user)

        # Offline cached mode (0 requests)
        if mode == "cached":
            return self._build_report(
                username=clean_user,
                mode_used="cached",
                requests_made=0,
                prev_snapshot=prev_snapshot,
                notes=["Computed offline from SQLite cache (0 network requests)."],
            )

        # Resolve effective mode for 'auto'
        is_cold = len(known_shortcodes) == 0
        effective_mode = mode
        if mode == "auto":
            effective_mode = "cold_seed" if is_cold else "delta"

        # Fetch profile header (1 request)
        try:
            profile = instaloader.Profile.from_username(self.loader.context, clean_user)
            requests_made += 1
        except ProfileNotExistsException as exc:
            raise ValueError(f"Profile '@{clean_user}' does not exist.") from exc
        except (PrivateProfileNotFollowedException, LoginRequiredException) as exc:
            raise PermissionError(
                f"Profile '@{clean_user}' is private or requires IG_SESSION_ID."
            ) from exc

        if profile.is_private and (
            not self.loader.context.is_logged_in or not profile.followed_by_viewer
        ):
            raise PermissionError(
                f"@{profile.username} is a PRIVATE account. Set IG_SESSION_ID for a burner account that follows it."
            )

        mediacount = int(profile.mediacount or 0) if isinstance(profile.mediacount, int) else 0
        followers = int(profile.followers or 0) if isinstance(profile.followers, int) else 0
        self.db.upsert_profile_meta(
            username=clean_user,
            full_name=profile.full_name or "",
            followers=followers,
            profile_mediacount=mediacount,
        )

        try:
            if effective_mode == "baseline":
                # Phase 1 Full Exact Baseline (Reels tab + Posts grid)
                _, r_req, reels_end = self._scan_reels_tab(
                    profile,
                    max_items=None,
                    stop_on_cold_cached=False,
                    known_shortcodes=known_shortcodes,
                )
                requests_made += r_req
                p_seen, v_seen, p_req, posts_end = self._scan_posts_grid(
                    profile,
                    max_items=None,
                    stop_on_cold_cached=False,
                    known_shortcodes=known_shortcodes,
                )
                requests_made += p_req
                ratio = (v_seen / float(p_seen)) if p_seen > 0 else 1.0
                self.db.upsert_profile_meta(
                    username=clean_user,
                    estimated_video_ratio=ratio,
                    baseline_complete=(posts_end or reels_end),
                    mark_baseline_now=True,
                )
                notes.append(
                    f"Full baseline scan ({p_seen} posts, {v_seen} videos; complete={posts_end or reels_end})."
                )

            elif effective_mode == "cold_seed":
                # Bounded cold seed (auto first run)
                limit = self.config.auto_cold_seed_limit
                _, r_req, reels_end = self._scan_reels_tab(
                    profile,
                    max_items=limit,
                    stop_on_cold_cached=False,
                    known_shortcodes=known_shortcodes,
                )
                requests_made += r_req
                p_seen, v_seen, p_req, posts_end = self._scan_posts_grid(
                    profile,
                    max_items=limit,
                    stop_on_cold_cached=False,
                    known_shortcodes=known_shortcodes,
                )
                requests_made += p_req
                ratio = (v_seen / float(p_seen)) if p_seen > 0 else 1.0
                complete = posts_end or (mediacount > 0 and p_seen >= mediacount)
                self.db.upsert_profile_meta(
                    username=clean_user,
                    estimated_video_ratio=ratio,
                    baseline_complete=complete,
                    mark_baseline_now=complete,
                )
                notes.append(
                    f"Initial cold seed ({p_seen} posts scanned, video ratio={ratio:.2f})."
                )

            elif effective_mode == "delta":
                # Phase 2: 30-day smart delta refresh
                r_seen, r_req, _ = self._scan_reels_tab(
                    profile,
                    max_items=self.config.max_delta_items,
                    stop_on_cold_cached=True,
                    known_shortcodes=known_shortcodes,
                )
                requests_made += r_req
                # If Reels tab returned 0 (e.g., anonymous restriction), fall back to Posts grid delta
                if r_seen == 0:
                    p_seen, v_seen, p_req, _ = self._scan_posts_grid(
                        profile,
                        max_items=self.config.max_delta_items,
                        stop_on_cold_cached=True,
                        known_shortcodes=known_shortcodes,
                    )
                    requests_made += p_req
                    if p_seen > 0 and existing_meta and not existing_meta.get("baseline_complete"):
                        self.db.upsert_profile_meta(
                            username=clean_user,
                            estimated_video_ratio=(v_seen / float(p_seen)),
                        )
                    notes.append(f"30-day delta refresh via posts grid ({p_seen} posts checked).")
                else:
                    notes.append(f"30-day delta refresh via Reels tab ({r_seen} reels checked).")

                # Phase 3: Opportunistic long-tail viral refresh if due
                lt_reqs = self._refresh_longtail_virals(clean_user)
                if lt_reqs > 0:
                    requests_made += lt_reqs
                    notes.append(f"Refreshed {lt_reqs} stale viral reel(s).")

            elif effective_mode == "longtail":
                lt_reqs = self._refresh_longtail_virals(clean_user)
                requests_made += lt_reqs
                notes.append(f"Long-tail maintenance refreshed {lt_reqs} stale viral reel(s).")

        except RateLimitHitError as exc:
            notes.append(f"Paused early due to rate limit (partial cache saved): {exc}")
            logger.warning("%s", exc)

        report = self._build_report(
            username=clean_user,
            mode_used=effective_mode,
            requests_made=requests_made,
            prev_snapshot=prev_snapshot,
            notes=notes,
        )
        self.db.record_snapshot(
            username=clean_user,
            mode=effective_mode,
            exact_cached_views=report.exact_cached_views,
            estimated_unseen_views=report.estimated_unseen_views,
            total_views=report.total_views,
            cached_video_count=report.cached_video_count,
            estimated_video_count=report.estimated_video_count,
            profile_mediacount=report.profile_mediacount,
            coverage_pct=report.coverage_pct,
            requests_made=requests_made,
        )
        return report

    def _build_report(
        self,
        *,
        username: str,
        mode_used: str,
        requests_made: int,
        prev_snapshot: Optional[Dict[str, Any]],
        notes: List[str],
    ) -> ViewsReport:
        meta = self.db.get_profile_meta(username) or {}
        rows = self.db.get_video_views(username)

        mediacount = int(meta.get("profile_mediacount") or 0)
        video_ratio = float(meta.get("estimated_video_ratio") or 1.0)
        baseline_complete = bool(meta.get("baseline_complete"))

        cached_count = len(rows)
        view_values = [int(r["views"] or 0) for r in rows]
        nonzero_views = [v for v in view_values if v > 0]
        exact_cached_views = sum(view_values)

        avg_views = int(sum(nonzero_views) / len(nonzero_views)) if nonzero_views else 0
        trimmed_mean = compute_trimmed_mean(
            nonzero_views if nonzero_views else view_values,
            trim_fraction=self.config.trim_fraction,
        )

        # Estimate unseen older videos ONLY if baseline is not yet 100% complete
        if baseline_complete or mediacount == 0:
            est_total_videos = cached_count
            unseen_videos = 0
            estimated_unseen_views = 0
            coverage_pct = 100.0 if cached_count > 0 else 0.0
        else:
            est_total_videos = max(cached_count, int(round(mediacount * video_ratio)))
            unseen_videos = max(0, est_total_videos - cached_count)
            estimated_unseen_views = int(round(unseen_videos * trimmed_mean))
            coverage_pct = (
                round((cached_count / float(est_total_videos)) * 100.0, 2)
                if est_total_videos > 0
                else 0.0
            )

        total_views = exact_cached_views + estimated_unseen_views
        prev_total = int(prev_snapshot["total_views"]) if prev_snapshot else total_views
        growth = total_views - prev_total

        top_sorted = sorted(rows, key=lambda r: (int(r["views"] or 0), int(r["likes"] or 0)), reverse=True)[:5]
        top_reels = [
            {
                "shortcode": r["shortcode"],
                "url": f"https://www.instagram.com/reel/{r['shortcode']}/",
                "views": int(r["views"] or 0),
                "likes": int(r["likes"] or 0),
                "posted_at": r["posted_at"],
            }
            for r in top_sorted
        ]

        return ViewsReport(
            username=username,
            mode_used=mode_used,
            exact_cached_views=exact_cached_views,
            estimated_unseen_views=estimated_unseen_views,
            total_views=total_views,
            views_growth=growth,
            cached_video_count=cached_count,
            estimated_video_count=est_total_videos,
            profile_mediacount=mediacount,
            video_ratio=round(video_ratio, 3),
            avg_views=avg_views,
            trimmed_mean_views=int(round(trimmed_mean)),
            coverage_pct=coverage_pct,
            baseline_complete=baseline_complete,
            requests_made=requests_made,
            top_reels=top_reels,
            notes=notes,
        )
