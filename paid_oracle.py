"""Door 4 — Isolated Strike-Window Paid-Storefront Diff -> Live Oracle Watcher.

Runs strictly inside drop-window hours (00/04/08/12/16/20 UTC) in its own daemon
thread with dedicated per-thread curl_cffi Chrome HTTP/2 sessions:

- Delayed-boot guard: exits immediately (0 requests) if started outside a drop hour
  or after :03:15 UTC (e.g. late attempt_2 IP handoff).
- Phase 0 (<= :03:15): fast parallel pre-drop baseline of 7 uncached paid storefronts
  (/virtual-phone-number/*) with 0 oracle calls.
- Phase 1 (:03:25..:07:30): fair, prefix-prioritized strike window polling every ~42s,
  probing vanished DIDs strictly via uncached GET /api/sms-receiver/{digits}/sms?perPage=1
  (NEVER against HTML inbox pages, which cache 404 for 30m).
- Total isolation: any HTTP 403/429/cf-mitigated trips a self-contained circuit breaker
  without ever blocking RSC polling, mutating state, or triggering an IP handoff.
"""

from __future__ import annotations

import concurrent.futures
import json
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from config import (
    BASE_URL,
    DROP_UTC_HOURS,
    PAID_ORACLE_BASELINE_MAX_SEC,
    PAID_ORACLE_COUNTRIES,
    PAID_ORACLE_END_SEC,
    PAID_ORACLE_MAX_PROBES_PER_COUNTRY_PASS,
    PAID_ORACLE_MAX_PROBES_PER_PASS,
    PAID_ORACLE_MAX_PROBES_PER_WINDOW,
    PAID_ORACLE_MAX_SMS_TOTAL,
    PAID_ORACLE_POLL_INTERVAL_SEC,
    PAID_ORACLE_REQUEST_PAUSE_SEC,
    PAID_ORACLE_START_SEC,
    TARGET_COUNTRIES,
)

PAID_NUMBER_RE = re.compile(r'"(?:phoneNumber|number|phone)"\s*:\s*"(\+?\d{9,15})"')

PAID_HTML_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
ORACLE_JSON_HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}

# Fetcher return signature: (http_status, response_text, cf_mitigated_header)
HttpFetchFn = Callable[[str], Tuple[int, str, Optional[str]]]


@dataclass(frozen=True)
class OracleHit:
    phone_digits: str
    country_slug: str
    country_code: str
    sms_total: int
    detected_at_utc: str


def extract_paid_digits(html: str) -> Set[str]:
    """Extract normalized pure-digit DIDs from an uncached /virtual-phone-number/* page."""
    if not html:
        return set()
    haystack = html.replace('\\"', '"')
    digits_set: Set[str] = set()
    for raw in PAID_NUMBER_RE.findall(haystack):
        cleaned = re.sub(r"\D+", "", raw)
        if 9 <= len(cleaned) <= 15:
            digits_set.add(cleaned)
    return digits_set


def extract_country_prefixes(
    seen_map: Dict[str, str],
    countries: Tuple[Tuple[str, str, str], ...] = PAID_ORACLE_COUNTRIES,
    prefix_len: int = 6,
) -> Dict[str, FrozenSet[str]]:
    """Build per-country known 6-digit DID prefixes from state['seen'] for prefix-affinity sorting."""
    by_slug: Dict[str, Set[str]] = {slug: set() for slug, _, _ in countries}
    dial_pairs: List[Tuple[str, str]] = []
    for slug, _, _ in countries:
        cfg = TARGET_COUNTRIES.get(slug)
        if cfg and cfg.dial_code:
            dial_pairs.append((slug, cfg.dial_code))
    # Sort longest dial code first so 3-digit codes (358) match before shorter ones
    dial_pairs.sort(key=lambda pair: -len(pair[1]))

    for raw_key in seen_map.keys():
        digits = re.sub(r"\D+", "", str(raw_key))
        if len(digits) < prefix_len:
            continue
        for slug, dial in dial_pairs:
            if digits.startswith(dial):
                by_slug[slug].add(digits[:prefix_len])
                break

    return {slug: frozenset(stems) for slug, stems in by_slug.items()}


