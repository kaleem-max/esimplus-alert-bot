# `esimplus-alert-bot` — Zero-Latency Serverless SMS Drop Monitor

[![CI](https://img.shields.io/github/actions/workflow/status/kaleem-max/esimplus-alert-bot/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/kaleem-max/esimplus-alert-bot/actions/workflows/ci.yml)
[![Monitor](https://img.shields.io/github/actions/workflow/status/kaleem-max/esimplus-alert-bot/monitor.yml?branch=main&style=flat-square&label=Monitor)](https://github.com/kaleem-max/esimplus-alert-bot/actions/workflows/monitor.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

Zero-cost (`$0/month`), sub-minute serverless monitor for `esimplus.me` temporary phone number rotations powered by a decoupled Cloudflare Workers scheduler, a 3-runner GitHub Actions fresh-IP Python relay, Next.js App Router RSC Flight parsing, a strike-window live JSON oracle (`paid_oracle.py`), staggered localized ISR mirrors, and `ntfy.sh` mobile push notifications.

---

## Architecture

```mermaid
flowchart LR
    CF["Cloudflare Worker<br/>esim-cf-trigger<br/>(00:02–20:02 UTC Drop Cron + 5h Watchdog)"] -->|"0-jitter workflow_dispatch"| Relay["GitHub Actions 3-Runner Fresh-IP Relay<br/>(concurrency: esim-monitor)"]
    Relay --> Engine["monitor.py<br/>(3-Tier Fetcher + Priority Streaming + 4 Anti-Spam Shields)"]
    Engine --> Routes["9 English RSC Routes + 2 Staggered Drop-Window Mirrors<br/>(main, US, CA, GB, AU, PL, FI, NL, BR + fr-main, pt-us)"]
    Engine --> Oracle["paid_oracle.py (Door 4 Fast-Lane)<br/>(:03:25–:07:30 UTC Paid-Diff -> Uncached Live Oracle)"]
    Engine --> State["state/seen.json<br/>(60-day live-safe pruning, 0-dup canonical keys)"]
    State -.->|"GET /health & 5h Watchdog"| CF
    Engine -->|"PKT Alert + 3 Action Buttons"| Ntfy["ntfy.sh Mobile Push"]
    CF -.->|"Watchdog / Dispatch Alerts"| Ntfy
```

---

## Monitored Routes, Fast-Lane Oracle & Freshness Architecture

`esimplus-alert-bot` combines **three live-verified detection layers** inside every 4-hour drop window (`00/04/08/12/16/20 UTC`) while keeping off-hour safety sweeps lightweight on the 9 core English routes:

1. **9 Core English RSC Routes (`?_rsc`, ~174–195 KB vs. 444 KB HTML):** Priority-ordered parallel streaming (`united-states`, `canada`, `united-kingdom`, `australia`, `main` ahead of secondary EU/BR routes), capturing all live lines—including the featured `#1` US number omitted from the HTML card grid—plus exact UTC `createdAt` and origin `renderedAt` timestamps.
2. **Door 4 Strike-Window Paid-Diff → Uncached Live Oracle (`paid_oracle.py`):** Runs in an isolated daemon thread with dedicated Chrome HTTP/2 sessions during `:02:00–:07:30 UTC` drop hours. Captures a fast parallel pre-drop baseline across 7 uncached non-US storefronts (`GB, CA, FI, AU, PL, NL, BR`), holds until `:03:25 UTC`, and diffs vanished DIDs against the uncached `/api/sms-receiver/{digits}/sms?perPage=1` JSON oracle with prefix-affinity sorting, fair per-country caps (`3`/country/pass, `21`/pass, `60`/window), `sms_total <= 25` freshness filtering, `< 50 ms` event-driven main-thread wake-up, and an automatic `403`/`429` circuit breaker.
3. **Door 1 Staggered Drop-Window Locale Mirrors (`fr-main`, `pt-us`):** Polls `/fr/temporary-numbers?_rsc` and `/pt/temporary-numbers/united-states?_rsc` staggered `±30s` out of phase with English `main`/`united-states` (strictly non-fatal, canonical English inbox URLs, shared deduplication).

| Priority (`ntfy`) | Countries | Status |
| :---: | :--- | :--- |
| `5` *(Urgent)* | 🇺🇸 USA (`united-states`, `+1`) | Core high-frequency route |
| `4` *(High)* | 🇨🇦 Canada (`+1`), 🇬🇧 UK (`+44`), 🇦🇺 Australia (`+61`), 🇵🇱 Poland (`+48`), 🇫🇮 Finland (`+358`), 🇳🇱 Netherlands (`+31`) | Active rotating routes |
| `3` *(Normal)* | 🇧🇷 Brazil (`+55`) | Active rotating route |
| `4` *(Future-Proof)* | 🇸🇪 Sweden, 🇨🇭 Switzerland, 🇮🇹 Italy, 🇪🇪 Estonia, 🇱🇹 Lithuania | Allowlisted automatically on restock |

> **Strictly Excluded:** Puerto Rico (`PR`) and Israel (`IL`).

### 4 Anti-Spam Shields & Reliability Engineering
1. **Hard 6-Hour Freshness Gate (`MAX_ALERT_AGE_HOURS = 6`):** Old or unparseable numbers are silently recorded into `state/seen.json` without alerting.
2. **Live-Safe 60-Day Pruning (`allow_prune` Guard):** Prunes entries older than 60 days only when all monitored routes succeed cleanly and never removes currently live numbers.
3. **8-Alert Burst Cap (`MAX_ALERTS_PER_SWEEP = 8`):** Caps single-sweep notifications to the top `8` newest lines (dispatched oldest-to-newest so the newest lands on top) while saving `100%` of discovered numbers.
4. **3-Runner Fresh-IP Relay, Priority Streaming & ISR `STALE` Double-Tap:** Submits due routes in priority order (`united-states`, `canada`, `united-kingdom`, `australia`, `main` ahead of secondary EU/BR routes), streams `ntfy.sh` alerts immediately as each route finishes (`as_completed`), enforces datetime-monotonic `newestUS` tracking against stale multi-pod timestamps, double-taps `3.0s` after any `x-nextjs-cache: STALE` response, and hands off remaining drop-window minutes to a fresh Azure runner IP if both critical routes (`main`, `united-states`) hit Cloudflare `403`.

---

## Cloudflare Worker Schedule & Watchdog (`cf-trigger/`)

Uses **strictly 2 Cron Triggers** on Cloudflare's Free tier (`0` npm dependencies):

| Schedule (UTC) | Responsibility | Guardrails |
| :--- | :--- | :--- |
| `2 0,4,8,12,16,20 * * *` | Dispatches 42-minute `drop-window` loops aligned to `esimplus.me`'s 4-hour rotation clock | Pre-checks active GitHub runs to prevent duplicate queuing |
| `25 2,6,10,14,18,22 * * *` | Runs 5-hour Dead-Man's-Switch Watchdog + off-hour `single` safety sweep | Alerts via `ntfy.sh` if `state/seen.json` is stale (`> 5h`) or last 2 runs failed/cancelled |

- **`GET /health`** *(public, `Cache-Control: no-store`, `X-Robots-Tag: noindex, nofollow`)*: Reports `ok`, `stale`, `newestUS`, `seededCount`, `hoursSinceLastSuccess`, and `lastWorkflowRun`.
- **`POST /trigger` & `POST /test-alert`** *(admin, constant-time SHA-256 Bearer auth)*: On-demand manual sweeps and realistic `[TEST]` 3-button alert previews.

---

## Repository Structure

```text
esimplus-alert-bot/
├── .github/
│   ├── actions/run-monitor/action.yml  # Composite setup, monitor run, and 3-retry state push
│   └── workflows/
│       ├── ci.yml                      # Automated Python + Cloudflare Worker unit tests
│       └── monitor.yml                 # 3-job fresh-IP relay workflow (timeout: 48m)
├── cf-trigger/
│   ├── src/index.js                    # Zero-dependency Cloudflare Worker (2 crons, watchdog, /health)
│   ├── .dev.vars.example               # Local Wrangler secret template
│   └── wrangler.jsonc                  # Worker config, observability, and UTC cron triggers
├── state/
│   └── seen.json                       # Deduplication store (public phone metadata only)
├── tests/
│   ├── test_cf_trigger.mjs             # Node.js 22+ native unit tests for cf-trigger Worker (9 tests)
│   ├── test_fastlane.py                # Unit & regression tests for Door 4 Oracle & Door 1 Mirrors (8 tests)
│   └── test_parser.py                  # Python unit tests for RSC parser, streaming & shields (21 tests)
├── config.py                           # Country allowlist, priorities, 9 EN + 2 mirror routes & Door 4 config
├── monitor.py                          # 3-tier fetcher, ISR scheduler, event-driven wake-up & ntfy dispatcher
├── paid_oracle.py                      # Isolated Door 4 strike-window paid-diff -> live JSON oracle watcher
├── requirements.txt                    # Minimal Python dependency (curl_cffi)
├── .env.example                        # Local environment variable template
└── LICENSE                             # MIT License
```

---

## Configuration & Local Testing

### Secrets Overview
- **GitHub Actions Secret:** `NTFY_TOPIC` (private `ntfy.sh` topic for push delivery).
- **Cloudflare Worker Secrets (`npx wrangler secret put`):** `GITHUB_PAT` (fine-grained single-repo PAT: Actions R/W, Contents R/O), `GITHUB_OWNER`, `ADMIN_TOKEN` (32-byte random Bearer token), `NTFY_TOPIC`.

```bash
# Verify live Worker health & trigger an authenticated test alert
curl -i <WORKER_URL>/health
curl -sS -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" <WORKER_URL>/test-alert
```

### Local Development & Unit Tests

```bash
# Install dependency
pip install -r requirements.txt

# Run Python unit tests
python -m unittest discover -s tests -v

# Run Cloudflare Worker unit tests (Node.js 22+)
node --test tests/test_cf_trigger.mjs

# Dry-run a single sweep locally (0 alerts, 0 state writes)
python monitor.py --mode single --dry-run
```

---

## Operational Scope

This tool polls publicly accessible pages at polite, ISR-aligned intervals (respecting the origin's 60-second `s-maxage=60` cache window) for personal notification workflows. It performs no authentication bypasses, challenge solving, or bulk message scraping.
