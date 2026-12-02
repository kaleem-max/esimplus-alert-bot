# Technical Audit Report: `esimplus.me/temporary-numbers`

**Audit Date (UTC):** `2026-12-02` (`04:16 UTC` – `04:31 UTC`)  
**Target:** `https://esimplus.me/temporary-numbers`  
**Build SHA Observed:** `67ba6b6bf5150095d47a49a8bd06e7cd26cfe52c` (Next.js App Router + Turbopack behind Cloudflare)  
**Scope:** Phase 1 Read-Only Reverse Engineering & Hosting Feasibility Audit (no production code or deployment).

---

## 1. Executive Verdict

- **Recommended Data Source:** Next.js App Router RSC Flight stream at `GET https://esimplus.me/temporary-numbers?_rsc` with header `RSC: 1` (`~194.5 KB`, `text/x-component`). It is **56% smaller** than the full HTML (`~444 KB`), returns **unescaped JSON objects** with exact microsecond UTC `createdAt` timestamps, parses in **`0.025 ms` average CPU**, and—critically—includes the **101st "featured" `#1` USA number that is omitted from the HTML `.kWwUYG_number` card grid**.
- **Recommended Polling Strategy & Speed:**
  - **Drop Cadence Discovery (100% deterministic across all 101 numbers):** Every single number on Page 1 was provisioned strictly on a **4-hour UTC cron** (`00:02–00:03`, `04:02–04:03`, `08:02–08:03`, `12:02–12:03`, `16:02–16:03`, `20:02–20:03` UTC), becoming publicly visible roughly **15–20 minutes after provisioning** (observed live: `+1 478-887-0168` created `04:03:04Z`, live on `/united-states` by `04:20:09Z` and on `/temporary-numbers` by `04:23:04Z`).
  - **Optimal Polling Cadence:** Poll every **1–2 minutes** (aligned with Next.js origin ISR `s-maxage=60`), or focus 1-minute polling during the 6 daily drop windows (`:03`–`:30` past `00, 04, 08, 12, 16, 20` UTC) plus a 10–15 min heartbeat outside windows.
  - **Bonus Low-Latency Tip for USA (Primary Target):** Polling BOTH `/temporary-numbers?_rsc` AND `/temporary-numbers/united-states?_rsc` catches fresh US drops up to **3–5 minutes faster** if the main page's ISR cache hasn't revalidated yet (we caught this live at `04:20Z`).
- **Recommended $0/month 24/7 Hosting Stack (Ranked):**
  1. **Conditional #1 — Plan A (Cloudflare Workers Free + KV Free) *ONLY IF* Phase 2's 2-minute live egress smoke test passes:** `esimplus.me` sits behind Cloudflare with active TLS-fingerprint WAF blocking (it hard-blocks Node.js v24 `fetch()`/`node:https` with `403`, even on `?_rsc`, while allowing Windows `curl` and Python `urllib` on `?_rsc`). Because Cloudflare Workers egress carries Cloudflare's `AS13335` IP + `cf-worker` header + Bot Score 1 (Orange-to-Orange), **there is a high probability Worker `fetch()` gets `403`**. Run a 10-line Worker smoke test on `?_rsc` as Step 0 of Phase 2 before building on Plan A.
  2. **Safest Zero-Block #1 / Fallback — Plan C1 (Non-Cloudflare Python Runtime):**
     - **Cloud option ($0/mo):** **GitHub Actions (Public Repo = unlimited free minutes)** or **Oracle Cloud Always Free Linux VM** running a lightweight **Python 3 `urllib`** poller (verified `200 OK` on `?_rsc`) with automatic **Playwright headless Chromium** fallback if datacenter IPs hit Cloudflare Managed Challenge. (Deno Deploy Free with Rustls is also worth a 2-minute smoke test.)
     - **Bulletproof residential-IP option ($0/mo, PC off):** **Android Termux** (spare phone on home Wi-Fi) running the Python 3 `urllib` poller every 60 seconds—eliminates datacenter ASN & Cloudflare-to-Cloudflare WAF risk entirely.
  3. **Plan B (Cloudflare Workers + Browser Rendering Free Tier — 10 browser mins/day):** Viable **only with drop-window scheduling**, not flat 1–2 min 24/7 polling. At measured `~2.2–4.3 s` per Chromium check (conservatively `3–5 s` billed on CF Browser Rendering), 600 s/day supports **120–200 checks/day** (~every 8–15 min flat, OR every **2 min** inside the 6 daily 26-minute drop windows + every 30 min outside windows = ~126 checks/day = ~6.3–8.4 mins/day). Still requires a Phase 2 smoke test for datacenter IP Managed Challenges.
