# eSIM Plus Zero-Latency Temporary Number Alert Bot

100% free ($0/month), 24/7 hands-off alert bot that monitors `esimplus.me/temporary-numbers` via Next.js App Router RSC payloads (`?_rsc`) and delivers instant push notifications with 3 one-tap Android actions (**Copy Local**, **Copy Full**, **Open Inbox**) via `ntfy.sh`.

## Architecture
- **Runtime:** GitHub Actions (Public Repo = unlimited free standard Linux runner minutes) — also runs locally or on Android Termux via `--mode daemon`.
- **Data Source:** Next.js App Router RSC Flight streams (`GET /temporary-numbers?_rsc` + 6 active country routes with `RSC: 1`), capturing **all 101 numbers** including the featured `#1` USA number omitted from the HTML card grid.
- **3-Tier Fetcher:** `curl_cffi` (Chrome TLS/H2) -> Python `urllib` -> lazy Playwright headless Chromium SSR fallback.
- **Low-Latency Tricks:** Parallel country route polling (eliminating 3–5 min main-page ISR lag for USA), ISR-expiry-locked drop-window polling (`renderedAt + 61.5s`), and a 2.5s **STALE Double-Tap** whenever `x-nextjs-cache: STALE` is seen.
- **Zero-Spam State:** First run seeds `state/seen.json` with one armed confirmation alert. Entries auto-prune after 14 days.

## Schedule (UTC)
- **Drop-Window Loops (42 min each):** Triggered at `23:55`, `03:55`, `07:55`, `11:55`, `15:55`, `19:55 UTC` to beat GitHub Actions cron jitter ahead of the 4-hour `00:03 / 04:03 / 08:03 / 12:03 / 16:03 / 20:03 UTC` drop cadence.
- **Off-Hour Heartbeat:** Single sweep at `:25` past non-drop hours.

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
