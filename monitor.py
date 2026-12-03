#!/usr/bin/env python3
"""Zero-Latency eSIM Plus Temporary Number Alert Bot (Architecture B).

Features:
- Schema-resilient Next.js App Router RSC parser (captures all 101 numbers
  including the featured #1 USA number excluded from the HTML card grid).
- 3-tier fetcher: curl_cffi (Chrome TLS/H2) -> stdlib urllib -> clean Playwright SSR.
- Parallel 7-route monitoring + 2.5s STALE Double-Tap ISR revalidation trick.
- ISR-expiry-locked drop-window scheduler + single sweep + 24/7 daemon mode.
- High-speed Android ntfy.sh alerts with Copy Local / Copy Full / Open Inbox actions.
- Zero-spam first-run seeding, 14-day auto-pruning, and 5-failure health guard.
- Strict secret hygiene: NTFY_TOPIC is read exclusively from env and never logged.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from config import (
    BASE_URL,
    DROP_UTC_HOURS,
    DROP_WINDOW_MIRROR_ROUTES,
    FAILURE_ALERT_THRESHOLD,
    MAX_ALERT_AGE_HOURS,
    MAX_ALERTS_PER_SWEEP,
    MIRROR_PAIR_ANCHORS,
    MIRROR_ROUTE_KEYS,
    MIRROR_STAGGER_OFFSET_SEC,
    MONITORED_ROUTES,
    NTFY_ENDPOINT,
    ROUTE_PRIORITY_ORDER,
    RSC_HEADERS,
    SEEN_RETENTION_DAYS,
    STALE_DOUBLE_TAP_DELAY_SEC,
    TARGET_BY_CODE,
    TARGET_COUNTRIES,
    CountryConfig,
)
from paid_oracle import (
    OracleHit,
    PaidOracleWatcher,
    extract_country_prefixes,
    format_friendly_from_digits,
)

# ---------------------------------------------------------------------------
# Logging (strictly secret-safe)
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Data models & RSC Parser
# ---------------------------------------------------------------------------

@dataclass
class PhoneNumber:
    phone_number: str
    country_code: str
    slug: str
    created_at: str
    friendly_phone_number: str
    provider: str
    source_route: str = "main"

    @property
    def deep_link(self) -> str:
        return f"{BASE_URL}/temporary-numbers/{self.slug}/{self.phone_number}"


@dataclass
class FetchResult:
    route_key: str
    url: str
    status: int
    tier: str
    bytes_len: int
    elapsed_ms: int
    cf_mitigated: Optional[str]
    x_nextjs_cache: Optional[str]
    rendered_at_ms: Optional[int]
    numbers: List[PhoneNumber]
    error: Optional[str] = None
    http_tier_statuses: Dict[str, Tuple[int, Optional[str]]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.cf_mitigated and len(self.numbers) > 0


CRITICAL_ROUTES = ("main", "united-states")


def is_cf_403_or_challenge(status: int, cf_mitigated: Optional[str]) -> bool:
    return status == 403 or bool(cf_mitigated)


def is_route_http_burned(res: FetchResult) -> bool:
    """Return True iff HTTP tiers on this route failed with 403 / CF challenge."""
    if res.ok:
        return False
    if res.http_tier_statuses:
        return all(
            is_cf_403_or_challenge(st, mit)
            for st, mit in res.http_tier_statuses.values()
        )
    return is_cf_403_or_challenge(res.status, res.cf_mitigated)


def is_burned_ip(results: List[FetchResult]) -> bool:
    """Strict burned-IP check: BOTH main AND united-states must fail 403/challenge."""
    by_key = {r.route_key: r for r in results}
    if not all(k in by_key for k in CRITICAL_ROUTES):
        return False
    return all(is_route_http_burned(by_key[k]) for k in CRITICAL_ROUTES)


def compute_remaining_minutes(remaining_seconds: float, mode: str) -> int:
    """Compute clamped handoff minutes: 1 for single, 3..42 for drop-window."""
    if mode == "single":
        return 1
    return max(3, min(42, math.ceil(max(0.0, remaining_seconds) / 60.0)))


def write_github_output(retry_needed: bool, remaining_minutes: int) -> None:
    """Deterministically write handoff outputs to $GITHUB_OUTPUT when present."""
    gh_out = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as f:
        f.write(f"retry_needed={'true' if retry_needed else 'false'}\n")
        f.write(f"remaining_minutes={int(remaining_minutes)}\n")


# Audited fast regex (~0.025 ms CPU in JS, <1 ms in Python)
PRIMARY_NUM_RE = re.compile(
    r'\{"provider":"([^"]+)","phoneNumber":"(\d+)","countryCode":"([^"]+)",'
    r'"slug":"([^"]+)","description":(null|"[^"]*"),"createdAt":"([^"]+)",'
    r'"friendlyPhoneNumber":"([^"]+)"\}'
)

NEXT_F_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
RENDERED_AT_RE = re.compile(r'"renderedAt":(\d{13})')


def _reassemble_html_rsc(text: str) -> str:
    """Unescape and join Next.js App Router self.__next_f.push chunks from SSR HTML."""
    if "self.__next_f.push" not in text:
        return text
    parts: List[str] = []
    for match in NEXT_F_CHUNK_RE.finditer(text):
        try:
            parts.append(json.loads('"' + match.group(1) + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(parts) if parts else text


def _extract_balanced_json_objects(payload: str, anchor: str = '"phoneNumber"') -> List[Dict[str, Any]]:
    """Key-order-independent fallback scanner for JSON objects containing anchor."""
    objects: List[Dict[str, Any]] = []
    pos = 0
    n = len(payload)
    while True:
        idx = payload.find(anchor, pos)
        if idx == -1:
            break
        # Walk backwards to nearest '{' (bounded search within 512 chars)
        start = payload.rfind("{", max(0, idx - 512), idx)
        if start == -1:
            pos = idx + len(anchor)
            continue
        # Walk forwards balancing braces while respecting quoted strings
        depth = 0
        in_str = False
        escaped = False
        end = -1
        limit = min(n, start + 2048)
        for i in range(start, limit):
            ch = payload[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
        if end != -1:
            candidate = payload[start:end]
            if '"createdAt"' in candidate:
                try:
                    obj = json.loads(candidate)
                    if isinstance(obj, dict) and obj.get("phoneNumber") and obj.get("createdAt"):
                        objects.append(obj)
                except json.JSONDecodeError:
                    pass
            pos = end
        else:
            pos = idx + len(anchor)
    return objects


def parse_rsc_payload(raw_text: str, source_route: str = "main") -> Tuple[List[PhoneNumber], Optional[int], str]:
    """Parse phone numbers and renderedAt from raw RSC Flight text or SSR HTML.

    Returns: (unique_numbers, rendered_at_ms, parser_used)
    """
    payload = _reassemble_html_rsc(raw_text)
    rendered_match = RENDERED_AT_RE.search(payload)
    rendered_at_ms = int(rendered_match.group(1)) if rendered_match else None

    seen_phones: set[str] = set()
    numbers: List[PhoneNumber] = []

    # Primary fast path
    for m in PRIMARY_NUM_RE.finditer(payload):
        phone = m.group(2)
        if phone in seen_phones:
            continue
        seen_phones.add(phone)
        numbers.append(
            PhoneNumber(
                provider=m.group(1),
                phone_number=phone,
                country_code=m.group(3).upper(),
                slug=m.group(4).lower(),
                created_at=m.group(6),
                friendly_phone_number=m.group(7),
                source_route=source_route,
            )
        )

    if numbers:
        return numbers, rendered_at_ms, "primary_regex"

    # Resilience fallback if primary regex finds 0 matches on a large 200 OK body
    if len(payload) > 20_000:
        for obj in _extract_balanced_json_objects(payload):
            phone = str(obj.get("phoneNumber", "")).strip()
            created_at = str(obj.get("createdAt", "")).strip()
            slug = str(obj.get("slug", "")).strip().lower()
            cc = str(obj.get("countryCode", "")).strip().upper()
            if not phone or not created_at or not slug or phone in seen_phones:
                continue
            seen_phones.add(phone)
            numbers.append(
                PhoneNumber(
                    provider=str(obj.get("provider", "unknown")),
                    phone_number=phone,
                    country_code=cc,
                    slug=slug,
                    created_at=created_at,
                    friendly_phone_number=str(obj.get("friendlyPhoneNumber") or f"+{phone}"),
                    source_route=source_route,
                )
            )
        if numbers:
            log(f"WARN: Primary regex yielded 0 on {source_route}; fallback JSON scanner recovered {len(numbers)} numbers")
            return numbers, rendered_at_ms, "fallback_json"

    return [], rendered_at_ms, "none"


# ---------------------------------------------------------------------------
# Country Matching, Formatting & ntfy.sh Alerts
# ---------------------------------------------------------------------------

def match_target_country(num: PhoneNumber) -> Optional[Tuple[str, CountryConfig]]:
    """Match strictly by exact slug or ISO-2 countryCode."""
    if num.slug in TARGET_COUNTRIES:
        return num.slug, TARGET_COUNTRIES[num.slug]
    if num.country_code in TARGET_BY_CODE:
        return TARGET_BY_CODE[num.country_code]
    return None


def extract_national_digits(phone_number: str, dial_code: str) -> str:
    digits = re.sub(r"\D+", "", phone_number)
    if dial_code and digits.startswith(dial_code) and len(digits) > len(dial_code):
        return digits[len(dial_code):]
    return digits


def parse_iso_utc(iso_str: str) -> Optional[datetime]:
    try:
        cleaned = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_strictly_newer_iso(candidate_iso: Optional[str], existing_iso: Optional[str]) -> bool:
    """Return True iff candidate_iso parses to a UTC datetime strictly newer than existing_iso.

    Prevents stale multi-pod flip-flops AND avoids raw ISO string pitfalls
    (e.g. '2026-12-03T08:03:19Z' vs '2026-12-03T08:03:19.000000Z').
    """
    if not candidate_iso:
        return False
    cand_dt = parse_iso_utc(candidate_iso)
    if cand_dt is None:
        return False
    if not existing_iso:
        return True
    exist_dt = parse_iso_utc(existing_iso)
    if exist_dt is None:
        return True
    return cand_dt > exist_dt


_ROUTE_PRIORITY_INDEX: Dict[str, int] = {
    key: idx for idx, key in enumerate(ROUTE_PRIORITY_ORDER)
}


def sort_routes_by_priority(
    routes: List[Tuple[str, str, bool]],
) -> List[Tuple[str, str, bool]]:
    """Order routes so highest-value markets enter the 4-worker thread pool first."""
    return sorted(
        routes,
        key=lambda item: (_ROUTE_PRIORITY_INDEX.get(item[0], len(_ROUTE_PRIORITY_INDEX)), item[0]),
    )


def format_freshness(created_at_iso: str, now_utc: Optional[datetime] = None) -> Tuple[str, str]:
    """Return (relative_freshness, HH:MM) in UTC."""
    now = now_utc or datetime.now(timezone.utc)
    dt = parse_iso_utc(created_at_iso)
    if dt is None:
        return "unknown", "??:??"
    hhmm = dt.strftime("%H:%M")
    delta_sec = max(0, int((now - dt).total_seconds()))
    if delta_sec < 60:
        return "just now", hhmm
    mins = delta_sec // 60
    if mins < 60:
        return f"{mins}m ago", hhmm
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 24:
        return f"{hours}h {rem_mins}m ago" if rem_mins else f"{hours}h ago", hhmm
    days = hours // 24
    rem_hours = hours % 24
    return f"{days}d {rem_hours}h ago" if rem_hours else f"{days}d ago", hhmm


PKT_TZ = timezone(timedelta(hours=5))


def format_pkt_time(created_at_iso: str) -> str:
    """Convert UTC ISO timestamp to 12-hour PKT string (e.g. '09:03 AM')."""
    dt = parse_iso_utc(created_at_iso)
    if dt is None:
        return "??:??"
    return dt.astimezone(PKT_TZ).strftime("%I:%M %p")


def is_fresh_for_alert(
    created_at_iso: str,
    now_utc: Optional[datetime] = None,
    max_age_hours: float = MAX_ALERT_AGE_HOURS,
) -> bool:
    """Shield 1: Hard freshness gate. Return True iff createdAt parses and age <= max_age_hours."""
    if not created_at_iso:
        return False
    dt = parse_iso_utc(created_at_iso)
    if dt is None:
        return False
    now = now_utc or datetime.now(timezone.utc)
    return (now - dt) <= timedelta(hours=max_age_hours)


def build_number_alert_payload(
    topic: str,
    num: PhoneNumber,
    cfg: CountryConfig,
    now_utc: Optional[datetime] = None,
    is_test: bool = False,
    custom_message: Optional[str] = None,
) -> Dict[str, Any]:
    freshness, _ = format_freshness(num.created_at, now_utc)
    pkt_time = format_pkt_time(num.created_at)
    national_digits = extract_national_digits(num.phone_number, cfg.dial_code)
    digits_only = re.sub(r"[^0-9]", "", num.phone_number)
    e164 = f"+{digits_only}"
    prefix = "[TEST] " if is_test else ""

    # Always resolve canonical English slug so locale mirrors never leak /fr/ or /pt/ URLs
    if num.slug in TARGET_COUNTRIES:
        canonical_slug = num.slug
    elif num.country_code in TARGET_BY_CODE:
        canonical_slug = TARGET_BY_CODE[num.country_code][0]
    else:
        canonical_slug = num.slug
    url = f"{BASE_URL}/temporary-numbers/{canonical_slug}/{digits_only}"
    message = custom_message if custom_message is not None else f"{cfg.name} \u2022 Added {freshness} ({pkt_time} PKT)"

    return {
        "topic": topic,
        "title": f"{prefix}{cfg.flag_emoji} {num.friendly_phone_number}",
        "message": message,
        "priority": cfg.priority,
        "click": url,
        "actions": [
            {
                "action": "copy",
                "label": "Copy Local",
                "value": national_digits,
            },
            {
                "action": "copy",
                "label": "Copy Full",
                "value": e164,
            },
            {
                "action": "view",
                "label": "Open Inbox",
                "url": url,
                "clear": False,
            },
        ],
    }


def redact_secrets(text: str, extra_secrets: Tuple[str, ...] = ()) -> str:
    """Strictly mask secret values in logs or error messages before printing."""
    out = str(text)
    candidates = [
        *extra_secrets,
        os.environ.get("NTFY_TOPIC", ""),
        os.environ.get("GITHUB_PAT", ""),
        os.environ.get("ADMIN_TOKEN", ""),
    ]
    for secret in candidates:
        cleaned = str(secret or "").strip()
        if cleaned:
            out = out.replace(cleaned, "[REDACTED]")
    return out


def send_ntfy(payload: Dict[str, Any], dry_run: bool = False) -> bool:
    """Publish JSON payload to root https://ntfy.sh/ endpoint. Never logs topic."""
    title = payload.get("title", "")
    priority = payload.get("priority", 3)
    topic_val = str(payload.get("topic", ""))
    if dry_run:
        log(f"[DRY-RUN] Would send ntfy (priority={priority}): {title}")
        return True

    data = json.dumps(payload).encode("utf-8")
    for attempt in range(1, 4):
        req = urllib.request.Request(
            NTFY_ENDPOINT,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.status
                if 200 <= status < 300:
                    log(f"ntfy.sh HTTP {status} (priority={priority}): {title}")
                    return True
                log(f"WARN: ntfy.sh HTTP {status} on attempt {attempt}: {title}")
        except urllib.error.HTTPError as e:
            err_detail = ""
            try:
                raw_err = e.read().decode("utf-8", errors="replace")[:200]
                err_detail = f" body={redact_secrets(raw_err, (topic_val,))}"
            except Exception:
                pass
            log(f"WARN: ntfy.sh HTTPError {e.code} on attempt {attempt}: {title}{err_detail}")
        except Exception as e:
            safe_err = redact_secrets(str(e), (topic_val,))
            log(f"WARN: ntfy.sh network error on attempt {attempt} ({type(e).__name__}: {safe_err}): {title}")
        if attempt < 3:
            time.sleep(attempt)
    return False


# ---------------------------------------------------------------------------
# 3-Tier Clean Fetcher (curl_cffi -> urllib -> Playwright SSR)
# ---------------------------------------------------------------------------

class MultiTierFetcher:
    """Fetches esimplus.me RSC payloads using fast HTTP tiers with clean SSR fallback."""

    def __init__(self, allow_playwright: bool = True) -> None:
        self.allow_playwright = allow_playwright
        self.active_tier: str = "tier1_curl_cffi"
        self._curl_cffi_available = False
        try:
            import curl_cffi.requests  # type: ignore # noqa: F401
            self._curl_cffi_available = True
        except ImportError:
            self.active_tier = "tier2_urllib"
            log("INFO: curl_cffi not installed; starting on tier2_urllib")

    def _fetch_tier1_curl_cffi(self, route_key: str, path: str) -> FetchResult:
        from curl_cffi import requests as cf_requests  # type: ignore

        url = f"{BASE_URL}{path}?_rsc"
        t0 = time.perf_counter()
        try:
            with cf_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(url, headers=RSC_HEADERS, allow_redirects=False, timeout=15)
            elapsed = int((time.perf_counter() - t0) * 1000)
            text = resp.text or ""
            cf_mit = resp.headers.get("cf-mitigated")
            x_cache = resp.headers.get("x-nextjs-cache")
            nums, rendered_at, _ = (
                parse_rsc_payload(text, route_key) if resp.status_code == 200 and not cf_mit else ([], None, "none")
            )
            return FetchResult(
                route_key=route_key,
                url=url,
                status=resp.status_code,
                tier="tier1_curl_cffi",
                bytes_len=len(text),
                elapsed_ms=elapsed,
                cf_mitigated=cf_mit,
                x_nextjs_cache=x_cache,
                rendered_at_ms=rendered_at,
                numbers=nums,
            )
        except Exception as e:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return FetchResult(
                route_key=route_key,
                url=url,
                status=0,
                tier="tier1_curl_cffi",
                bytes_len=0,
                elapsed_ms=elapsed,
                cf_mitigated=None,
                x_nextjs_cache=None,
                rendered_at_ms=None,
                numbers=[],
                error=f"{type(e).__name__}: {e}",
            )

    def _fetch_tier2_urllib(self, route_key: str, path: str) -> FetchResult:
        url = f"{BASE_URL}{path}?_rsc"
        t0 = time.perf_counter()
        req = urllib.request.Request(url, headers=RSC_HEADERS, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                elapsed = int((time.perf_counter() - t0) * 1000)
                text = raw.decode("utf-8", errors="replace")
                cf_mit = resp.headers.get("cf-mitigated")
                x_cache = resp.headers.get("x-nextjs-cache")
                nums, rendered_at, _ = (
                    parse_rsc_payload(text, route_key) if resp.status == 200 and not cf_mit else ([], None, "none")
                )
                return FetchResult(
                    route_key=route_key,
                    url=url,
                    status=resp.status,
                    tier="tier2_urllib",
                    bytes_len=len(text),
                    elapsed_ms=elapsed,
                    cf_mitigated=cf_mit,
                    x_nextjs_cache=x_cache,
                    rendered_at_ms=rendered_at,
                    numbers=nums,
                )
        except urllib.error.HTTPError as e:
            elapsed = int((time.perf_counter() - t0) * 1000)
            cf_mit = e.headers.get("cf-mitigated") if e.headers else None
            return FetchResult(
                route_key=route_key,
                url=url,
                status=e.code,
                tier="tier2_urllib",
                bytes_len=0,
                elapsed_ms=elapsed,
                cf_mitigated=cf_mit,
                x_nextjs_cache=None,
                rendered_at_ms=None,
                numbers=[],
                error=f"HTTPError {e.code}",
            )
        except Exception as e:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return FetchResult(
                route_key=route_key,
                url=url,
                status=0,
                tier="tier2_urllib",
                bytes_len=0,
                elapsed_ms=elapsed,
                cf_mitigated=None,
                x_nextjs_cache=None,
                rendered_at_ms=None,
                numbers=[],
                error=f"{type(e).__name__}: {e}",
            )

    def _fetch_tier3_playwright_ssr(self, route_key: str, path: str) -> FetchResult:
        """Clean headless Chromium SSR document load (never solves/waits out challenges)."""
        url = f"{BASE_URL}{path}"
        t0 = time.perf_counter()
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            return FetchResult(
                route_key=route_key,
                url=url,
                status=0,
                tier="tier3_playwright",
                bytes_len=0,
                elapsed_ms=0,
                cf_mitigated=None,
                x_nextjs_cache=None,
                rendered_at_ms=None,
                numbers=[],
                error="playwright not installed",
            )

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(user_agent=RSC_HEADERS["User-Agent"])
                page = context.new_page()

                def _route_filter(route: Any) -> None:
                    req = route.request
                    if req.resource_type == "document" and "esimplus.me" in req.url:
                        route.continue_()
                    else:
                        route.abort()

                page.route("**/*", _route_filter)
                resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
                elapsed = int((time.perf_counter() - t0) * 1000)

                if resp is None:
                    browser.close()
                    return FetchResult(
                        route_key=route_key, url=url, status=0, tier="tier3_playwright",
                        bytes_len=0, elapsed_ms=elapsed, cf_mitigated=None,
                        x_nextjs_cache=None, rendered_at_ms=None, numbers=[],
                        error="empty navigation response",
                    )

                status = resp.status
                cf_mit = resp.headers.get("cf-mitigated")
                x_cache = resp.headers.get("x-nextjs-cache")
                html = resp.text() if status == 200 and not cf_mit else ""
                browser.close()

                if status != 200 or cf_mit or "<title>Just a moment...</title>" in html:
                    return FetchResult(
                        route_key=route_key, url=url, status=status, tier="tier3_playwright",
                        bytes_len=len(html), elapsed_ms=elapsed,
                        cf_mitigated=cf_mit or ("challenge" if "<title>Just a moment...</title>" in html else None),
                        x_nextjs_cache=x_cache, rendered_at_ms=None, numbers=[],
                        error="Blocked or gated by anti-bot challenge",
                    )

                nums, rendered_at, _ = parse_rsc_payload(html, route_key)
                return FetchResult(
                    route_key=route_key,
                    url=url,
                    status=status,
                    tier="tier3_playwright",
                    bytes_len=len(html),
                    elapsed_ms=elapsed,
                    cf_mitigated=None,
                    x_nextjs_cache=x_cache,
                    rendered_at_ms=rendered_at,
                    numbers=nums,
                )
        except Exception as e:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return FetchResult(
                route_key=route_key,
                url=url,
                status=0,
                tier="tier3_playwright",
                bytes_len=0,
                elapsed_ms=elapsed,
                cf_mitigated=None,
                x_nextjs_cache=None,
                rendered_at_ms=None,
                numbers=[],
                error=f"{type(e).__name__}: {e}",
            )

    def _run_tier(self, tier: str, route_key: str, path: str) -> FetchResult:
        if tier == "tier1_curl_cffi" and self._curl_cffi_available:
            return self._fetch_tier1_curl_cffi(route_key, path)
        if tier == "tier2_urllib":
            return self._fetch_tier2_urllib(route_key, path)
        if tier == "tier3_playwright" and self.allow_playwright:
            return self._fetch_tier3_playwright_ssr(route_key, path)
        return self._fetch_tier2_urllib(route_key, path)

    def fetch_route(self, route_key: str, path: str, stale_double_tap: bool = True) -> FetchResult:
        """Fetch a single route with automatic tier failover and 2.5s STALE Double-Tap."""
        tier_order = []
        if self._curl_cffi_available:
            tier_order.append("tier1_curl_cffi")
        tier_order.append("tier2_urllib")
        if self.allow_playwright:
            tier_order.append("tier3_playwright")

        # Try active tier first, then remaining tiers in order
        ordered = [self.active_tier] + [t for t in tier_order if t != self.active_tier]
        last_res: Optional[FetchResult] = None
        http_tier_statuses: Dict[str, Tuple[int, Optional[str]]] = {}

        for tier in ordered:
            res = self._run_tier(tier, route_key, path)
            if tier in ("tier1_curl_cffi", "tier2_urllib"):
                http_tier_statuses[tier] = (res.status, res.cf_mitigated)
            res.http_tier_statuses = dict(http_tier_statuses)
            last_res = res
            if res.ok:
                if tier != self.active_tier:
                    log(f"Switched active fetch tier -> {tier}")
                    self.active_tier = tier
                # STALE Double-Tap: capture newly regenerated HIT 2.5s later
                if stale_double_tap and (res.x_nextjs_cache or "").upper() == "STALE":
                    log(f"[{route_key}] x-nextjs-cache=STALE ({res.tier}); double-tapping in {STALE_DOUBLE_TAP_DELAY_SEC}s...")
                    time.sleep(STALE_DOUBLE_TAP_DELAY_SEC)
                    res2 = self._run_tier(tier, route_key, path)
                    if res2.ok:
                        res2.http_tier_statuses = dict(http_tier_statuses)
                        log(
                            f"[{route_key}] Double-tap => HTTP {res2.status} cache={res2.x_nextjs_cache} "
                            f"nums={len(res2.numbers)} renderedAt={res2.rendered_at_ms}"
                        )
                        return res2
                return res
            log(
                f"WARN: [{route_key}] {tier} failed => HTTP {res.status} "
                f"cf-mitigated={res.cf_mitigated} nums={len(res.numbers)} err={res.error}"
            )

        assert last_res is not None
        last_res.http_tier_statuses = dict(http_tier_statuses)
        return last_res


# ---------------------------------------------------------------------------
# State Persistence & Deduplication
# ---------------------------------------------------------------------------

def load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {
            "seen": {},
            "consecutiveFailures": 0,
            "alertedDown": False,
            "lastSuccessAt": None,
            "lastRenderedAt": None,
        }
    with state_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("seen", {})
    data.setdefault("consecutiveFailures", 0)
    data.setdefault("alertedDown", False)
    data.setdefault("lastSuccessAt", None)
    data.setdefault("lastRenderedAt", None)
    return data


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=False)
        f.write("\n")
    os.replace(tmp_path, state_path)


def prune_seen(
    seen: Dict[str, str],
    now_utc: Optional[datetime] = None,
    active_phones: Optional[set[str]] = None,
) -> int:
    """Shield 2: Live-safe 60-day pruning.

    Removes seen entries older than SEEN_RETENTION_DAYS ONLY if they are NOT
    present in `active_phones` (currently live on the site).
    """
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=SEEN_RETENTION_DAYS)
    active = active_phones or set()
    to_delete = []
    for phone, created_iso in seen.items():
        if phone in active:
            continue
        dt = parse_iso_utc(created_iso)
        if dt is not None and dt < cutoff:
            to_delete.append(phone)
    for phone in to_delete:
        del seen[phone]
    return len(to_delete)