- **Confidence Level:** **High (95%)** on data structure, hidden API architecture, caching, parse speed, drop cadence, and country coverage (100% directly measured). **Medium (60%)** on Plan A/Plan B egress acceptance from Cloudflare `AS13335` until verified via a live Worker smoke test in Phase 2 (no deployment was performed in Phase 1 per rules).

---

## 2. Live DOM, Pagination & `NEW` Badge Findings (Step 1)

### 2.1 Number Card DOM Structure (`.kWwUYG_number`)
Inspected live on `https://esimplus.me/temporary-numbers` after dismissing the cookie consent banner (`Accept All` -> `POST /api/consent`, HTTP `200`).

```html
<div class="kWwUYG_number">
  <div class="kWwUYG_header">
    <div style="--country-flag-width:27;--country-flag-height:20;--country-flag-border-radius:5" class="OVSkNG_wrapper">
      <img alt="" loading="lazy" width="27" height="20" decoding="async" data-nimg="1"
           class="OVSkNG_img" style="color:transparent" src="/assets/countries/ca.svg">
    </div>
    <span>added<!-- --> <!-- -->4 hours ago</span>
  </div>
  <div class="kWwUYG_countryName">Canada</div>
  <div class="kWwUYG_numberInfo">
    <span>+1 450-328-3794</span>
    <button type="button" class="WiPrqW_button" aria-label="Copy number">...</button>
  </div>
  <div class="kWwUYG_footer">
    <a class="kWwUYG_link" href="/temporary-numbers/canada/14503283794"><span>Open</span>...</a>
    <div class="MPPKDa_label">New</div>
  </div>
</div>
```

| Field | DOM Selector / Location | Notes |
|---|---|---|
| Country Flag & Code | `.kWwUYG_header img.OVSkNG_img[src]` | `/assets/countries/{cc}.svg` (lowercase ISO-2, e.g., `ca.svg`, `us.svg`, `gb.svg`, `pl.svg`) |
| Country Display Name | `.kWwUYG_countryName` | Note mismatch vs filter chips: card says `United Kingdom` / `USA`, filter chip says `UK` / `USA` |
| Formatted Phone | `.kWwUYG_numberInfo > span` | Human-formatted with `+` and spaces/hyphens (e.g., `+1 450-328-3794`, `+48 573 568 084`) |
| Relative Timestamp | `.kWwUYG_header > span` | Relative string only (`added 4 hours ago`, `added yesterday`, `added 2 days ago`). **Zero** `data-*`, `<time>`, or Unix/ISO attributes exist anywhere in the card DOM. |
| Exact UTC Timestamp | **Not in DOM** — only in RSC payload | Embedded as microsecond UTC ISO-8601 `createdAt` (e.g. `"2026-12-02T04:03:04.000000Z"`) inside `self.__next_f.push` and `?_rsc` |
| Deep-Link (`OPEN`) | `a.kWwUYG_link[href]` | `https://esimplus.me/temporary-numbers/{slug}/{phoneNumber}` (e.g., `https://esimplus.me/temporary-numbers/united-states/14788870168`) |
| `NEW` Badge | `.MPPKDa_label` | Text `"New"` — **strictly positional/cosmetic, NOT timestamp-based** (proof below) |

### 2.2 Proof That the `NEW` Badge Is Purely Cosmetic (`page === 1 && index < 3`)
- On `/temporary-numbers` at `04:16 UTC`, cards `#1` (`48573568084`, `20:03:07Z`), `#2` (`19393829161`, `20:03:06Z`), and `#3` (`17327491129`, `20:03:04Z`) all dropped in the exact same 3-second window (`added 8 hours ago`). Cards `idx 0, 1, 2` displayed `NEW`; card `idx 3` (`17327491129`, just 2 seconds older) did **not**.
- On `/temporary-numbers/poland` and `/temporary-numbers/netherlands`, cards `idx 0, 1, 2` **all displayed `NEW`** even though `idx 2` was **`added 11 days ago`**.
- On `/temporary-numbers/2` (Page 2), **0 of 100 cards** displayed `NEW`.
- **Verdict:** Never rely on the `NEW` badge for detection. Track seen `phoneNumber` IDs (plus `createdAt`) in persistent state (KV / JSON / SQLite).

### 2.3 Critical Trap: Featured `#1` USA Number Is Excluded from the Card Grid
Every listing page (`/temporary-numbers` and every active country page) removes one top number from the `.kWwUYG_number` grid and renders it exclusively in the client-hydrated live SMS preview widget (`. -O-n4a_details`).
- On `/temporary-numbers`, **this removed number is always the `#1` newest USA number**:
  - At `04:16 UTC`: `+1 315-610-1335` (`2026-12-02T00:03:07Z`, US) was absent from `.kWwUYG_number` and only in the featured widget.
  - At `04:24 UTC` (after the `04:03 UTC` drop went live): **`+1 478-887-0168` (`2026-12-02T04:03:04Z`, US)** replaced it in the featured widget, had **zero `<a href="/temporary-numbers/united-states/14788870168">` tags in the raw HTML**, and `+1 315-610-1335` moved into grid position `idx 2`.
