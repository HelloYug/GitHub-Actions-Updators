# Instagram Profile Views Updater (3-Tier Adaptive Flow)

> Part of [**GitHub-Actions-Updators**](https://github.com/HelloYug/GitHub-Actions-Updators) — a modular collection of standalone, template-driven platform stats updaters. Built on the 3-tier adaptive caching & anti-ban pacing architecture from [**GramVault**](https://github.com/HelloYug/GramVault).

A completely standalone, metadata-only Instagram profile views tracker designed for scheduled **GitHub Actions** runs (every 3 days) and local execution. Downloads **zero video files** while balancing **SQLite caching**, **low request counts**, and **high accuracy**.

---

## How the 3-Tier Adaptive Architecture Works

```mermaid
flowchart TD
    A["Scheduled Run (Every 3 Days) / Manual Dispatch"] --> B{"Check database/views_cache.db"}
    B -->|Cold Cache: 0 rows| C["Phase 1: Cold Seed (up to 180 posts or full --mode baseline)"]
    B -->|Warm Cache: has rows| D["Phase 2: 30-Day Smart Delta (stops once cached & > 30d old)"]
    C --> E["Upsert (shortcode, MAX(old, new) views) to SQLite"]
    D --> E
    E --> F["Phase 3: Refresh Top-10 Stale Viral Reels (> 14d old)"]
    F --> G{"Baseline Complete?"}
    G -->|Yes| H["Total Views = 100% Exact SQLite Sum"]
    G -->|Partial| I["Total Views = Exact Cached + TrimmedMean10% * Est. Unseen Videos"]
    H --> J["Save Snapshot + Write output.json + Commit Cache"]
    I --> J
```

### Why This Balances Everything
1. **Caching:** Every video's `(shortcode, views, likes, posted_at, last_updated_at)` is persisted in `database/views_cache.db` (committed cleanly as a single SQLite file across GitHub Actions runs). `MAX(old_views, new_views)` prevents temporary anonymous `0`-view glitches from overwriting real cached counts.
2. **Request Safety:** Reads `play_count` directly from the Reels tab GraphQL pages (12 Reels per 1 HTTP request, zero `.mp4` downloads, zero per-Reel calls). Routine 3-day refreshes stop automatically at the 30-day cached boundary (~2–5 requests per profile).
3. **Accuracy:** Captures new Reels, actively growing recent Reels (0–30 days), and long-tail viral Reels (top 10 stale virals every 14 days). If only partially seeded, estimates the unseen tail via **Video-Ratio × 10% Trimmed Mean** and reports exact `coverage_pct`.

---

## Setup & Usage (Quick Start)

This updater ships **clean with no hardcoded creators or database files**. `creators.json` starts as `[]`, so scheduled workflows and `run_all.py` will gracefully `[SKIPPED]` it until you add your own target accounts.

### 1. Add Your Target Creators
Copy `creators.example.json` to `creators.json` (or edit `creators.json` directly) and add one or more Instagram accounts:
```json
[
    {
        "id": 1,
        "name": "Your Creator Name",
        "username": "instagram_username"
    }
]
```
> Use the handle without `@`. You can add multiple entries in the array.

### 2. Configure `IG_SESSION_ID` (Optional, Recommended)
Instagram often hides `play_count` or redirects anonymous requests to a login wall (especially from GitHub Actions IPs). Using a **dedicated burner Instagram account** avoids this:

1. Log into a **burner Instagram account** in Chrome/Edge.
2. Open DevTools (`F12`) → **Application** → **Cookies** → `https://www.instagram.com`.
3. Copy the value of the `sessionid` cookie.
4. **For GitHub Actions:** Go to your repo **Settings → Secrets and variables → Actions → New repository secret**, name it **`IG_SESSION_ID`**, and paste the value.
5. **For Local Runs:** Set it in your shell before running (never commit cookies or `.env` files):
   - PowerShell: `$env:IG_SESSION_ID="your_session_id"`
   - Bash/macOS/Linux: `export IG_SESSION_ID="your_session_id"`

### 3. Run Locally
```bash
cd instagram-views-updater
pip install -r requirements.txt

# Auto mode (cold seed on first run, 30-day delta on subsequent runs)
python update.py

# Recommended first-time 100% exact baseline scan
python update.py --mode baseline

# Refresh only top stale viral reels
python update.py --mode longtail

# Instant offline report from SQLite (0 network requests)
python update.py --mode cached

# Test a single username without modifying creators.json or output.json
python update.py --username <instagram_username> --mode auto
```
On the first run with configured creators, `database/views_cache.db` and `output.json` are generated automatically.

### 4. Enable via GitHub Actions (Template)
Copy the workflow template into `.github/workflows/`:
```bash
cp templates/update-instagram-views.example.yml .github/workflows/update-instagram-views.yml
```
- Runs automatically **every 3 days** (`0 2 */3 * *`).
- For your first run, trigger it manually via **Actions → Update Instagram Views → Run workflow** and select **`baseline`** (or `auto`) to seed the cache.
- Automatically commits updated `instagram-views-updater/output.json` and `instagram-views-updater/database/views_cache.db` whenever data changes.

---

## Related Project: GramVault

Looking for more than metadata-only view counts? Check out [**GramVault**](https://github.com/HelloYug/GramVault) — the full local-first Instagram Media Archiver, Textual TUI, and 100% offline creator data kit featuring SQLite resume, anti-ban pacing, 3-tier fallback, and brand palette & brief exports.