# Backward-compatible alias
prune_old_seen = prune_seen


def merge_numbers(results: List[FetchResult]) -> Dict[str, PhoneNumber]:
    """Merge numbers across routes by phoneNumber, keeping earliest known createdAt."""
    merged: Dict[str, PhoneNumber] = {}
    for res in results:
        if not res.ok:
            continue
        for num in res.numbers:
            existing = merged.get(num.phone_number)
            if existing is None:
                merged[num.phone_number] = num
            else:
                # Keep earliest createdAt; prefer specific country route label when newer discovered there
                if num.created_at < existing.created_at:
                    merged[num.phone_number] = num
                elif existing.source_route == "main" and num.source_route != "main":
                    existing.source_route = num.source_route
    return merged


# ---------------------------------------------------------------------------
# Core Sweep Processing & Alerts
# ---------------------------------------------------------------------------

def stream_route_alerts(
    res: FetchResult,
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    dry_run: bool = False,
    remaining_alert_budget: int = MAX_ALERTS_PER_SWEEP,
    now_utc_override: Optional[datetime] = None,
) -> Tuple[int, int]:
    """Stream fresh allowlisted alerts immediately as a single route finishes on the main thread.

    Enforces Shield 1 (6h freshness), Shield 3 (shared per-cycle alert budget),
    and Shield 4 (immediate in-memory dedup) without waiting for slower routes.
    Returns: (newly_seen_count, alerts_sent_count)
    """
    if not res.ok:
        return 0, 0
    seen: Dict[str, str] = state["seen"]
    # First-run bootstrap stays silent across the full merged set in process_results()
    if len(seen) == 0:
        return 0, 0

    now_utc = now_utc_override or datetime.now(timezone.utc)
    fresh_allowlisted: List[Tuple[PhoneNumber, CountryConfig]] = []
    newly_seen_count = 0
    skipped_old_count = 0

    for num in res.numbers:
        if num.phone_number not in seen:
            seen[num.phone_number] = num.created_at
            newly_seen_count += 1
            matched = match_target_country(num)
            if matched is not None:
                _, cfg = matched
                if is_fresh_for_alert(num.created_at, now_utc=now_utc):
                    fresh_allowlisted.append((num, cfg))
                else:
                    skipped_old_count += 1

    if skipped_old_count > 0:
        log(f"Skipped {skipped_old_count} old/unseeded numbers on [{res.route_key}] (>{MAX_ALERT_AGE_HOURS}h)")

    alerts_sent = 0
    budget = max(0, int(remaining_alert_budget))
    if fresh_allowlisted and budget > 0:
        total_fresh = len(fresh_allowlisted)
        if total_fresh > budget:
            fresh_allowlisted.sort(key=lambda pair: pair[0].created_at, reverse=True)
            log(
                f"WARN: Cycle burst budget reached on [{res.route_key}] ({total_fresh} fresh > {budget} remaining); "
                f"capping push alerts to top {budget} newest (all {total_fresh} saved to state)."
            )
            fresh_allowlisted = fresh_allowlisted[:budget]

        fresh_allowlisted.sort(key=lambda pair: pair[0].created_at)
        log(f"NEW ALLOWLISTED DROPS DETECTED (streamed [{res.route_key}]): {len(fresh_allowlisted)}")
        for num, cfg in fresh_allowlisted:
            payload = build_number_alert_payload(topic, num, cfg, now_utc=now_utc, is_test=False)
            send_ntfy(payload, dry_run=dry_run)
            alerts_sent += 1
            if len(fresh_allowlisted) > 1:
                time.sleep(0.35)
    elif fresh_allowlisted and budget == 0:
        log(
            f"WARN: Shared per-cycle alert cap ({MAX_ALERTS_PER_SWEEP}) exhausted; "
            f"recorded {len(fresh_allowlisted)} additional fresh numbers from [{res.route_key}] silently."
        )

    # Persist immediately on real alert so no alerted number can be lost if the process is interrupted
    if alerts_sent > 0:
        us_nums = [n for n in res.numbers if n.country_code == "US" or n.slug == "united-states"]
        if us_nums:
            newest_us = max(us_nums, key=lambda n: parse_iso_utc(n.created_at) or datetime.min.replace(tzinfo=timezone.utc))
            if is_strictly_newer_iso(newest_us.created_at, state.get("newestUSCreatedAt")):
                state["newestUS"] = newest_us.friendly_phone_number
                state["newestUSCreatedAt"] = newest_us.created_at
        state["lastSuccessAt"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not dry_run:
            save_state(state_path, state)

    return newly_seen_count, alerts_sent


def drain_oracle_hits(
    hit_queue: "queue.Queue[OracleHit]",
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    dry_run: bool = False,
    remaining_alert_budget: int = MAX_ALERTS_PER_SWEEP,
    now_utc_override: Optional[datetime] = None,
    first_hit: Optional[OracleHit] = None,
    recorded_phones: Optional[set[str]] = None,
) -> Tuple[int, int]:
    """Drain queued Door 4 OracleHits on the main thread, alert immediately, and persist to state['seen'].

    Writes the exact canonical pure-digits key used by RSC sweeps so later RSC appearances
    emit 0 duplicate alerts and prune_seen() never evicts fresh Door 4 hits.
    Returns: (newly_seen_count, alerts_sent_count)
    """
    hits: List[OracleHit] = []
    if first_hit is not None:
        hits.append(first_hit)
    while True:
        try:
            hits.append(hit_queue.get_nowait())
        except queue.Empty:
            break
    if not hits:
        return 0, 0

    seen: Dict[str, str] = state["seen"]
    now_utc = now_utc_override or datetime.now(timezone.utc)
    budget = max(0, int(remaining_alert_budget))
    newly_seen = 0
    alerts_sent = 0

    for hit in hits:
        canonical_digits = re.sub(r"\D+", "", hit.phone_digits)
        if not canonical_digits:
            continue
        if hit.country_slug in TARGET_COUNTRIES:
            canonical_slug = hit.country_slug
            cfg = TARGET_COUNTRIES[canonical_slug]
        elif hit.country_code.upper() in TARGET_BY_CODE:
            canonical_slug, cfg = TARGET_BY_CODE[hit.country_code.upper()]
        else:
            continue

        if canonical_digits in seen:
            continue

        seen[canonical_digits] = hit.detected_at_utc
        newly_seen += 1
        if recorded_phones is not None:
            recorded_phones.add(canonical_digits)

        if alerts_sent < budget:
            friendly = format_friendly_from_digits(canonical_digits, cfg.dial_code)
            num = PhoneNumber(
                phone_number=canonical_digits,
                country_code=cfg.code,
                slug=canonical_slug,
                created_at=hit.detected_at_utc,
                friendly_phone_number=friendly,
                provider="live_oracle",
                source_route="door4-oracle",
            )
            if hit.sms_total == 0:
                msg = f"{cfg.name} \u2022 \U0001f7e2 Virgin (0 SMS) \u2022 Live Oracle"
            else:
                msg = f"{cfg.name} \u2022 \U0001f7e2 Fresh ({hit.sms_total} SMS) \u2022 Live Oracle"
            payload = build_number_alert_payload(
                topic,
                num,
                cfg,
                now_utc=now_utc,
                is_test=False,
                custom_message=msg,
            )
            log(f"NEW ALLOWLISTED DROP DETECTED (Door 4 Live Oracle [{canonical_slug}]): {friendly} ({hit.sms_total} SMS)")
            send_ntfy(payload, dry_run=dry_run)
            alerts_sent += 1
        else:
            log(
                f"WARN: Shared alert cap reached; recorded Door 4 hit +{canonical_digits} ({canonical_slug}) silently."
            )

    if newly_seen > 0:
        state["lastSuccessAt"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not dry_run:
            save_state(state_path, state)

    return newly_seen, alerts_sent


def wait_with_oracle_drain(
    hit_queue: "queue.Queue[OracleHit]",
    wait_seconds: float,
    on_hit: Callable[[OracleHit], None],
) -> None:
    """Sleep up to `wait_seconds`, waking within <50ms whenever a Door 4 OracleHit arrives."""
    if wait_seconds <= 0:
        return
    end_mono = time.monotonic() + float(wait_seconds)
    while True:
        rem = end_mono - time.monotonic()
        if rem <= 0.0:
            break
        try:
            hit = hit_queue.get(timeout=rem)
        except queue.Empty:
            break
        on_hit(hit)


def compute_mirror_initial_schedule(
    english_schedule: Dict[str, float],
    now_ts: float,
) -> Dict[str, float]:
    """Schedule Door 1 locale mirrors staggered +/-30s out-of-phase with their anchor English routes."""
    mirror_sched: Dict[str, float] = {}
    for m_key, _, _ in DROP_WINDOW_MIRROR_ROUTES:
        anchor = MIRROR_PAIR_ANCHORS.get(m_key, "main")
        anchor_ts = english_schedule.get(anchor, now_ts + 60.0)
        if (anchor_ts - now_ts) > (MIRROR_STAGGER_OFFSET_SEC + 10.0):
            mirror_sched[m_key] = anchor_ts - MIRROR_STAGGER_OFFSET_SEC
        else:
            mirror_sched[m_key] = anchor_ts + MIRROR_STAGGER_OFFSET_SEC
    return mirror_sched


def process_results(
    results: List[FetchResult],
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    active_tier: str,
    dry_run: bool = False,
    active_phones: Optional[set[str]] = None,
    allow_prune: bool = False,
    now_utc_override: Optional[datetime] = None,
    already_streamed_routes: Optional[set[str]] = None,
    streamed_new_count: int = 0,
    cycle_alerts_already_sent: int = 0,
    non_fatal_routes: Optional[FrozenSet[str]] = MIRROR_ROUTE_KEYS,
) -> Tuple[bool, Dict[str, PhoneNumber]]:
    """Process one batch of FetchResults, send alerts, update state when needed.

    Enforces all 4 anti-spam shields:
    1. Hard freshness gate (MAX_ALERT_AGE_HOURS = 6): old/unparseable numbers are
       silently recorded into state without sending alerts.
    2. Live-safe 60-day pruning: only runs when `allow_prune=True` (complete
       multi-route live set known) and never prunes any number in `active_phones`.
    3. Sweep burst circuit-breaker (MAX_ALERTS_PER_SWEEP = 8): caps individual
       push alerts per sweep while recording all discovered numbers in state.
    4. Immediate in-memory deduplication: every discovered number is inserted
       into `state["seen"]` immediately so subsequent ticks cannot re-alert.

    Routes listed in `already_streamed_routes` are NEVER double-processed for alerts.

    Returns: (state_modified, merged_numbers)
    """
    now_utc = now_utc_override or datetime.now(timezone.utc)
    ok_results = [r for r in results if r.ok]
    state_dirty = streamed_new_count > 0

    if not ok_results:
        # Auxiliary locale mirrors (Door 1) are strictly non-fatal: never increment consecutiveFailures
        if results and non_fatal_routes and all(r.route_key in non_fatal_routes for r in results):
            failed_keys = ", ".join(r.route_key for r in results)
            log(f"WARN: Auxiliary mirror route(s) failed ({failed_keys}); ignoring without failure penalty.")
            return state_dirty, {}

        state["consecutiveFailures"] = int(state.get("consecutiveFailures", 0)) + 1
        sample = results[0] if results else None
        status_info = f"HTTP {sample.status} (cf-mitigated={sample.cf_mitigated}, tier={sample.tier})" if sample else "no routes"
        log(f"ERROR: All {len(results)} routes failed! consecutiveFailures={state['consecutiveFailures']} | {status_info}")
        state_dirty = True

        if state["consecutiveFailures"] >= FAILURE_ALERT_THRESHOLD and not state.get("alertedDown", False):
            send_ntfy(
                {
                    "topic": topic,
                    "title": "eSIM Bot Alert: Fetch Blocked/Failing",
                    "message": (
                        f"All monitored endpoints failed {state['consecutiveFailures']} consecutive cycles.\n"
                        f"Last error: {status_info}\n"
                        f"Checked at: {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}"
                    ),
                    "priority": 3,
                    "tags": ["warning", "rotating_light"],
                },
                dry_run=dry_run,
            )
            state["alertedDown"] = True

        if state_dirty and not dry_run:
            save_state(state_path, state)
        return state_dirty, {}

    # At least one route succeeded
    merged = merge_numbers(ok_results)
    max_rendered = max((r.rendered_at_ms for r in ok_results if r.rendered_at_ms), default=None)
    us_nums = [n for n in merged.values() if n.country_code == "US" or n.slug == "united-states"]
    newest_us_obj = (
        max(us_nums, key=lambda n: parse_iso_utc(n.created_at) or datetime.min.replace(tzinfo=timezone.utc))
        if us_nums
        else None
    )

    # Recovery notification
    if state.get("alertedDown", False):
        send_ntfy(
            {
                "topic": topic,
                "title": "eSIM Bot Recovered",
                "message": (
                    f"Monitoring recovered after {state.get('consecutiveFailures', 0)} failed cycles.\n"
                    f"Active tier: {active_tier}\n"
                    f"Numbers visible: {len(merged)}"
                ),
                "priority": 3,
                "tags": ["white_check_mark"],
            },
            dry_run=dry_run,
        )
        state["alertedDown"] = False
        state["consecutiveFailures"] = 0
        state_dirty = True
    elif state.get("consecutiveFailures", 0) > 0:
        state["consecutiveFailures"] = 0
        state_dirty = True

    seen: Dict[str, str] = state["seen"]

    # First-run zero-spam seeding
    if len(seen) == 0:
        for phone, num in merged.items():
            seen[phone] = num.created_at

        newest_us_str = "none visible"
        if newest_us_obj:
            fresh, hhmm = format_freshness(newest_us_obj.created_at, now_utc)
            newest_us_str = f"{newest_us_obj.friendly_phone_number} (added {fresh}, {hhmm} UTC)"
            state["newestUS"] = newest_us_obj.friendly_phone_number
            state["newestUSCreatedAt"] = newest_us_obj.created_at

        arch_label = "GitHub Actions Python Engine" if os.environ.get("GITHUB_ACTIONS") == "true" else "Local/Daemon Python Engine"
        send_ntfy(
            {
                "topic": topic,
                "title": "eSIM Bot Armed & Monitoring",
                "message": (
                    f"Architecture: {arch_label}\n"
                    f"Active Fetch Tier: {active_tier}\n"
                    f"Seeded Numbers: {len(seen)} (zero spam)\n"
                    f"Newest US: {newest_us_str}"
                ),
                "priority": 3,
                "tags": ["white_check_mark", "satellite"],
            },
            dry_run=dry_run,
        )
        state["lastSuccessAt"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        if max_rendered:
            state["lastRenderedAt"] = max_rendered
        if not dry_run:
            save_state(state_path, state)
        log(f"Seeded {len(seen)} numbers on first run. Newest US: {newest_us_str}")
        return True, merged

    # Detect newly added numbers ONLY from routes not already streamed in this cycle
    streamed_set = already_streamed_routes or set()
    unstreamed_ok = [r for r in ok_results if r.route_key not in streamed_set]
    unstreamed_merged = merge_numbers(unstreamed_ok) if unstreamed_ok else {}

    fresh_allowlisted: List[Tuple[PhoneNumber, CountryConfig]] = []
    newly_seen_count = streamed_new_count
    skipped_old_count = 0

    for phone, num in unstreamed_merged.items():
        if phone not in seen:
            # Shield 4: Immediate in-memory deduplication (alerted or skipped)
            seen[phone] = num.created_at
            newly_seen_count += 1
            matched = match_target_country(num)
            if matched is not None:
                _, cfg = matched
                # Shield 1: Hard freshness gate (<= MAX_ALERT_AGE_HOURS)
                if is_fresh_for_alert(num.created_at, now_utc=now_utc):
                    fresh_allowlisted.append((num, cfg))
                else:
                    skipped_old_count += 1

    if skipped_old_count > 0:
        log(f"Skipped {skipped_old_count} old/unseeded numbers (>{MAX_ALERT_AGE_HOURS}h)")

    # Shield 3: Sweep burst circuit-breaker (respecting shared per-cycle alert budget)
    remaining_budget = max(0, MAX_ALERTS_PER_SWEEP - int(cycle_alerts_already_sent))
    if fresh_allowlisted and remaining_budget > 0:
        total_fresh = len(fresh_allowlisted)
        if total_fresh > remaining_budget:
            fresh_allowlisted.sort(key=lambda pair: pair[0].created_at, reverse=True)
            log(
                f"WARN: Burst cap reached ({total_fresh} fresh drops > {remaining_budget}); "
                f"capping push alerts to top {remaining_budget} newest (all {total_fresh} saved to state)."
            )
            fresh_allowlisted = fresh_allowlisted[:remaining_budget]

        # Dispatch oldest-to-newest so absolute newest sits at top of Android notification shade
        fresh_allowlisted.sort(key=lambda pair: pair[0].created_at)
        log(f"NEW ALLOWLISTED DROPS DETECTED: {len(fresh_allowlisted)}")
        for num, cfg in fresh_allowlisted:
            payload = build_number_alert_payload(topic, num, cfg, now_utc=now_utc, is_test=False)
            send_ntfy(payload, dry_run=dry_run)
            if len(fresh_allowlisted) > 1:
                time.sleep(0.35)

    # Shield 2: Live-safe 60-day pruning ONLY when we have the full live set across all routes
    pruned = 0
    if allow_prune:
        live_set = active_phones if active_phones is not None else set(merged.keys())
        pruned = prune_seen(seen, now_utc=now_utc, active_phones=live_set)

    if newly_seen_count > 0 or pruned > 0:
        state_dirty = True

    # Datetime-monotonic newestUS guard (never flips backwards on stale multi-pod responses)
    if newest_us_obj and is_strictly_newer_iso(newest_us_obj.created_at, state.get("newestUSCreatedAt")):
        state["newestUS"] = newest_us_obj.friendly_phone_number
        state["newestUSCreatedAt"] = newest_us_obj.created_at
        state_dirty = True

    last_ok_dt = parse_iso_utc(state.get("lastSuccessAt") or "")
    if last_ok_dt is None or (now_utc - last_ok_dt) >= timedelta(hours=3, minutes=30):
        state_dirty = True

    if state_dirty:
        state["lastSuccessAt"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        if max_rendered:
            state["lastRenderedAt"] = max_rendered
        if not dry_run:
            save_state(state_path, state)
        log(f"State updated: +{newly_seen_count} seen, -{pruned} pruned, total={len(seen)}")

    return state_dirty, merged


def send_live_test_alert(merged: Dict[str, PhoneNumber], topic: str, dry_run: bool = False) -> bool:
    """Send 1 realistic [TEST] 3-button alert using the current live newest US number."""
    us_nums = sorted(
        [n for n in merged.values() if n.country_code == "US" or n.slug == "united-states"],
        key=lambda n: n.created_at,
        reverse=True,
    )
    if not us_nums:
        log("WARN: Cannot send test alert — no US number in live response")
        return False
    newest_us = us_nums[0]
    cfg = TARGET_COUNTRIES["united-states"]
    payload = build_number_alert_payload(topic, newest_us, cfg, is_test=True)
    return send_ntfy(payload, dry_run=dry_run)


# ---------------------------------------------------------------------------
# Sweep & Scheduling Modes
# ---------------------------------------------------------------------------

def run_parallel_sweep(
    fetcher: MultiTierFetcher,
    routes: List[Tuple[str, str, bool]],
    on_route_result: Optional[Callable[[FetchResult], None]] = None,
) -> List[FetchResult]:
    """Fetch selected routes in priority order (max 4 workers) with optional per-route streaming callback."""
    ordered_routes = sort_routes_by_priority(routes)
    results: List[FetchResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(ordered_routes))) as pool:
        future_map = {
            pool.submit(fetcher.fetch_route, key, path, True): key
            for key, path, _ in ordered_routes
        }
        for fut in concurrent.futures.as_completed(future_map):
            res = fut.result()
            results.append(res)
            if res.ok:
                log(
                    f"[{res.route_key:<14}] HTTP {res.status} ({res.tier}) | "
                    f"{res.bytes_len}B | {res.elapsed_ms}ms | cache={res.x_nextjs_cache} | "
                    f"nums={len(res.numbers)} | renderedAt={res.rendered_at_ms}"
                )
            if on_route_result is not None:
                on_route_result(res)
    return results


def compute_next_poll_ts(res: FetchResult, is_core: bool, now_ts: float) -> float:
    """Lock next poll tightly to Next.js 60s ISR expiry (`renderedAt + 61.5s`)."""
    jitter = random.uniform(-1.5, 1.5) if is_core else random.uniform(2.0, 14.0)
    if res.ok and res.rendered_at_ms:
        isr_expiry = (res.rendered_at_ms / 1000.0) + (61.5 if is_core else 64.0) + jitter
        min_wait = 15.0 if is_core else 45.0
        max_wait = 68.0 if is_core else 95.0
        return max(now_ts + min_wait, min(isr_expiry, now_ts + max_wait))
    return now_ts + (45.0 if is_core else 75.0) + random.uniform(0, 5.0)


def _ensure_both_critical_checked(
    fetcher: MultiTierFetcher,
    cycle_results: List[FetchResult],
    route_lookup: Dict[str, Tuple[str, bool]],
) -> List[FetchResult]:
    """If one critical route hit 403/challenge mid-loop, verify the other too."""
    by_key = {r.route_key: r for r in cycle_results}
    any_crit_burned = any(k in by_key and is_route_http_burned(by_key[k]) for k in CRITICAL_ROUTES)
    if not any_crit_burned:
        return cycle_results
    extra: List[FetchResult] = []
    for k in CRITICAL_ROUTES:
        if k not in by_key and k in route_lookup:
            path, _ = route_lookup[k]
            res = fetcher.fetch_route(k, path, stale_double_tap=False)
            extra.append(res)
    return cycle_results + extra if extra else cycle_results


def run_single_mode(
    fetcher: MultiTierFetcher,
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    send_test: bool = False,
    dry_run: bool = False,
    allow_ip_handoff: bool = False,
) -> Tuple[int, bool, int]:
    """Execute a single parallel sweep with optional fast-fail IP handoff.

    Returns: (exit_code, retry_needed, remaining_minutes)
    """
    results = run_parallel_sweep(fetcher, MONITORED_ROUTES)

    if allow_ip_handoff and is_burned_ip(results):
        # Flush any non-critical ok numbers if present, without incrementing consecutiveFailures or pruning
        ok_only = [r for r in results if r.ok]
        if ok_only:
            process_results(ok_only, state, state_path, topic, fetcher.active_tier, dry_run=dry_run, allow_prune=False)
        rem_min = compute_remaining_minutes(60.0, "single")
        log(f"Runner IP challenged (403); handing off to fresh runner IP (remaining: {rem_min}m).")
        write_github_output(True, rem_min)
        return 0, True, rem_min

    # Only allow pruning when ALL monitored routes succeeded in this sweep
    all_routes_ok = len([r for r in results if r.ok]) == len(MONITORED_ROUTES)
    _, merged = process_results(
        results,
        state,
        state_path,
        topic,
        fetcher.active_tier,
        dry_run=dry_run,
        allow_prune=all_routes_ok,
    )
    write_github_output(False, 0)

    if send_test:
        if not merged:
            log("WARN: Skipping test alert because no live numbers were fetched.")
            return 1, False, 0
        ok = send_live_test_alert(merged, topic, dry_run=dry_run)
        if not ok:
            return 1, False, 0

    return (0 if any(r.ok for r in results) else 2), False, 0


def run_drop_window(
    fetcher: MultiTierFetcher,
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    duration_minutes: float,
    dry_run: bool = False,
    send_test: bool = False,
    allow_ip_handoff: bool = False,
    enable_paid_oracle: bool = True,
    oracle_watcher_factory: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, int]:
    """Run ISR-expiry-locked polling loop for `duration_minutes` (clamped 1..42).

    Includes:
    - All 9 English MONITORED_ROUTES (priority-ordered, per-route streaming)
    - Door 1: 2 drop-window-only staggered locale mirrors (fr-main, pt-us)
    - Door 4: Isolated background PaidOracleWatcher with <50ms event-driven wake-up

    Returns: (retry_needed, remaining_minutes)
    """
    clamped_duration = max(1.0, min(42.0, float(duration_minutes)))
    start_ts = time.time()
    deadline = start_ts + (clamped_duration * 60.0)
    log(
        f"Starting drop-window loop for {clamped_duration:.1f} min across "
        f"{len(MONITORED_ROUTES)} English + {len(DROP_WINDOW_MIRROR_ROUTES)} mirror routes "
        f"(allow_ip_handoff={allow_ip_handoff}, door4_oracle={enable_paid_oracle})..."
    )

    # Door 4: Isolated background strike-window Paid-Diff -> Live Oracle thread
    hit_queue: "queue.Queue[OracleHit]" = queue.Queue()
    oracle_stop = threading.Event()
    oracle_watcher: Optional[Any] = None
    oracle_live_phones: set[str] = set()
    oracle_alerts_this_window = [0]

    if enable_paid_oracle and len(state["seen"]) > 0:
        initial_seen = frozenset(re.sub(r"\D+", "", str(k)) for k in state["seen"].keys())
        prefixes = extract_country_prefixes(state["seen"])
        if oracle_watcher_factory is not None:
            oracle_watcher = oracle_watcher_factory(
                initial_seen_digits=initial_seen,
                country_prefixes=prefixes,
                hit_queue=hit_queue,
                stop_event=oracle_stop,
            )
        else:
            oracle_watcher = PaidOracleWatcher(
                initial_seen_digits=initial_seen,
                country_prefixes=prefixes,
                hit_queue=hit_queue,
                stop_event=oracle_stop,
                log_fn=log,
            )
        oracle_watcher.start()

    def _drain_oracle(first_hit: Optional[OracleHit] = None, cycle_budget_used: int = 0) -> int:
        rem_budget = max(0, MAX_ALERTS_PER_SWEEP - max(cycle_budget_used, oracle_alerts_this_window[0]))
        _, n_sent = drain_oracle_hits(
            hit_queue,
            state,
            state_path,
            topic,
            dry_run=dry_run,
            remaining_alert_budget=rem_budget,
            first_hit=first_hit,
            recorded_phones=oracle_live_phones,
        )
        oracle_alerts_this_window[0] += n_sent
        return n_sent

    def _make_cycle_streamer() -> Tuple[Callable[[FetchResult], None], Dict[str, Any]]:
        tracker: Dict[str, Any] = {
            "streamed_keys": set(),
            "new_count": 0,
            "alerts_sent": 0,
        }

        def _on_res(res: FetchResult) -> None:
            if not res.ok or len(state["seen"]) == 0:
                return
            rem_budget = max(0, MAX_ALERTS_PER_SWEEP - tracker["alerts_sent"])
            n_new, n_sent = stream_route_alerts(
                res,
                state,
                state_path,
                topic,
                dry_run=dry_run,
                remaining_alert_budget=rem_budget,
            )
            tracker["streamed_keys"].add(res.route_key)
            tracker["new_count"] += n_new
            tracker["alerts_sent"] += n_sent

        return _on_res, tracker

    try:
        # Initial full sweep across the 9 English routes (0ms blocking from Door 4)
        init_cb, init_tracker = _make_cycle_streamer()
        results = run_parallel_sweep(fetcher, MONITORED_ROUTES, on_route_result=init_cb)
        _drain_oracle(cycle_budget_used=init_tracker["alerts_sent"])

        # Track latest live phone set per English route so partial/mirror failures NEVER skew allow_prune
        english_live_by_route: Dict[str, set[str]] = {}
        for r in results:
            if r.ok and r.route_key not in MIRROR_ROUTE_KEYS:
                english_live_by_route[r.route_key] = {n.phone_number for n in r.numbers}

        if allow_ip_handoff and is_burned_ip(results):
            ok_only = [r for r in results if r.ok]
            if ok_only:
                process_results(
                    ok_only,
                    state,
                    state_path,
                    topic,
                    fetcher.active_tier,
                    dry_run=dry_run,
                    allow_prune=False,
                    already_streamed_routes=init_tracker["streamed_keys"],
                    streamed_new_count=init_tracker["new_count"],
                    cycle_alerts_already_sent=init_tracker["alerts_sent"],
                )
            rem_min = compute_remaining_minutes(deadline - time.time(), "drop-window")
            log(f"Runner IP challenged (403); handing off to fresh runner IP (remaining: {rem_min}m).")
            write_github_output(True, rem_min)
            return True, rem_min

        all_live = (set().union(*english_live_by_route.values()) if english_live_by_route else set()) | oracle_live_phones
        all_routes_known = len(english_live_by_route) == len(MONITORED_ROUTES)
        _, merged = process_results(
            results,
            state,
            state_path,
            topic,
            fetcher.active_tier,
            dry_run=dry_run,
            active_phones=all_live,
            allow_prune=all_routes_known,
            already_streamed_routes=init_tracker["streamed_keys"],
            streamed_new_count=init_tracker["new_count"],
            cycle_alerts_already_sent=init_tracker["alerts_sent"],
        )

        if send_test and merged:
            send_live_test_alert(merged, topic, dry_run=dry_run)

        now_ts = time.time()
        by_key = {r.route_key: r for r in results}
        schedule: Dict[str, float] = {}
        for key, _, is_core in MONITORED_ROUTES:
            res = by_key.get(key)
            schedule[key] = compute_next_poll_ts(res, is_core, now_ts) if res else now_ts + 60.0

        # Door 1: Initialize staggered +30s schedule for fr-main and pt-us mirrors
        schedule.update(compute_mirror_initial_schedule(schedule, now_ts))

        all_drop_routes = list(MONITORED_ROUTES) + list(DROP_WINDOW_MIRROR_ROUTES)
        route_lookup = {key: (path, is_core) for key, path, is_core in all_drop_routes}

        cycle = 1
        consecutive_burned_sweeps = 0
        while time.time() < deadline:
            _drain_oracle()
            now_ts = time.time()
            next_due = min(schedule.values())
            sleep_sec = next_due - now_ts
            if sleep_sec > 0:
                remaining = deadline - now_ts
                if remaining <= 2.0:
                    break
                wait_with_oracle_drain(
                    hit_queue,
                    min(sleep_sec, remaining),
                    on_hit=lambda hit: _drain_oracle(first_hit=hit),
                )

            now_ts = time.time()
            if now_ts >= deadline:
                break

            # Gather all routes due within the next 3 seconds to batch cleanly
            due_routes = [
                (key, route_lookup[key][0], route_lookup[key][1])
                for key, ts in schedule.items()
                if ts <= now_ts + 3.0
            ]
            if not due_routes:
                continue

            cycle += 1
            cycle_cb, cycle_tracker = _make_cycle_streamer()
            cycle_results = run_parallel_sweep(fetcher, due_routes, on_route_result=cycle_cb)
            _drain_oracle(cycle_budget_used=cycle_tracker["alerts_sent"])

            for r in cycle_results:
                if r.ok and r.route_key not in MIRROR_ROUTE_KEYS:
                    english_live_by_route[r.route_key] = {n.phone_number for n in r.numbers}

            if allow_ip_handoff:
                # Only evaluate IP handoff on English critical routes (never on mirror failures)
                english_cycle = [r for r in cycle_results if r.route_key not in MIRROR_ROUTE_KEYS]
                if english_cycle:
                    checked_english = _ensure_both_critical_checked(fetcher, english_cycle, route_lookup)
                    extra = [r for r in checked_english if r not in english_cycle]
                    if extra:
                        cycle_results = cycle_results + extra
                        for r in extra:
                            if r.ok and r.route_key not in MIRROR_ROUTE_KEYS:
                                english_live_by_route[r.route_key] = {n.phone_number for n in r.numbers}
                    if is_burned_ip(checked_english):
                        consecutive_burned_sweeps += 1
                        ok_only = [r for r in cycle_results if r.ok]
                        if ok_only:
                            process_results(
                                ok_only,
                                state,
                                state_path,
                                topic,
                                fetcher.active_tier,
                                dry_run=dry_run,
                                allow_prune=False,
                                already_streamed_routes=cycle_tracker["streamed_keys"],
                                streamed_new_count=cycle_tracker["new_count"],
                                cycle_alerts_already_sent=cycle_tracker["alerts_sent"],
                            )
                        rem_sec = deadline - time.time()
                        if consecutive_burned_sweeps >= 2 and rem_sec >= 180.0:
                            rem_min = compute_remaining_minutes(rem_sec, "drop-window")
                            log(f"Runner IP challenged (403); handing off to fresh runner IP (remaining: {rem_min}m).")
                            write_github_output(True, rem_min)
                            return True, rem_min
                        post_ts = time.time()
                        for ck in CRITICAL_ROUTES:
                            schedule[ck] = post_ts + 15.0
                        for res in cycle_results:
                            if res.route_key not in CRITICAL_ROUTES:
                                _, is_core = route_lookup[res.route_key]
                                schedule[res.route_key] = compute_next_poll_ts(res, is_core, post_ts)
                        continue
                    consecutive_burned_sweeps = 0

            # Pass cumulative English live set + Door 4 oracle phones so prune_seen never evicts live/fresh hits
            all_live = (set().union(*english_live_by_route.values()) if english_live_by_route else set()) | oracle_live_phones
            all_routes_known = len(english_live_by_route) == len(MONITORED_ROUTES)
            process_results(
                cycle_results,
                state,
                state_path,
                topic,
                fetcher.active_tier,
                dry_run=dry_run,
                active_phones=all_live,
                allow_prune=all_routes_known,
                already_streamed_routes=cycle_tracker["streamed_keys"],
                streamed_new_count=cycle_tracker["new_count"],
                cycle_alerts_already_sent=cycle_tracker["alerts_sent"],
            )

            post_ts = time.time()
            for res in cycle_results:
                _, is_core = route_lookup[res.route_key]
                schedule[res.route_key] = compute_next_poll_ts(res, is_core, post_ts)

        elapsed_min = (time.time() - start_ts) / 60.0
        log(f"Drop-window loop completed cleanly after {elapsed_min:.1f} min ({cycle} cycles).")
        write_github_output(False, 0)
        return False, 0
    finally:
        oracle_stop.set()
        if oracle_watcher is not None:
            oracle_watcher.join(timeout=3.0)
        _drain_oracle()


def run_daemon(
    fetcher: MultiTierFetcher,
    state: Dict[str, Any],
    state_path: Path,
    topic: str,
    dry_run: bool = False,
) -> None:
    """Continuous 24/7 mode for local PC, Oracle VM, or Android Termux."""
    log("Starting 24/7 daemon mode (drop-window precision at 00/04/08/12/16/20 UTC, 10m heartbeat off-hours)...")
    while True:
        now_utc = datetime.now(timezone.utc)
        if now_utc.hour in DROP_UTC_HOURS and now_utc.minute < 40:
            remaining_min = max(2.0, 40.0 - now_utc.minute)
            run_drop_window(fetcher, state, state_path, topic, duration_minutes=remaining_min, dry_run=dry_run)
        else:
            results = run_parallel_sweep(fetcher, MONITORED_ROUTES)
            all_ok = len([r for r in results if r.ok]) == len(MONITORED_ROUTES)
            process_results(results, state, state_path, topic, fetcher.active_tier, dry_run=dry_run, allow_prune=all_ok)
            # Sleep until next 10-minute mark or upcoming drop hour :00
            now_utc = datetime.now(timezone.utc)
            next_hour = (now_utc.hour + 1) % 24
            if next_hour in DROP_UTC_HOURS and now_utc.minute >= 50:
                sleep_sec = max(10, (60 - now_utc.minute) * 60 - now_utc.second)
            else:
                sleep_sec = 600
            log(f"Off-hour heartbeat complete; sleeping {sleep_sec}s...")
            time.sleep(sleep_sec)


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="eSIM Plus Temporary Numbers Alert Monitor")
    parser.add_argument("--mode", choices=["single", "drop-window", "daemon"], default="single")
    parser.add_argument("--duration-minutes", type=float, default=42.0, help="Duration (1..42) for drop-window mode")
    parser.add_argument("--state-file", type=str, default="state/seen.json", help="Path to persistent JSON state")
    parser.add_argument("--send-test-alert", action="store_true", help="Send one realistic [TEST] US alert")
    parser.add_argument("--dry-run", action="store_true", help="Fetch & parse without sending alerts or saving state")
    parser.add_argument("--no-playwright", action="store_true", help="Disable Tier 3 Playwright fallback")
    parser.add_argument("--allow-ip-handoff", action="store_true", help="Fast-fail and hand off to a fresh runner IP if burned")
    parser.add_argument("--probe-only", action="store_true", help="Quick 1-route HTTP tier probe (exit 0 if HTTP works, 42 if Playwright needed)")
    args = parser.parse_args()

    if args.probe_only:
        probe_fetcher = MultiTierFetcher(allow_playwright=False)
        res = probe_fetcher.fetch_route("main", "/temporary-numbers", stale_double_tap=False)
        if res.ok:
            log(f"Probe OK via {res.tier}: HTTP {res.status} ({len(res.numbers)} numbers, {res.elapsed_ms}ms)")
            return 0
        log(f"Probe HTTP tiers blocked/failed (HTTP {res.status}, cf-mitigated={res.cf_mitigated}); Playwright fallback needed.")
        return 42

    topic = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", "").strip())
    if not topic and not args.dry_run:
        log("ERROR: NTFY_TOPIC environment variable is not set.")
        write_github_output(False, 0)
        return 1

    state_path = Path(args.state_file)
    state = load_state(state_path)
    # Never launch slow Playwright on burned IPs when handoff to a fresh runner IP is enabled
    allow_pw = (not args.no_playwright) and (not args.allow_ip_handoff)
    fetcher = MultiTierFetcher(allow_playwright=allow_pw)

    if args.mode == "single":
        rc, _, _ = run_single_mode(
            fetcher=fetcher,
            state=state,
            state_path=state_path,
            topic=topic,
            send_test=args.send_test_alert,
            dry_run=args.dry_run,
            allow_ip_handoff=args.allow_ip_handoff,
        )
        return rc

    if args.mode == "drop-window":
        clamped_minutes = max(1, min(42, int(round(args.duration_minutes))))
        run_drop_window(
            fetcher=fetcher,
            state=state,
            state_path=state_path,
            topic=topic,
            duration_minutes=clamped_minutes,
            dry_run=args.dry_run,
            send_test=args.send_test_alert,
            allow_ip_handoff=args.allow_ip_handoff,
        )
        return 0

    run_daemon(fetcher=fetcher, state=state, state_path=state_path, topic=topic, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