def format_friendly_from_digits(phone_digits: str, dial_code: str) -> str:
    """Format pure digits into a readable E.164 display string matching esimplus.me style."""
    digits = re.sub(r"\D+", "", phone_digits)
    if dial_code and digits.startswith(dial_code) and len(digits) > len(dial_code):
        local = digits[len(dial_code):]
    else:
        return f"+{digits}"

    if dial_code == "1" and len(local) == 10:
        return f"+1 {local[:3]}-{local[3:6]}-{local[6:]}"
    if dial_code == "44" and len(local) == 10:
        return f"+44 {local[:4]} {local[4:]}"
    if dial_code == "358" and len(local) >= 8:
        return f"+358 {local[:2]} {local[2:]}"
    if dial_code == "61" and len(local) == 9:
        return f"+61 {local[:3]} {local[3:6]} {local[6:]}"
    if dial_code == "48" and len(local) == 9:
        return f"+48 {local[:3]} {local[3:6]} {local[6:]}"
    if dial_code == "55" and len(local) == 11:
        return f"+55 {local[:2]} {local[2:7]}-{local[7:]}"
    return f"+{dial_code} {local}"


def parse_oracle_sms_total(body_text: str) -> Optional[int]:
    """Safely parse sms_total from /api/sms-receiver/{digits}/sms JSON response."""
    try:
        data = json.loads(body_text)
    except (ValueError, TypeError):
        return None
    if isinstance(data, dict):
        pag = data.get("pagination")
        if isinstance(pag, dict) and isinstance(pag.get("total"), int) and pag["total"] >= 0:
            return pag["total"]
        items = data.get("data")
        if isinstance(items, list):
            return len(items)
        return 0
    if isinstance(data, list):
        return len(data)
    return None


def _is_circuit_trip(status: int, cf_mitigated: Optional[str]) -> bool:
    return status in (403, 429) or bool(cf_mitigated)


def _default_log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