- **Impact:** Any HTML scraper targeting `.kWwUYG_number` cards or `<a href>` links on `/temporary-numbers` will **always miss every new USA number for 4 hours** until the next drop bumps it into the grid!
- **Solution:** Parsing the **RSC payload** captures all **101 unique numbers** (100 grid items + the 101st featured US item near the tail right before `"renderedAt"`). We confirmed `https://esimplus.me/temporary-numbers/united-states/14788870168` immediately returns `HTTP 200` as a valid mobile deep-link even while featured.

### 2.4 Pagination & Lazy Loading
- **Initial DOM:** **100** `.kWwUYG_number` cards are SSR-rendered in `.kWwUYG_numbers` (`display: grid`).
  - **20 cards** (`idx 0..19`) are visible initially.
  - **80 cards** (`idx 20..99`) are hidden via CSS (`display: none`).
- **Scroll & "View all numbers" button:** Scrolling to the bottom triggers **0 network requests**. Clicking `<button>View all numbers</button>` toggles CSS visibility from `20` to `100` cards with **0 network requests**.
- **Pagination:** Server-rendered links inside `<nav class="zbD4EW_pagination">` load pages `/temporary-numbers/2` through `/temporary-numbers/5` (100 cards/page). Page 2 returns `Cache-Control: private, no-cache, no-store, max-age=0, must-revalidate`.

---

## 3. Winning Data Source & Network Discovery (Step 2)

### 3.1 Complete Network Inventory (Playwright Audit)
- **WebSockets / GraphQL / SSE:** **None (0)** across initial load, scrolling, country switching, and inbox refresh.
- **First-party XHR / Fetch requests observed:**
  - `GET /api/maintenance` -> `200`, `23 B`, `{"isMaintenance":false}` (`public, s-maxage=10`)
  - `POST /api/consent` -> `200`, `16 B`, `{"success":true}` (cookie banner)
  - `GET /api/sms-receiver/{phoneNumber}/sms?perPage=18` -> `200`, `~1.3–5.0 KB`, JSON SMS inbox (fires on featured widget load, number page load, and clicking `Update` on a number page)
  - `GET /temporary-numbers/{slug}?_rsc=...` -> `200`, `~61–173 KB`, `text/x-component` (fires on country filter navigation and opening a number page; carries `RSC: 1` header)
- **Why No Public JSON Numbers-List API Exists (Reverse-Engineered from `3s-z8o_egsnfk.js`):**
  Inspecting the site's Next.js chunks revealed the exact internal service module (`v7/sms-receiver`):
  ```js
  let V = "v7/sms-receiver",
      z = { "X-internal-request": N.default.env.SMS_RECEIVER_SECRET_KEY };
  fetchGetNumbers: ({ page, perPage, offset }) => n.f.esimplus.get(`${V}/phone-numbers`, { headers: z, ... });
  fetchGetCountryNumbers: ({ countrySlug, page, perPage, offset }) => n.f.esimplus.get(`${V}/phone-numbers/${countrySlug}`, { headers: z, ... });
  fetchGetReceiverCountries: ({ page, perPage, showAll }) => n.f.esimplus.get(`${V}/phone-numbers/countries`, { headers: z, ... });
  fetchNumberSMSFromRouteHandler: ({ phoneNumber, perPage }) => n.f.routeHandlers.get(`api/sms-receiver/${phoneNumber}/sms`, { searchParams: { perPage } });
  ```
  All phone-number listing endpoints are **private server-to-server internal calls** authenticated with `SMS_RECEIVER_SECRET_KEY` inside Next.js Server Components. Direct probes to `/api/sms-receiver`, `/api/sms-receiver/phone-numbers`, `/api/sms-receiver/phone-numbers/{id}`, and `/api/sms-receiver/countries` (even from inside an authenticated browser session) all returned **HTTP 404**.

### 3.2 Embedded Hydration Audit
- `__NEXT_DATA__`: **Absent** (`false`)
- `__NUXT__` / `__remixContext` / `<script type="application/json">`: **Absent** (`false`)
- **Actual Hydration Format:** Next.js App Router RSC chunks (`4` inline `<script>self.__next_f.push([1,"..."])</script>` tags totaling `195,160 B` decoded inside `444,251 B` raw HTML).
- **Chunk-Split Hazard in Raw HTML:** Next.js splits `self.__next_f.push` payloads arbitrarily mid-JSON-key across `<script>` boundaries (e.g., `...\"sl"])` followed by `self.__next_f.push([1,"ug\":\"united-states\"...`). A naive regex directly on raw HTML misses 1–2 numbers per fetch; you must either concatenate/JSON-unescape all `self.__next_f.push` chunks first OR fetch the unescaped `?_rsc` Flight stream directly.

