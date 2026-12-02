# eSIM Plus Zero-Latency Temporary Number Alert Bot

100% free ($0/month), 24/7 hands-off alert bot that monitors `esimplus.me/temporary-numbers` via Next.js App Router RSC payloads (`?_rsc`) and delivers instant push notifications with 3 one-tap Android actions (**Copy Local**, **Copy Full**, **Open Inbox**) via `ntfy.sh`.

## Architecture
- **0-Jitter Scheduler & Watchdog (`cf-trigger/`):** Zero-dependency Cloudflare Worker (`esim-cf-trigger`) driving GitHub Actions via `workflow_dispatch` (`2026-03-10` REST API), exposing `GET /health`, protected `POST /test-alert` & `POST /trigger`, and running a 5-hour Dead-Man's-Switch watchdog. Talks ONLY to `api.github.com` and `ntfy.sh`.
- **Scraper Runtime:** GitHub Actions (Public Repo = unlimited free standard Linux runner minutes) — also runs locally or on Android Termux via `--mode daemon`.
- **Data Source:** Next.js App Router RSC Flight streams (`GET /temporary-numbers?_rsc` + 6 active country routes with `RSC: 1`), capturing **all 101 numbers** including the featured `#1` USA number omitted from the HTML card grid.
- **3-Tier Fetcher:** `curl_cffi` (Chrome TLS/H2) -> Python `urllib` -> lazy Playwright headless Chromium SSR fallback.
- **Low-Latency Tricks:** Parallel country route polling (eliminating 3–5 min main-page ISR lag for USA), ISR-expiry-locked drop-window polling (`renderedAt + 61.5s`), and a 2.5s **STALE Double-Tap** whenever `x-nextjs-cache: STALE` is seen.
- **Zero-Spam State:** First run seeds `state/seen.json` with one armed confirmation alert. Inactive entries auto-prune after 14 days (currently live numbers are never pruned).

## Schedule (UTC — Driven by Cloudflare Cron Triggers)
- **Drop-Window Loops (42 min each):** Triggered at exact `00:02`, `04:02`, `08:02`, `12:02`, `16:02`, `20:02 UTC` (`2 0,4,8,12,16,20 * * *`) — 0-second jitter right as eSIM Plus provisions each 4-hour batch.
- **Off-Hour Safety Sweep & Watchdog:** Triggered at `02:25`, `06:25`, `10:25`, `14:25`, `18:25`, `22:25 UTC` (`25 2,6,10,14,18,22 * * *`) — runs a single 7-route sweep and alerts if state is >5h stale or last 2 runs failed.

## Editing Monitored Countries (1-Line Change)
Edit `TARGET_COUNTRIES` in `config.py`. For example, to enable Puerto Rico alerts, uncomment:
```python
"puerto-rico": CountryConfig("PR", "Puerto Rico", "1", "pr", 4),
```

## Secret Configuration
Never hardcode your `ntfy.sh` topic in code. Store it as an encrypted GitHub Actions secret named `NTFY_TOPIC`:
```bash
gh secret set NTFY_TOPIC
```

## Local / Android Termux Usage
```bash
pip install -r requirements.txt
export NTFY_TOPIC="your-private-topic"
python monitor.py --mode single          # Single sweep
python monitor.py --mode daemon          # Continuous 24/7 loop
python monitor.py --mode single --dry-run
```
