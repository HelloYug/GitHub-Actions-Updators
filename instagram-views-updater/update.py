"""
Standalone entry point for the Instagram Views Updater flow.
Adapted from GramVault: https://github.com/HelloYug/GramVault

Reads `creators.json`, runs the 3-tier adaptive views tracker (SQLite cached +
30-day smart delta + periodic long-tail viral refresh), and writes `output.json`
in the repository's standard stats format.

Usage:
    python update.py                        # Auto mode (cold seed -> 30-day delta)
    python update.py --mode baseline        # One-time full exact baseline scan
    python update.py --mode longtail        # Refresh stale top viral reels only
    python update.py --mode cached          # Offline report from SQLite (0 requests)
    python update.py --username natgeo      # Override creators.json for a single profile
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

# Ensure instagram-views-updater/ is on sys.path regardless of working directory
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.cache_db import ViewsCacheDB, utc_now_iso
from src.config import LOG_PATH, ViewsConfig
from src.views_engine import InstagramViewsEngine, ViewsReport, format_compact_number


def _configure_logging(verbose: bool = False) -> logging.Logger:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(str(LOG_PATH), encoding="utf-8"),
        ],
    )
    return logging.getLogger("instagram-views-updater")


def _load_creators(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"creators.json not found at {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("creators.json must contain a JSON array of creator objects.")
    return data


def _load_existing_output(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return {
                str(item.get("username", "")).lower(): item
                for item in rows
                if isinstance(item, dict) and item.get("username")
            }
    except Exception:
        pass
    return {}


def _format_output_entry(creator: Dict[str, Any], report: ViewsReport) -> Dict[str, Any]:
    growth_prefix = "+" if report.views_growth > 0 else ""
    return {
        "id": creator.get("id", 1),
        "name": creator.get("name", report.username),
        "username": report.username,
        "total_views": {
            "display": format_compact_number(report.total_views),
            "value": report.total_views,
        },
        "exact_cached_views": {
            "display": format_compact_number(report.exact_cached_views),
            "value": report.exact_cached_views,
        },
        "estimated_unseen_views": {
            "display": format_compact_number(report.estimated_unseen_views),
            "value": report.estimated_unseen_views,
        },
        "views_growth_since_last": {
            "display": f"{growth_prefix}{format_compact_number(report.views_growth)}",
            "value": report.views_growth,
        },
        "avg_views": {
            "display": format_compact_number(report.avg_views),
            "value": report.avg_views,
        },
        "trimmed_mean_views": {
            "display": format_compact_number(report.trimmed_mean_views),
            "value": report.trimmed_mean_views,
        },
        "cached_videos": report.cached_video_count,
        "estimated_total_videos": report.estimated_video_count,
        "profile_mediacount": report.profile_mediacount,
        "video_ratio": report.video_ratio,
        "coverage_pct": report.coverage_pct,
        "baseline_complete": report.baseline_complete,
        "mode_used": report.mode_used,
        "requests_made": report.requests_made,
        "top_reels": report.top_reels,
        "notes": report.notes,
        "last_updated": report.last_updated,
    }


def _save_output_atomic(path: Path, entries: List[Dict[str, Any]]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instagram-views-updater",
        description="3-Tier Adaptive Instagram Profile Views Updater (SQLite Cache + Smart Delta).",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "baseline", "delta", "longtail", "cached"),
        default="auto",
        help="Execution mode (default: auto).",
    )
    parser.add_argument(
        "--username",
        type=str,
        default=None,
        help="Optional single @username to run instead of creators.json.",
    )
    parser.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="Optional burner Instagram sessionid cookie (defaults to IG_SESSION_ID env var).",
    )
    parser.add_argument(
        "--seed-limit",
        type=int,
        default=None,
        help="Override cold seed post cap in auto mode (default: 180).",
    )
    parser.add_argument(
        "--hot-days",
        type=int,
        default=None,
        help="Hot window in days for routine delta stop condition (default: 30).",
    )
    parser.add_argument(
        "--on-rate-limit",
        choices=("exit", "backoff"),
        default="exit",
        help="Behavior on HTTP 429 (default: exit cleanly with partial cache saved).",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser


def main(argv: List[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logger = _configure_logging(verbose=args.verbose)

    config = ViewsConfig.from_env(
        mode=args.mode,
        session_id_cookie=args.session_id,
        auto_cold_seed_limit=args.seed_limit,
        hot_window_days=args.hot_days,
        rate_limit_strategy=args.on_rate_limit,
    )
    config.ensure_paths()

    if args.username:
        clean = args.username.strip().lstrip("@").lower()
        creators = [{"id": 1, "name": clean, "username": clean}]
    else:
        creators = _load_creators(config.creators_path)

    if not creators:
        logger.info(
            "No creators configured in %s. Copy creators.example.json to creators.json "
            "and add target usernames to begin tracking.",
            config.creators_path.name,
        )
        return 0

    valid_creators = [
        c for c in creators
        if isinstance(c, dict) and str(c.get("username", "")).strip().lstrip("@")
    ]
    if not valid_creators:
        msg = "[SKIPPED] Instagram Views Updater: No creators configured in creators.json."
        logger.warning(msg)
        print(msg)
        return 0

    existing_map = _load_existing_output(config.output_path)
    results: List[Dict[str, Any]] = []
    had_error = False

    with ViewsCacheDB(config.db_path) as db:
        engine = InstagramViewsEngine(config=config, db=db)

        for idx, creator in enumerate(valid_creators):
            username = str(creator.get("username", "")).strip().lstrip("@").lower()
            if not username:
                continue

            if idx > 0 and config.mode != "cached":
                engine.limiter.sleep_between_creators()

            logger.info("Updating views for @%s (mode=%s)...", username, config.mode)
            try:
                report = engine.track_profile(username)
                entry = _format_output_entry(creator, report)
                results.append(entry)
                logger.info(
                    "Done @%s -> Total: %s (%d exact + %d est, %.1f%% coverage, %d reqs)",
                    username,
                    entry["total_views"]["display"],
                    report.exact_cached_views,
                    report.estimated_unseen_views,
                    report.coverage_pct,
                    report.requests_made,
                )
            except Exception as exc:
                had_error = True
                logger.error("Failed @%s: %s", username, exc)
                # Preserve last known good output entry so 1 failure never wipes output.json
                if username in existing_map:
                    preserved = dict(existing_map[username])
                    preserved["last_error"] = str(exc)
                    preserved["last_attempt"] = utc_now_iso()
                    results.append(preserved)
                else:
                    results.append(
                        {
                            "id": creator.get("id", idx + 1),
                            "name": creator.get("name", username),
                            "username": username,
                            "status": "failed",
                            "reason": str(exc),
                            "last_updated": utc_now_iso(),
                        }
                    )

    if not args.username:
        _save_output_atomic(config.output_path, results)
        logger.info("Wrote %d creator record(s) to %s", len(results), config.output_path)
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))

    return 1 if (had_error and not results) else 0


if __name__ == "__main__":
    sys.exit(main())