### 3.3 Winning Data Source Specification
- **Endpoint URL:** `https://esimplus.me/temporary-numbers?_rsc` *(Note: exact query string `?_rsc` with no value avoids the `307 Temporary Redirect` that `/temporary-numbers` or `?_rsc=1` returns to `location: /temporary-numbers?_rsc`!)*
- **Optional USA Low-Latency Secondary URL:** `https://esimplus.me/temporary-numbers/united-states?_rsc` (`~173 KB`, `101` US numbers)
- **Method:** `GET`
- **Required Headers:**
  ```http
  RSC: 1
  Accept: */*
  User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36
  ```
- **Cookies Required:** None (stateless; origin sends a fresh `Set-Cookie: visitor_id=...` on each cookieless request).
- **Response Type & Size:** `Content-Type: text/x-component`, `~194.5 KB` (`194,462` – `194,615` bytes uncompressed), containing **101 unique phone number JSON objects** + `"renderedAt":<epoch_ms>`.
- **Exact Extraction Regex (matches all 101 unescaped objects in RSC):**
  ```js
  /\{"provider":"([^"]+)","phoneNumber":"(\d+)","countryCode":"([^"]+)","slug":"([^"]+)","description":(null|"[^"]*"),"createdAt":"([^"]+)","friendlyPhoneNumber":"([^"]+)"\}/g
  ```
- **Sample of First 3 Parsed Number Objects (Sorted by `createdAt` DESC from live `curl_rsc2.txt` capture at `04:24 UTC`):**
  ```json
  [
    {
      "provider": "telnyx",
      "phoneNumber": "19396090018",
      "countryCode": "PR",
      "slug": "puerto-rico",
      "description": null,
      "createdAt": "2026-12-02T04:03:06.000000Z",
      "friendlyPhoneNumber": "+1 939-609-0018",
      "deepLink": "https://esimplus.me/temporary-numbers/puerto-rico/19396090018",
      "sourceSlot": "grid[0]"
    },
    {
      "provider": "telnyx",
      "phoneNumber": "14788870168",
      "countryCode": "US",
      "slug": "united-states",
      "description": null,
      "createdAt": "2026-12-02T04:03:04.000000Z",
      "friendlyPhoneNumber": "+1 478-887-0168",
      "deepLink": "https://esimplus.me/temporary-numbers/united-states/14788870168",
      "sourceSlot": "featured_widget_index_100 (NOT in HTML grid!)"
    },
    {
      "provider": "telnyx",
      "phoneNumber": "14503283794",
      "countryCode": "CA",
      "slug": "canada",
      "description": null,
      "createdAt": "2026-12-02T00:03:09.000000Z",
      "friendlyPhoneNumber": "+1 450-328-3794",
      "deepLink": "https://esimplus.me/temporary-numbers/canada/14503283794",
      "sourceSlot": "grid[1]"
    }
  ]
  ```

---

## 4. Bot-Protection, Raw HTTP, CDN Cache & CPU Analysis (Step 3)

### 4.1 DNS & Origin Infrastructure
- **DNS A Records:** `104.20.22.124`, `172.66.167.95` (Cloudflare Anycast)
- **DNS NS Records:** `annabel.ns.cloudflare.com`, `kurt.ns.cloudflare.com`
- **Origin Stack:** Next.js App Router (`x-powered-by: Next.js`, `x-build-sha: 67ba6b6bf5150095d47a49a8bd06e7cd26cfe52c`)

### 4.2 Plain HTTP Client Matrix (No Cookies, No JS)