class PaidOracleWatcher:
    """Isolated background daemon watching uncached paid storefronts -> live SMS oracle."""

    def __init__(
        self,
        initial_seen_digits: FrozenSet[str],
        country_prefixes: Dict[str, FrozenSet[str]],
        hit_queue: "queue.Queue[OracleHit]",
        stop_event: threading.Event,
        *,
        countries: Tuple[Tuple[str, str, str], ...] = PAID_ORACLE_COUNTRIES,
        now_fn: Optional[Callable[[], datetime]] = None,
        storefront_fetcher: Optional[HttpFetchFn] = None,
        oracle_fetcher: Optional[HttpFetchFn] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        log_fn: Callable[[str], None] = _default_log,
        baseline_max_sec: int = PAID_ORACLE_BASELINE_MAX_SEC,
        start_sec: int = PAID_ORACLE_START_SEC,
        end_sec: int = PAID_ORACLE_END_SEC,
        poll_interval_sec: float = PAID_ORACLE_POLL_INTERVAL_SEC,
        request_pause_sec: float = PAID_ORACLE_REQUEST_PAUSE_SEC,
        max_probes_per_country_pass: int = PAID_ORACLE_MAX_PROBES_PER_COUNTRY_PASS,
        max_probes_per_pass: int = PAID_ORACLE_MAX_PROBES_PER_PASS,
        max_probes_per_window: int = PAID_ORACLE_MAX_PROBES_PER_WINDOW,
        max_sms_total: int = PAID_ORACLE_MAX_SMS_TOTAL,
    ) -> None:
        self.initial_seen_digits = initial_seen_digits
        self.country_prefixes = country_prefixes
        self.hit_queue = hit_queue
        self.stop_event = stop_event
        self.countries = countries
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._storefront_fetcher = storefront_fetcher
        self._oracle_fetcher = oracle_fetcher
        self._sleep_fn = sleep_fn
        self._log = log_fn

        self.baseline_max_sec = int(baseline_max_sec)
        self.start_sec = int(start_sec)
        self.end_sec = int(end_sec)
        self.poll_interval_sec = float(poll_interval_sec)
        self.request_pause_sec = float(request_pause_sec)
        self.max_probes_per_country_pass = int(max_probes_per_country_pass)
        self.max_probes_per_pass = int(max_probes_per_pass)
        self.max_probes_per_window = int(max_probes_per_window)
        self.max_sms_total = int(max_sms_total)

        self._thread: Optional[threading.Thread] = None
        self.circuit_tripped = False
        self.disabled_reason: Optional[str] = None
        self.baseline_counts: Dict[str, int] = {}
        self.total_probes = 0
        self.total_hits = 0
        self.passes_completed = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.run,
            name="door4-paid-oracle",
            daemon=True,
        )
        self._thread.start()

    def join(self, timeout: float = 3.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _wait(self, seconds: float) -> bool:
        """Interruptible sleep; returns True if stop_event was set."""
        if seconds <= 0:
            return self.stop_event.is_set()
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
            return self.stop_event.is_set()
        return self.stop_event.wait(timeout=seconds)

    def _fetch_storefront_once_cffi(self, path: str) -> Tuple[int, str, Optional[str]]:
        """Dedicated per-call Chrome HTTP/2 session for parallel Phase 0 workers."""
        from curl_cffi import requests as cf_requests  # type: ignore

        url = f"{BASE_URL}{path}"
        try:
            with cf_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(url, headers=PAID_HTML_HEADERS, allow_redirects=False, timeout=12)
                return resp.status_code, (resp.text or ""), resp.headers.get("cf-mitigated")
        except Exception:
            return 0, "", None

    def _fetch_on_session(
        self,
        sess: object,
        url: str,
        headers: Dict[str, str],
    ) -> Tuple[int, str, Optional[str]]:
        try:
            resp = sess.get(url, headers=headers, allow_redirects=False, timeout=12)  # type: ignore[attr-defined]
            return resp.status_code, (resp.text or ""), resp.headers.get("cf-mitigated")
        except Exception:
            return 0, "", None

    def capture_parallel_baseline(self) -> Tuple[Dict[str, Set[str]], bool]:
        """Phase 0: Fast parallel baseline of all 7 uncached paid storefronts (0 oracle calls).

        Returns: (snapshots_by_slug, circuit_tripped)
        """
        t0 = time.perf_counter()
        snapshots: Dict[str, Set[str]] = {}
        tripped = False

        def _worker(item: Tuple[str, str, str]) -> Tuple[str, int, str, Optional[str]]:
            slug, _, path = item
            if self._storefront_fetcher is not None:
                st, txt, cf_mit = self._storefront_fetcher(path)
            else:
                st, txt, cf_mit = self._fetch_storefront_once_cffi(path)
            return slug, st, txt, cf_mit

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, max(1, len(self.countries)))) as pool:
            futs = [pool.submit(_worker, item) for item in self.countries]
            for fut in concurrent.futures.as_completed(futs):
                slug, st, txt, cf_mit = fut.result()
                if _is_circuit_trip(st, cf_mit):
                    tripped = True
                    self.circuit_tripped = True
                    self.disabled_reason = f"circuit_breaker_baseline_http_{st}"
                    self._log(
                        f"[door4] circuit breaker tripped during baseline (HTTP {st}, cf={cf_mit}) "
                        f"— disabled for remainder of window"
                    )
                    continue
                if st == 200:
                    digits = extract_paid_digits(txt)
                    if digits:
                        snapshots[slug] = digits
                        self.baseline_counts[slug] = len(digits)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if not tripped:
            total_dids = sum(len(v) for v in snapshots.values())
            self._log(
                f"[door4 baseline] countries={len(snapshots)}/{len(self.countries)} "
                f"total_dids={total_dids} elapsed={elapsed_ms}ms (0 oracle calls)"
            )
        return snapshots, tripped

    def run(self) -> None:
        """Full isolated lifecycle (never raises out of daemon thread)."""
        try:
            self._run_internal()
        except Exception as exc:
            self.disabled_reason = f"error:{type(exc).__name__}"
            self._log(f"[door4] isolated worker error ({type(exc).__name__}: {exc}) — exiting cleanly")

    def _run_internal(self) -> None:
        # Ensure Chrome HTTP/2 is available when running live (never downgrade to HTTP/1.1!)
        use_live_cffi = self._storefront_fetcher is None or self._oracle_fetcher is None
        cf_requests = None
        if use_live_cffi:
            try:
                from curl_cffi import requests as _cf_req  # type: ignore
                cf_requests = _cf_req
            except ImportError:
                self.disabled_reason = "curl_cffi_unavailable"
                self._log("[door4] curl_cffi unavailable; disabled cleanly (HTTP/1.1 forbidden)")
                return

        now = self._now()
        sec_in_hour = now.minute * 60 + now.second
        drop_hour = now.hour

        # Strict Delayed-Boot Guard: only activate inside a drop hour at <= :03:15 UTC
        if drop_hour not in DROP_UTC_HOURS or sec_in_hour > self.baseline_max_sec:
            self.disabled_reason = "delayed_boot_outside_baseline"
            self._log(
                f"[door4] booted outside pre-drop baseline window ({now.strftime('%H:%M:%S UTC')}); "
                f"disabled for this run (0 requests)"
            )
            return

        # Phase 0: Fast parallel baseline (0 oracle calls)
        paid_snapshots, tripped = self.capture_parallel_baseline()
        if tripped or not paid_snapshots or self.stop_event.is_set():
            if not paid_snapshots and not tripped:
                self.disabled_reason = "empty_baseline"
                self._log("[door4] baseline captured 0 paid DIDs; disabled for this run")
            return

        # Hold interruptibly until :03:25 UTC
        now = self._now()
        if now.hour == drop_hour:
            sec_now = now.minute * 60 + now.second
            if sec_now < self.start_sec:
                wait_to_start = float(self.start_sec - sec_now)
                self._log(f"[door4] holding {wait_to_start:.1f}s until strike window (:03:25 UTC)")
                if self._wait(wait_to_start):
                    return

        # Phase 1: Fair, prefix-prioritized strike window (:03:25..:07:30 UTC)
        pending_vanished: Dict[str, List[str]] = {slug: [] for slug, _, _ in self.countries}
        captured_countries: Set[str] = set()
        oracle_checked: Set[str] = set()

        sess = cf_requests.Session(impersonate="chrome") if cf_requests is not None else None
        try:
            while not self.stop_event.is_set() and self.total_probes < self.max_probes_per_window:
                now = self._now()
                if now.hour != drop_hour:
                    break
                sec_now = now.minute * 60 + now.second
                if sec_now > self.end_sec:
                    break

                active_countries = [
                    item for item in self.countries
                    if item[0] in paid_snapshots and item[0] not in captured_countries
                ]
                if not active_countries:
                    break

                pass_start_mono = time.monotonic()
                pass_probes = 0
                pass_hits = 0
                pass_400 = 0
                self.passes_completed += 1

                for slug, cc, path in active_countries:
                    if (
                        self.stop_event.is_set()
                        or self.circuit_tripped
                        or pass_probes >= self.max_probes_per_pass
                        or self.total_probes >= self.max_probes_per_window
                    ):
                        break

                    # Gentle spacing before storefront fetch
                    if self._wait(self.request_pause_sec):
                        break

                    if self._storefront_fetcher is not None:
                        st, txt, cf_mit = self._storefront_fetcher(path)
                    else:
                        assert sess is not None
                        st, txt, cf_mit = self._fetch_on_session(sess, f"{BASE_URL}{path}", PAID_HTML_HEADERS)

                    if _is_circuit_trip(st, cf_mit):
                        self.circuit_tripped = True
                        self.disabled_reason = f"circuit_breaker_storefront_http_{st}"
                        self._log(
                            f"[door4] circuit breaker tripped (HTTP {st}, cf={cf_mit}) "
                            f"— disabled for remainder of window"
                        )
                        break

                    newly_vanished: Set[str] = set()
                    if st == 200:
                        cur_digits = extract_paid_digits(txt)
                        if cur_digits:
                            prev_digits = paid_snapshots[slug]
                            newly_vanished = prev_digits - cur_digits
                            paid_snapshots[slug] = cur_digits
                        # Empty HTML glitch -> keep previous snapshot intact, zero mass-probing

                    # Merge newly vanished + carried-over pending candidates, dedup & filter known/checked
                    merged_set: Set[str] = set(pending_vanished.get(slug, [])) | newly_vanished
                    candidates = [
                        d for d in merged_set
                        if d not in self.initial_seen_digits and d not in oracle_checked
                    ]
                    if not candidates:
                        pending_vanished[slug] = []
                        continue

                    # Prefix-affinity priority: known drop-block 6-digit prefixes ALWAYS probe first!
                    known_prefixes = self.country_prefixes.get(slug, frozenset())
                    candidates.sort(key=lambda d: (0 if d[:6] in known_prefixes else 1, d))

                    budget = min(
                        self.max_probes_per_country_pass,
                        self.max_probes_per_pass - pass_probes,
                        self.max_probes_per_window - self.total_probes,
                    )
                    to_probe = candidates[:budget]
                    pending_vanished[slug] = candidates[budget : budget + 15]

                    for idx_cand, digits in enumerate(to_probe):
                        if self.stop_event.is_set() or self.circuit_tripped:
                            break
                        if self._wait(self.request_pause_sec):
                            break

                        oracle_checked.add(digits)
                        pass_probes += 1
                        self.total_probes += 1

                        if self._oracle_fetcher is not None:
                            ost, otxt, ocf = self._oracle_fetcher(digits)
                        else:
                            assert sess is not None
                            oracle_url = f"{BASE_URL}/api/sms-receiver/{digits}/sms?perPage=1"
                            ost, otxt, ocf = self._fetch_on_session(sess, oracle_url, ORACLE_JSON_HEADERS)

                        if _is_circuit_trip(ost, ocf):
                            self.circuit_tripped = True
                            self.disabled_reason = f"circuit_breaker_oracle_http_{ost}"
                            self._log(
                                f"[door4] circuit breaker tripped (HTTP {ost}, cf={ocf}) "
                                f"— disabled for remainder of window"
                            )
                            break

                        if ost == 200:
                            sms_total = parse_oracle_sms_total(otxt)
                            if sms_total is None:
                                continue
                            if sms_total <= self.max_sms_total:
                                hit_now = self._now()
                                hit = OracleHit(
                                    phone_digits=digits,
                                    country_slug=slug,
                                    country_code=cc,
                                    sms_total=sms_total,
                                    detected_at_utc=hit_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                )
                                self.hit_queue.put(hit)
                                captured_countries.add(slug)
                                pending_vanished[slug] = []
                                pass_hits += 1
                                self.total_hits += 1
                                self._log(
                                    f"[door4] ORACLE HIT +{digits} ({cc}, sms_total={sms_total}) "
                                    f"— queued for instant alert"
                                )
                                break
                            self._log(
                                f"[door4] skipping +{digits} ({cc}) — sms_total={sms_total} > {self.max_sms_total}"
                            )
                        elif ost == 400:
                            pass_400 += 1

                self._log(
                    f"[door4 pass={self.passes_completed}] countries={len(active_countries)} "
                    f"probes={pass_probes} total_probes={self.total_probes}/{self.max_probes_per_window} "
                    f"hits={pass_hits} http400={pass_400}"
                )

                if self.circuit_tripped or self.stop_event.is_set():
                    break
                if self.total_probes >= self.max_probes_per_window:
                    break

                # Check remaining strike window before sleeping until next pass
                after = self._now()
                if after.hour != drop_hour:
                    break
                sec_after = after.minute * 60 + after.second
                rem_window = float(self.end_sec - sec_after)
                if rem_window <= 1.0:
                    break
                elapsed_pass = time.monotonic() - pass_start_mono
                sleep_for = min(max(0.0, self.poll_interval_sec - elapsed_pass), rem_window)
                if sleep_for > 0:
                    if self._wait(sleep_for):
                        break
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
