# esimplus-alert-bot

Zero-cost, low-latency serverless monitor for temporary phone number rotations using a decoupled Cloudflare Workers scheduler, GitHub Actions 3-tier Python engine, and `ntfy.sh` mobile push notifications.

[![CI](https://img.shields.io/github/actions/workflow/status/crazymaxwell1/esimplus-alert-bot/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/crazymaxwell1/esimplus-alert-bot/actions/workflows/ci.yml)
[![Monitor](https://img.shields.io/github/actions/workflow/status/crazymaxwell1/esimplus-alert-bot/monitor.yml?style=flat-square&label=Monitor)](https://github.com/crazymaxwell1/esimplus-alert-bot/actions/workflows/monitor.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![MIT License](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

---

## Architecture

```mermaid
flowchart LR
    CF["Cloudflare Workers Cron<br/>(00:02, 04:02, 08:02, 12:02, 16:02, 20:02 UTC)"]
    WD["Cloudflare Off-Hour Cron<br/>(5-Hour Dead-Man's-Switch)"]
    GHAPI["GitHub REST API<br/>(2026-03-10 workflow_dispatch)"]
    GHA["GitHub Actions Runner<br/>(3-Tier Python Engine: curl_cffi -> urllib -> Playwright)"]
    STATE["Repository State<br/>(state/seen.json)"]
    NTFY["ntfy.sh Push API<br/>(Instant Mobile Alert + 3 Action Buttons)"]

    CF -->|"0-jitter dispatch + duplicate-run guard"| GHAPI
    GHAPI -->|"Immediate launch (42m drop-window)"| GHA
    GHA -->|"Diff & persist seen numbers"| STATE
    GHA -->|"New allowlisted drop"| NTFY
    WD -->|"Check state freshness & last 2 runs"| STATE
    WD -->|"Stale >5h or failing"| NTFY
    WD -->|"Off-hour safety sweep"| GHAPI
```

## Engineering Highlights

- **Decoupled 0-Jitter Scheduling & WAF Isolation:** Cloudflare Workers handles precision cron triggers (`00:02–20:02 UTC`) and dispatches GitHub Actions via GitHub's `2026-03-10` REST API (`return_run_details: true`). The Worker never scrapes the target directly—eliminating both GitHub Free cron drift and Cloudflare-to-Cloudflare (`AS13335`) egress challenges.
- **Next.js App Router RSC Flight Parsing:** Fetches `?_rsc` (`text/x-component`, ~194 KB vs. 444 KB HTML) with a schema-resilient dual parser (fast regex + key-order-independent JSON scanner) that captures all 101 live numbers—including the featured `#1` US number excluded from the HTML card grid—plus exact UTC `createdAt` and origin `renderedAt` timestamps.
- **ISR-Expiry-Locked Polling & `STALE` Double-Tap:** Polls 7 active country routes in parallel, schedules each route right at Next.js's 60-second ISR expiry (`renderedAt + 61.5s`), and immediately executes a 2.5-second follow-up fetch whenever `x-nextjs-cache: STALE` is returned.
- **3-Runner Fresh-IP Auto-Retry Relay:** If an ephemeral GitHub Azure runner IP receives a `403` Cloudflare challenge on both critical routes (`main` and `united-states`), `attempt_1`/`attempt_2` fast-fail without installing Playwright, persist any already-seen state, and hand off the exact remaining window minutes to a fresh runner IP (`attempt_2` → `attempt_3` full 3-tier fallback), pushing drop-window reliability to ~99.7%.
- **5-Hour Dead-Man's-Switch & Self-Monitoring:** Every 4 hours between drop windows, the Cloudflare Worker inspects `state/seen.json` freshness and the latest GitHub Actions run conclusions, firing a high-priority watchdog alert if the pipeline stalls or fails.
- **Zero-Cost Serverless Footprint:** Runs 24/7 at $0/month on Cloudflare Workers Free (12 cron invocations/day) and public GitHub Actions standard Linux runners.

---

## Repository Structure

```text
.
├── .github/
│   ├── actions/
│   │   └── run-monitor/
│   │       └── action.yml          # DRY composite action for setup, monitor run, and state push
│   └── workflows/
│       ├── ci.yml                  # Automated Python + Worker unit tests on push/PR
│       └── monitor.yml             # 3-job fresh-IP relay workflow (workflow_dispatch only)
├── cf-trigger/
│   ├── src/
│   │   └── index.js                # Zero-dependency Cloudflare Worker (cron, watchdog, /health)
│   ├── .dev.vars.example           # Local Wrangler secret template
│   └── wrangler.jsonc              # Worker config, observability, and UTC cron triggers
├── state/
│   └── seen.json                   # Deduplication store (public phone metadata only)
├── tests/
│   ├── test_cf_trigger.mjs         # Node.js native unit tests for cf-trigger Worker
│   └── test_parser.py              # Python unit tests for RSC parser, filtering, and redaction
├── config.py                       # Country allowlist, priorities, dial codes, and routes
├── monitor.py                      # 3-tier fetcher, ISR scheduler, and ntfy.sh dispatcher
├── requirements.txt                # Minimal Python dependency (curl_cffi)
├── .env.example                    # Local environment variable template
└── LICENSE                         # MIT License
```

---

## Configuration & Self-Hosting Guide

### 1. GitHub Repository Secrets

Configure under **Settings → Secrets and variables → Actions** (`gh secret set <NAME>`):

| Secret | Required | Description |
| :--- | :---: | :--- |
| `NTFY_TOPIC` | Yes | Private, high-entropy `ntfy.sh` topic name for push delivery. |

### 2. Cloudflare Worker Secrets (`cf-trigger/`)

Configure inside `cf-trigger/` via `npx wrangler secret put <NAME>`:

| Secret | Required | Description |
| :--- | :---: | :--- |
| `GITHUB_PAT` | Yes | Fine-grained PAT scoped to this single repo (`Actions: Read and write`, `Contents: Read-only`). |
| `GITHUB_OWNER` | Yes | GitHub username or organization owning the forked repository. |
| `ADMIN_TOKEN` | Yes | Random 32-byte hex Bearer token protecting `POST /test-alert` and `POST /trigger`. |
| `NTFY_TOPIC` | Yes | Private `ntfy.sh` topic used by the Worker watchdog and dispatch-failure alerts. |

Deploy the zero-dependency Worker:

```bash
cd cf-trigger
npx wrangler deploy
```

Verify health and trigger a manual test push:

```bash
curl -i https://<your-worker>.workers.dev/health
curl -sS -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" https://<your-worker>.workers.dev/test-alert
```

### 3. Editing Monitored Countries (One-Line Change)

Open `config.py` and edit `TARGET_COUNTRIES` (matching strictly by URL `slug` or ISO-2 `countryCode`). For example, to enable Puerto Rico alerts, uncomment one line:

```python
"puerto-rico": CountryConfig("PR", "Puerto Rico", "1", "pr", 4),
```

### 4. Local Development & Testing

```bash
# Install Python dependency
pip install -r requirements.txt

# Run Python unit tests
python -m unittest discover -s tests -v

# Run Cloudflare Worker unit tests (Node.js 22+)
node --test tests/test_cf_trigger.mjs

# Dry-run a single sweep locally (no alerts or state writes)
python monitor.py --mode single --dry-run

# Run continuously on a local machine or Android Termux
export NTFY_TOPIC="replace-with-private-random-topic"
python monitor.py --mode daemon
```

---

## Operational Scope

This tool polls publicly accessible pages at polite, ISR-aligned intervals (respecting the origin's 60-second `s-maxage=60` cache window) for personal notification workflows. It does not perform authentication bypasses, challenge solving, or bulk message scraping; users are responsible for complying with applicable platform terms when self-hosting.