| Client & TLS Stack | Target URL & Headers | HTTP Status | Size | Time | Protection Behavior (`cf-mitigated`) |
|---|---|---:|---:|---:|---|
| **Headless Chromium** (BoringSSL + H2) | `GET /temporary-numbers` (`text/html`) | **200** | 444.3 KB | 1,181 ms | None — full SSR HTML + 101 numbers |
| **Windows `curl 8.22`** (Schannel, Chrome UA) | `GET /temporary-numbers?_rsc` (`RSC: 1`, `*/*`) | **200** | 194.6 KB | 855–908 ms | **None — full RSC stream + 101 numbers!** |
| **Windows `curl 8.22`** (Schannel, Chrome UA) | `GET /temporary-numbers/united-states?_rsc` (`RSC: 1`) | **200** | 173.1 KB | 896 ms | **None — full USA RSC stream + 101 numbers!** |
| **Python 3.14 `urllib`** (OpenSSL 3.x, Chrome UA) | `GET /temporary-numbers?_rsc` (`RSC: 1`, `*/*`) | **200** | 194.5 KB | ~850 ms | **None — full RSC stream + 101 numbers!** |
| **Windows `curl 8.22`** (Schannel, Chrome UA) | `GET /temporary-numbers` (`text/html`) | **403** | 5.7 KB | 540 ms | `cf-mitigated: challenge` (CF Managed Challenge) |
| **Python 3.14 `urllib`** (OpenSSL 3.x, Chrome UA) | `GET /temporary-numbers` (`text/html`) | **403** | 5.7 KB | ~500 ms | `cf-mitigated: challenge` (CF Managed Challenge) |
| **Python 3.14 `urllib`** (OpenSSL 3.x, Chrome UA) | `GET /api/sms-receiver/13156101335/sms?perPage=2` | **403** | 5.8 KB | ~500 ms | `cf-mitigated: challenge` (CF Managed Challenge) |
| **Windows `curl 8.22`** (Default `curl/` UA) | `GET /temporary-numbers` or `/api/maintenance` | **403** | 4.5 KB | ~500 ms | Hard WAF Block (`"Sorry, you have been blocked"`, no `cf-mitigated`) |
| **Python 3.14 `urllib`** (Default `Python-urllib` UA) | `GET /temporary-numbers?_rsc` (`RSC: 1`) | **403** | 4.5 KB | ~500 ms | Hard WAF Block (`"Sorry, you have been blocked"`, no `cf-mitigated`) |
| **Node.js v24 `fetch()`** (Undici, Chrome UA) | **ALL routes** (HTML, `?_rsc`, `/api/*`, `/api/maintenance`) | **403** | 4.5 KB | 136–739 ms | **Hard WAF Block** (`"Sorry, you have been blocked"`, no `cf-mitigated`) |
| **Node.js v24 `node:https`** (OpenSSL, Chrome UA) | `GET /temporary-numbers?_rsc` (`RSC: 1`) & HTML | **403** | 4.5 KB | ~160 ms | **Hard WAF Block** — proves Cloudflare JA3/JA4 TLS fingerprint block on Node.js v24! |

**Key Bot-Protection Takeaway:** `esimplus.me` runs **two active Cloudflare WAF layers**:
1. **Layer 1 (Hard WAF Block, 403, `4,548 B`, no `cf-mitigated`):** Blocks automated User-Agents (`curl/*`, `Python-urllib/*`) **and** explicitly blocks **Node.js v24's TLS JA3/JA4 fingerprint** across all paths (even with identical headers that succeed in Python 3.14 `urllib` and Windows `curl.exe`).
2. **Layer 2 (Managed Challenge, 403, `~5.7 KB`, `cf-mitigated: challenge`, `cType: 'managed'`):** Challenges non-browser TLS clients requesting `Accept: text/html`, `/sitemap.xml`, or `/api/sms-receiver/*`, while **leaving `GET /temporary-numbers?_rsc` (`RSC: 1`, `Accept: */*`, Chrome UA) unchallenged** for Schannel (`curl.exe`) and Python 3.14 OpenSSL (`urllib`).

### 4.3 Exact Observed Response Headers (Winning Endpoint `GET /temporary-numbers?_rsc`)
```http
HTTP/1.1 200 OK
Date: Wed, 02 Dec 2026 04:28:09 GMT
Content-Type: text/x-component
Server: cloudflare
CF-RAY: a6379550fefcfda4-SIN
cf-cache-status: DYNAMIC
Cache-Control: s-maxage=60, stale-while-revalidate=31535940
Set-Cookie: visitor_id=a21dc339-6c1c-4bd5-8121-c800c6fedff7; Path=/; Expires=Thu, 06 Jan 2028 04:28:09 GMT; Max-Age=34560000; Domain=.esimplus.me; Secure; SameSite=lax
x-build-sha: 67ba6b6bf5150095d47a49a8bd06e7cd26cfe52c
x-nextjs-rewritten-path: /en/temporary-numbers
x-middleware-rewrite: /en/temporary-numbers
x-nextjs-cache: HIT
x-nextjs-prerender: 1
x-nextjs-stale-time: 300
vary: rsc, next-router-state-tree, next-router-prefetch, next-router-segment-prefetch, Accept-Encoding
x-frame-options: SAMEORIGIN
```
*(Explicitly verified absent on all 200 responses: `cf-mitigated`, `age`, `etag`, `last-modified`.)*

### 4.4 90-Second CDN & Origin ISR Stale-Cache Stress Test
| Test Case | Request Time (UTC) | Status | Size | Total ms | `cf-cache-status` | `x-nextjs-cache` | Embedded `renderedAt` (UTC) | Cache Age |
|---|---|---:|---:|---:|---|---|---|---|
| **T=0s** Baseline (`?_rsc`) | `04:26:39.670Z` | 200 | 194,615 B | 908 ms | `DYNAMIC` | `HIT` | `04:25:41.858Z` | 57.8 s |
| **T=0s+2.5s** Repeat (`?_rsc`) | `04:26:43.170Z` | 200 | 194,615 B | 871 ms | `DYNAMIC` | `HIT` | `04:25:41.858Z` | 61.3 s |
| **T=0s** Query buster (`?_rsc&_t=...`) | `04:26:44.099Z` | 200 | 194,615 B | 839 ms | `DYNAMIC` | `HIT` | `04:25:41.858Z` | 62.2 s |
| **T=0s** `Cache-Control: no-cache` | `04:26:45.069Z` | 200 | 194,615 B | 890 ms | `DYNAMIC` | `HIT` | `04:25:41.858Z` | 63.2 s |
| **T=+90s** Baseline (`?_rsc`) | `04:28:17.105Z` | 200 | 194,490 B | 855 ms | `DYNAMIC` | `HIT` | **`04:27:47.259Z`** | **29.8 s** |
| **T=+90s** Query buster (`?_rsc&_t=...`) | `04:28:21.960Z` | 200 | 194,490 B | 685 ms | `DYNAMIC` | `HIT` | `04:27:47.259Z` | 34.7 s |
| **T=+90s** `Cache-Control: no-cache` | `04:28:22.754Z` | 200 | 194,490 B | 993 ms | `DYNAMIC` | `HIT` | `04:27:47.259Z` | 35.5 s |

- **Cache Verdict:** Cloudflare edge CDN does **not** cache this route (`cf-cache-status: DYNAMIC`). Caching happens purely in **Next.js origin ISR** (`s-maxage=60, stale-while-revalidate=31535940`, `x-nextjs-cache: HIT` / `STALE`).
- Neither `?_t=<timestamp>` nor `Cache-Control: no-cache` triggers a `403`/`429` block, **and neither bypasses Next.js origin ISR** (Next.js keys prerendered ISR pages by pathname, ignoring extra query params and client `no-cache`). Simply hitting `/temporary-numbers?_rsc` cleanly refreshes every ~60–120 seconds (`04:23:04Z` -> `04:25:41Z` -> `04:27:47Z`). When a poll receives `x-nextjs-cache: STALE`, Next.js automatically revalidates in the background so the next poll gets a fresh `HIT`.

### 4.5 CPU Execution Benchmark (Node.js v24 V8, 200 Warm Iterations + Cold Run)
| Parsing Strategy | Payload Size | Cold (ms) | p50 (ms) | p95 (ms) | Max (ms) | Avg (ms) | Captures Featured US #1? | Safe for CF Workers Free (`10 ms`)? |
|---|---:|---:|---:|---:|---:|---:|---|---|
| **1. RSC Regex — top 20 + last 12 KB tail featured (Winner)** | 194 KB | **0.388** | **0.023** | **0.031** | **0.072** | **0.025** | **YES** (`14788870168`) | **YES (~400x headroom)** |
| **2. RSC Regex — ALL 101 numbers** | 194 KB | 0.260 | 0.092 | 0.147 | 2.052 | 0.110 | **YES** (`14788870168`) | **YES (~90x headroom)** |
| **3. HTML Regex — DOM cards top 20** | 444 KB | 0.458 | 0.020 | 0.043 | 0.134 | 0.023 | **NO (misses US #1!)** | YES, but functionally broken |
| **4. HTML Unescape `self.__next_f` + top 20 + featured** | 444 KB | 2.010 | 1.641 | 4.506 | **14.180** | 1.982 | **YES** (`14788870168`) | **RISKY (GC spike > 10 ms)** |

---

## 5. Multi-Country Coverage Verification & Complete Country Catalog (Step 4)

### 5.1 Main Feed vs. Country Subpages Verdict
- **Completeness:** Once ISR revalidates (~60–120 s), the single main RSC feed (`/temporary-numbers?_rsc`) contains **100% of the newest drops across all 9 active countries** (`newerOnCountryThanMain = 0` across all 15 audited country routes at `04:24 UTC`).
- **ISR Race Window Observed Live (`04:20 UTC`):** Because each route has its own independent Next.js 60-second ISR timer (`renderedAt`), we observed `/temporary-numbers/united-states` serve the fresh `04:03:04Z` US drop (`+1 478-887-0168`) at **`04:20:09 UTC`**, roughly **3 minutes before** `/temporary-numbers` revalidated at **`04:23:04 UTC`**. For fastest possible US alerts, polling `/temporary-numbers?_rsc` **plus** `/temporary-numbers/united-states?_rsc` (2 requests total) eliminates cross-route ISR lag.
- **No Unlisted Countries:** Checking pages `2–5` (`/temporary-numbers/2`..`5`) and probing `/temporary-numbers/germany`, `/france`, `/spain`, `/belgium` confirmed **all 4 return HTTP 404**. The site has **exactly 15 country routes** total.

### 5.2 Complete Catalog of All 15 Countries on `esimplus.me`

| Exact Slug | ISO Code | Filter Chip Label | Card Display Name | Active Numbers (RSC / Grid) | Newest Number Observed (UTC) | Target Priority |
|---|---|---|---|---:|---|---|
| `united-states` | `US` | `🇺🇸USA` | `USA` | 101 / 100 (+1 featured) | `2026-12-02T04:03:04Z` (`+1 478-887-0168`) | **Primary (USA)** |
| `canada` | `CA` | `🇨🇦Canada` | `Canada` | 90 / 89 (+1 featured) | `2026-12-02T00:03:09Z` (`+1 450-328-3794`) | **Priority (Canada)** |
| `united-kingdom` | `GB` | `🇬🇧UK` | `United Kingdom` | 14 / 13 (+1 featured) | `2026-12-01T12:03:07Z` (`+44 7520 689231`) | **Priority (Europe)** |
| `poland` | `PL` | `🇵🇱Poland` | `Poland` | 7 / 6 (+1 featured) | `2026-12-01T20:03:07Z` (`+48 573 568 084`) | **Priority (Europe)** |
| `finland` | `FI` | `🇫🇮Finland` | `Finland` | 26 / 25 (+1 featured) | `2026-12-01T08:03:30Z` (`+358 41 4007619`) | **Priority (Europe)** |
| `netherlands` | `NL` | `🇳🇱Netherlands` | `Netherlands` | 9 / 8 (+1 featured) | `2026-12-01T00:03:12Z` (`+31 970 102 24213`) | **Priority (Europe)** |
| `sweden` | `SE` *(none active)* | `🇸🇪Sweden` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Europe (keep in allowlist) |
| `switzerland` | `CH` *(none active)* | `🇨🇭Switzerland` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Europe (keep in allowlist) |
| `italy` | `IT` *(none active)* | `🇮🇹Italy` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Europe (keep in allowlist) |
| `estonia` | `EE` *(none active)* | `🇪🇪Estonia` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Europe (keep in allowlist) |
| `lithuania` | `LT` *(none active)* | `🇱🇹Lithuania` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Europe (keep in allowlist) |
| `puerto-rico` | `PR` | `🇵🇷Puerto Rico` | `Puerto Rico` | 90 / 89 (+1 featured) | `2026-12-02T04:03:06Z` (`+1 939-609-0018`) | Exclude (unless US territory desired) |
| `australia` | `AU` | `🇦🇺Australia` | `Australia` | 8 / 7 (+1 featured) | `2026-11-29T04:03:02Z` (`+61 468 129 836`) | Exclude |
| `brazil` | `BR` | `🇧🇷Brazil` | `Brazil` | 7 / 6 (+1 featured) | `2026-11-30T04:03:02Z` (`+55 13 91890-4841`) | Exclude |
| `israel` | `IL` *(none active)* | `🇮🇱Israel` | *(unavailable)* | 0 / 0 | *"currently unavailable"* | Exclude |

*Recommended Phase 2 Strict Filter (by `countryCode` or `slug` rather than inconsistent display names):*  
`ALLOW_SLUGS = ["united-states", "canada", "united-kingdom", "poland", "finland", "netherlands", "sweden", "switzerland", "italy", "estonia", "lithuania"]` *(plus `puerto-rico` only if desired; note `germany`, `france`, `spain` do not currently exist on the site — HTTP 404).*

*Page 1 Provider Mix (101 numbers):* `telnyx` (82: US/CA/PR/AU/BR), `voximplant` (12: GB/PL/NL), `direct_connect` (7: FI).

---

## 6. 100% Free 24/7 Hosting Feasibility Verdict (Step 5)

| Rank | Architecture | Monthly Cost | 24/7 PC Off | Polling Speed | Key Technical Findings & Verdict |
|---|---|---:|---|---|---|
| **1 (Conditional)** | **Plan A: Cloudflare Workers Free + KV Free** | $0 | Yes | **Every 1–2 min** | **Ideal IF live egress passes.** CPU is `0.025 ms` (limit `10 ms`); KV writes ~15/day (limit `1,000/day`); Requests ~1,440/day (limit `100,000/day`). **MAJOR BLOCKER RISK:** `esimplus.me` is on Cloudflare with strict TLS/WAF blocking; CF Worker-to-CF (`AS13335`, `cf-worker` header, Bot Score 1) frequently receives `403` on Bot Fight Mode zones. **Must pass a 2-minute live Worker smoke test on `?_rsc` at start of Phase 2.** |
| **1 (Safest Cloud Fallback)** | **Plan C1: GitHub Actions (Public Repo) OR Oracle Cloud Always Free VM** running **Python 3 (`urllib`) + Chromium fallback** | $0 | Yes | **Every 1 min in drop windows** (or 1 min 24/7 on Oracle VM) | **Python 3.14 `urllib` is PROVEN `200 OK` on `?_rsc`**, and Playwright headless Chromium is PROVEN `200 OK` on full HTML if datacenter IPs hit Cloudflare Managed Challenge. On a public GitHub repo (unlimited free minutes), 6 daily cron workflows aligned with `00, 04, 08, 12, 16, 20 UTC` running a 25-min internal loop polling every 60s bypasses GitHub's cron jitter and delivers <60s detection after drops go live. |
| **2 (Zero-WAF Guarantee)** | **Plan C2: Spare Android Phone (Termux) on Home Wi-Fi** running Python 3 `urllib` | $0 | Yes | **Every 1 min 24/7** | Residential ISP IP + proven Python `urllib` on `?_rsc` = **zero datacenter ASN / Orange-to-Orange WAF risk** and zero cloud quotas. Best fallback if Cloudflare blocks all cloud datacenter IPs. |
| **3** | **Plan B: Cloudflare Workers + Browser Rendering Free Tier (10 mins/day)** | $0 | Yes | **Every 8–15 min flat**, OR **every 2 min during 6 drop windows** | **Measured Playwright timings:** Full load `4.25 s` (`1.52 s` nav); `domcontentloaded` `2.28 s` (`1.18 s` nav); doc-only route-blocked `2.23 s` (`1.10 s` nav). Allowing `3.0–5.0 s` billed per CF Browser Rendering session, `600 s/day` allows **`120–200` checks/day**: unsustainable at flat 1–2 min 24/7 (`720–1,440` checks/day), **feasible ONLY with drop-window scheduling** (e.g., every 2 min for `:03–:29` × 6 windows = `84` checks + every 30 min outside = `42` checks -> `126 checks/day × 3–4 s = 6.3–8.4 mins/day`). Still carries CF `AS13335` datacenter challenge risk. |
| **4** | **Plan C3: Deno Deploy Free / Val Town Free** | $0 | Yes | Every 1–2 min (Deno Deploy) / 15 min (Val Town Free) | Deno uses **Rustls** (different JA4 than Node.js OpenSSL), so Deno Deploy Free (1M reqs/mo + Deno Cron) is a strong serverless backup to test if CF Workers is 403'd—still subject to cloud ASN scoring. |

---

## 7. Risks & Edge Cases

1. **Cloudflare-to-Cloudflare (Orange-to-Orange) & Datacenter IP Risk:** `esimplus.me` already enforces strict TLS fingerprinting (hard-blocking Node.js v24) and Managed Challenges on HTML/API routes. Cloudflare Workers (`AS13335`) or cloud datacenter IPs could be blocked with `403` on `?_rsc` at any time. **Mitigation:** Build alerting for consecutive `403`/non-`200` responses so silent failures never go unnoticed, and run a 2-minute smoke test from the chosen host before writing full Phase 2 code.
2. **WAF Rule Tightening on `?_rsc`:** Currently `?_rsc` with `RSC: 1` avoids Layer 2 Managed Challenge for Schannel/`urllib` + Chrome UA. If eSIM Plus extends Managed Challenge to `?_rsc` (note `robots.txt` already has `Disallow: /*?_rsc=*`), the bot will need to fall back to headless Chromium (Plan B drop-window mode or Plan C Playwright).
3. **Featured US Number Exclusion:** As proven in §2.3, parsing HTML cards misses every new US drop for 4 hours. Phase 2 **must** parse the RSC stream (or merge all 101 objects from RSC, including the tail object right before `"renderedAt"`).
4. **Next.js Chunk Splitting & Build-Hash Fragility:** Never rely on obfuscated CSS module classes (`kWwUYG_number`, `MPPKDa_label`, `SOUS-G_country`)—they change on every Turbopack/Next.js rebuild (`x-build-sha`). Relying on the semantic JSON schema (`phoneNumber`, `countryCode`, `slug`, `createdAt`, `friendlyPhoneNumber`) inside `?_rsc` is completely immune to CSS class hash rotations.
5. **ISR 60s–300s Staleness & Cross-Route Lag:** `x-nextjs-cache: STALE` serves the previous snapshot while regenerating asynchronously. Polling every 60–90 seconds naturally picks up the freshly regenerated `HIT` on the next tick; polling `/temporary-numbers/united-states?_rsc` alongside `/temporary-numbers?_rsc` shaves ~3 minutes off US drop latency.
6. **Rate Limits:** Polling 1–2 endpoints every 60–120 seconds (`~0.017–0.033 req/s`) is well below typical Cloudflare rate-limiting thresholds, and our burst tests (10 requests in 10 seconds during the cache test) produced **zero `429` responses**. Still, never poll faster than 60s since Next.js ISR `s-maxage=60` makes sub-minute polling redundant.
