"""Deterministic offline unit & regression tests for Door 4 (Paid-Diff -> Oracle) and Door 1 (Locale Mirrors)."""

from __future__ import annotations

import json
import queue
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from config import (
    DROP_WINDOW_MIRROR_ROUTES,
    MAX_ALERTS_PER_SWEEP,
    MIRROR_ROUTE_KEYS,
    MIRROR_STAGGER_OFFSET_SEC,
    MONITORED_ROUTES,
    PAID_ORACLE_COUNTRIES,
    PAID_ORACLE_MAX_PROBES_PER_COUNTRY_PASS,
    PAID_ORACLE_MAX_PROBES_PER_PASS,
    PAID_ORACLE_MAX_PROBES_PER_WINDOW,
    PAID_ORACLE_MAX_SMS_TOTAL,
)
from monitor import (
    FetchResult,
    MultiTierFetcher,
    PhoneNumber,
    compute_mirror_initial_schedule,
    drain_oracle_hits,
    is_burned_ip,
    load_state,
    process_results,
    prune_seen,
    run_drop_window,
    run_single_mode,
    stream_route_alerts,
    wait_with_oracle_drain,
)
from paid_oracle import (
    OracleHit,
    PaidOracleWatcher,
    extract_country_prefixes,
    extract_paid_digits,
    format_friendly_from_digits,
)


def _make_paid_html(numbers: list[str]) -> str:
    return "".join(f'{{"phoneNumber":"+{n}"}}' for n in numbers)


class TestDoor4PaidOracle(unittest.TestCase):
    def test_parallel_baseline_zero_oracle_before_start_and_delayed_boot_guard(self):
        # 1. Delayed-boot guard: after :03:15 UTC -> 0 requests
        calls = {"storefront": 0, "oracle": 0}

        def sf_fail_if_called(path: str):
            calls["storefront"] += 1
            return 200, "", None

        def or_fail_if_called(digits: str):
            calls["oracle"] += 1
            return 400, "{}", None

        w_late = PaidOracleWatcher(
            initial_seen_digits=frozenset(),
            country_prefixes={},
            hit_queue=queue.Queue(),
            stop_event=threading.Event(),
            now_fn=lambda: datetime(2026, 12, 3, 12, 3, 20, tzinfo=timezone.utc),
            storefront_fetcher=sf_fail_if_called,
            oracle_fetcher=or_fail_if_called,
            sleep_fn=lambda s: None,
            log_fn=lambda m: None,
        )
        w_late.run()
        self.assertEqual(w_late.disabled_reason, "delayed_boot_outside_baseline")
        self.assertEqual(calls, {"storefront": 0, "oracle": 0})

        # Non-drop hour (13:02 UTC) -> also 0 requests
        w_off = PaidOracleWatcher(
            initial_seen_digits=frozenset(),
            country_prefixes={},
            hit_queue=queue.Queue(),
            stop_event=threading.Event(),
            now_fn=lambda: datetime(2026, 12, 3, 13, 2, 10, tzinfo=timezone.utc),
            storefront_fetcher=sf_fail_if_called,
            oracle_fetcher=or_fail_if_called,
            sleep_fn=lambda s: None,
            log_fn=lambda m: None,
        )
        w_off.run()
        self.assertEqual(w_off.disabled_reason, "delayed_boot_outside_baseline")
        self.assertEqual(calls, {"storefront": 0, "oracle": 0})

        # 2. Booted at :02:45 UTC -> parallel baseline fetches all 7 countries with 0 oracle calls before :03:25,
        # then exits cleanly once clock passes :07:30 UTC
        clock = {"dt": datetime(2026, 12, 3, 12, 2, 45, tzinfo=timezone.utc)}
        baseline_seen_paths: list[str] = []
        oracle_times: list[datetime] = []

        def fake_sleep(sec: float) -> None:
            clock["dt"] += timedelta(seconds=sec)

        def fake_sf(path: str):
            baseline_seen_paths.append(path)
            # Stable inventory so 0 vanished DIDs -> 0 oracle calls
            return 200, _make_paid_html(["447451258277", "447451258278"]), None

        def fake_or(digits: str):
            oracle_times.append(clock["dt"])
            return 400, '{"code":8004}', None

        w_ok = PaidOracleWatcher(
            initial_seen_digits=frozenset(),
            country_prefixes={},
            hit_queue=queue.Queue(),
            stop_event=threading.Event(),
            now_fn=lambda: clock["dt"],
            storefront_fetcher=fake_sf,
            oracle_fetcher=fake_or,
            sleep_fn=fake_sleep,
            log_fn=lambda m: None,
        )
        w_ok.run()
        self.assertEqual(len(w_ok.baseline_counts), 7)
        self.assertEqual(len(oracle_times), 0)
        # Strike window ran and exited cleanly after :07:30
        self.assertGreaterEqual(w_ok.passes_completed, 1)
        self.assertGreaterEqual(clock["dt"].minute * 60 + clock["dt"].second, 450)

    def test_prefix_affinity_fair_per_country_cap_and_pending_carryover(self):
        # Busy GB shuffle (8 vanished DIDs including known prefix 447451) + 1 vanished FI DID:
        # Pass 1 MUST probe 447451 FIRST, cap GB at 3 probes, STILL probe FI on Pass 1 (no starvation!),
        # and carry remaining GB candidates into Pass 2!
        self.assertEqual(PAID_ORACLE_MAX_PROBES_PER_COUNTRY_PASS, 3)
        self.assertEqual(PAID_ORACLE_MAX_PROBES_PER_PASS, 21)
        self.assertEqual(PAID_ORACLE_MAX_PROBES_PER_WINDOW, 60)

        clock = {"dt": datetime(2026, 12, 3, 12, 2, 50, tzinfo=timezone.utc)}
        gb_init = [
            "447418111111", "447418222222", "447418333333", "447418444444",
            "447418555555", "447418666666", "447418777777", "447451258277",  # 447451 is alphabetically LAST!
            "447499999999",
        ]
        fi_init = ["358414007628", "358414007631"]
        sf_calls: dict[str, int] = {}
        probed_order: list[str] = []

        def fake_sleep(sec: float) -> None:
            clock["dt"] += timedelta(seconds=sec)

        def fake_sf(path: str):
            sf_calls[path] = sf_calls.get(path, 0) + 1
            if path.endswith("/united-kingdom"):
                if sf_calls[path] == 1:
                    return 200, _make_paid_html(gb_init), None
                # 8 DIDs vanish on pass 1! Only 447499999999 remains
                return 200, _make_paid_html(["447499999999"]), None
            if path.endswith("/finland"):
                if sf_calls[path] == 1:
                    return 200, _make_paid_html(fi_init), None
                # 358414007628 vanishes on pass 1!
                return 200, _make_paid_html(["358414007631"]), None
            return 200, _make_paid_html(["14184314187"]), None

        def fake_or(digits: str):
            probed_order.append(digits)
            # Keep returning 400 on GB pass 1 so carryover into pass 2 is tested; hit on FI!
            if digits == "358414007628":
                return 200, json.dumps({"data": [], "pagination": {"total": 0}, "status": 200}), None
            return 400, '{"success":false,"status":400,"code":8004}', None

        hq: "queue.Queue[OracleHit]" = queue.Queue()
        prefixes = extract_country_prefixes({"447451250724": "2026-12-01T12:03:07Z", "358414007625": "2026-12-03T08:03:22Z"})
        self.assertIn("447451", prefixes["united-kingdom"])
        self.assertIn("358414", prefixes["finland"])

        watcher = PaidOracleWatcher(
            initial_seen_digits=frozenset(),
            country_prefixes=prefixes,
            hit_queue=hq,
            stop_event=threading.Event(),
            countries=(
                ("united-kingdom", "GB", "/virtual-phone-number/united-kingdom"),
                ("finland", "FI", "/virtual-phone-number/finland"),
            ),
            now_fn=lambda: clock["dt"],
            storefront_fetcher=fake_sf,
            oracle_fetcher=fake_or,
            sleep_fn=fake_sleep,
            log_fn=lambda m: None,
            poll_interval_sec=100.0,
        )
        watcher.run()

        # Pass 1 MUST probe GB known-prefix 447451258277 VERY FIRST despite sorting alphabetically last!
        self.assertEqual(probed_order[0], "447451258277")
        # GB capped at 3 on Pass 1 -> 4th probe overall MUST be Finland 358414007628 (zero starvation!)
        self.assertEqual(probed_order[3], "358414007628")
        # Remaining GB candidates carried over into Pass 2 & Pass 3 (all 8 eventually probed!)
        gb_probed = [d for d in probed_order if d.startswith("44")]
        self.assertEqual(len(gb_probed), 8)
        # Finland hit queued cleanly
        hit = hq.get_nowait()
        self.assertEqual(hit.phone_digits, "358414007628")
        self.assertEqual(hit.country_code, "FI")
        self.assertEqual(hit.sms_total, 0)

    def test_door4_hit_event_driven_alert_zero_duplicate_rsc_and_prune_safety(self):
        # Simulated UK drop +447451258277 -> event-driven wake-up fires 1 ntfy alert,
        # subsequent English main RSC 5m later emits 0 duplicates, and prune_seen preserves it!
        hq: "queue.Queue[OracleHit]" = queue.Queue()
        now = datetime(2026, 12, 3, 12, 3, 28, tzinfo=timezone.utc)
        hit = OracleHit(
            phone_digits="447451258277",
            country_slug="united-kingdom",
            country_code="GB",
            sms_total=0,
            detected_at_utc="2026-12-03T12:03:28Z",
        )

        # Producer puts hit after 30ms -> wait_with_oracle_drain must wake well under 250ms (vs 2.0s sleep)
        woke_hits: list[OracleHit] = []

        def producer():
            time.sleep(0.03)
            hq.put(hit)

        t0 = time.perf_counter()
        t = threading.Thread(target=producer, daemon=True)
        t.start()
        # Wake on hit, then immediately verify sub-50ms delivery latency to callback
        callback_elapsed = [0.0]

        def on_hit(h: OracleHit) -> None:
            callback_elapsed[0] = time.perf_counter() - t0
            woke_hits.append(h)

        wait_with_oracle_drain(hq, 0.15, on_hit=on_hit)
        t.join(timeout=1.0)
        self.assertEqual(len(woke_hits), 1)
        self.assertLess(callback_elapsed[0], 0.12)

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = "2026-12-03T08:03:19Z"

            # Drain the hit -> 1 clean alert
            hq.put(hit)
            with mock.patch("monitor.send_ntfy", return_value=True) as mock_send:
                n_new, n_sent = drain_oracle_hits(
                    hq, state, sp, "dummy-topic", dry_run=False, now_utc_override=now
                )
                self.assertEqual((n_new, n_sent), (1, 1))
                self.assertEqual(mock_send.call_count, 1)
                payload = mock_send.call_args[0][0]
                self.assertEqual(payload["title"], "\U0001f1ec\U0001f1e7 +44 7451 258277")
                self.assertEqual(payload["priority"], 4)
                self.assertNotIn("tags", payload)
                self.assertEqual(payload["click"], "https://esimplus.me/temporary-numbers/united-kingdom/447451258277")
                self.assertEqual(payload["actions"][0], {"action": "copy", "label": "Copy Local", "value": "7451258277"})
                self.assertEqual(payload["actions"][1], {"action": "copy", "label": "Copy Full", "value": "+447451258277"})
                self.assertIn("Virgin (0 SMS)", payload["message"])
                self.assertIn("Live Oracle", payload["message"])
                self.assertIn("447451258277", state["seen"])

                # 5 minutes later: English main RSC sweep sees the same UK number -> 0 duplicate alerts!
                later = now + timedelta(minutes=5)
                uk_rsc = PhoneNumber(
                    "447451258277", "GB", "united-kingdom",
                    "2026-12-03T12:03:07.000000Z", "+44 7451 258277", "voximplant", "main",
                )
                res_main = FetchResult("main", "u1", 200, "tier1_curl_cffi", 190000, 100, None, "HIT", 1796300000000, [uk_rsc])
                s_new, s_sent = stream_route_alerts(res_main, state, sp, "dummy-topic", dry_run=False, now_utc_override=later)
                self.assertEqual((s_new, s_sent), (0, 0))
                self.assertEqual(mock_send.call_count, 1)

                # Prune safety: even if UK route has NOT listed 447451258277 yet, prune_seen MUST preserve it!
                removed = prune_seen(state["seen"], now_utc=later, active_phones={"10000000000"})
                self.assertEqual(removed, 0)
                self.assertIn("447451258277", state["seen"])

    def test_door4_anti_spam_sms_cap_empty_html_glitch_and_circuit_breaker(self):
        self.assertEqual(PAID_ORACLE_MAX_SMS_TOTAL, 25)

        # Case A: sms_total=40 (>25) rejected, HTTP 400 ignored, empty HTML glitch preserves snapshot!
        clock = {"dt": datetime(2026, 12, 3, 12, 2, 50, tzinfo=timezone.utc)}
        sf_n = {"n": 0}
        probed: list[str] = []

        def fake_sf(path: str):
            sf_n["n"] += 1
            if sf_n["n"] == 1:
                return 200, _make_paid_html(["447451258277", "447451258278", "447451258279"]), None
            if sf_n["n"] == 2:
                # Transient empty HTML glitch -> MUST keep snapshot intact and NOT mass-probe!
                return 200, "<html><body>empty glitch</body></html>", None
            # Pass 2: 277 and 278 vanish
            return 200, _make_paid_html(["447451258279"]), None

        def fake_or(digits: str):
            probed.append(digits)
            if digits == "447451258277":
                # Busy/stale (>25 SMS) -> rejected!
                return 200, json.dumps({"data": [], "pagination": {"total": 40}, "status": 200}), None
            return 400, '{"success":false,"status":400,"code":8004}', None

        hq: "queue.Queue[OracleHit]" = queue.Queue()
        w = PaidOracleWatcher(
            initial_seen_digits=frozenset(),
            country_prefixes={},
            hit_queue=hq,
            stop_event=threading.Event(),
            countries=(("united-kingdom", "GB", "/virtual-phone-number/united-kingdom"),),
            now_fn=lambda: clock["dt"],
            storefront_fetcher=fake_sf,
            oracle_fetcher=fake_or,
            sleep_fn=lambda s: clock.__setitem__("dt", clock["dt"] + timedelta(seconds=s)),
            log_fn=lambda m: None,
            poll_interval_sec=100.0,
        )
        w.run()
        self.assertTrue(hq.empty())
        self.assertEqual(set(probed), {"447451258277", "447451258278"})
        self.assertNotIn("447451258279", probed)

        # Case B: HTTP 403 or 429 trips circuit breaker immediately without touching state or RSC
        for bad_code in (403, 429):
            clock2 = {"dt": datetime(2026, 12, 3, 12, 2, 50, tzinfo=timezone.utc)}
            or_calls = {"n": 0}
            sf_c = {"n": 0}

            def sf2(path: str):
                sf_c["n"] += 1
                if sf_c["n"] == 1:
                    return 200, _make_paid_html(["447451258277", "447451258278"]), None
                return 200, _make_paid_html(["447451258278"]), None

            def or2(digits: str, code=bad_code):
                or_calls["n"] += 1
                return code, "blocked", "challenge" if code == 403 else None

            w_cb = PaidOracleWatcher(
                initial_seen_digits=frozenset(),
                country_prefixes={},
                hit_queue=queue.Queue(),
                stop_event=threading.Event(),
                countries=(("united-kingdom", "GB", "/virtual-phone-number/united-kingdom"),),
                now_fn=lambda: clock2["dt"],
                storefront_fetcher=sf2,
                oracle_fetcher=or2,
                sleep_fn=lambda s: clock2.__setitem__("dt", clock2["dt"] + timedelta(seconds=s)),
                log_fn=lambda m: None,
            )
            w_cb.run()
            self.assertTrue(w_cb.circuit_tripped)
            self.assertEqual(or_calls["n"], 1)


class TestDoor1StaggeredLocaleMirrors(unittest.TestCase):
    def test_mirror_stagger_schedule_and_single_mode_excludes_mirrors(self):
        self.assertEqual(MIRROR_STAGGER_OFFSET_SEC, 30.0)
        self.assertEqual({k for k, _, _ in DROP_WINDOW_MIRROR_ROUTES}, {"fr-main", "pt-us"})

        now_ts = 1000.0
        en_sched = {"main": 1060.0, "united-states": 1020.0}
        m_sched = compute_mirror_initial_schedule(en_sched, now_ts)
        # main due at +60s -> fr-main staggered halfway at +30s (abs diff == 30s)
        self.assertAlmostEqual(abs(m_sched["fr-main"] - en_sched["main"]), 30.0)
        # united-states due at +20s -> pt-us staggered +30s later at +50s (abs diff == 30s)
        self.assertAlmostEqual(abs(m_sched["pt-us"] - en_sched["united-states"]), 30.0)

        # Off-hour run_single_mode MUST ONLY run the 9 English MONITORED_ROUTES (never fr-main / pt-us)
        called_routes: list[str] = []

        def fake_sweep(fetcher, routes, on_route_result=None):
            called_routes.extend(r[0] for r in routes)
            return [
                FetchResult(r[0], "u", 200, "tier1_curl_cffi", 100000, 50, None, "HIT", 1796300000000, [
                    PhoneNumber("13605509856", "US", "united-states", "2026-12-03T08:03:19Z", "+1 360-550-9856", "telnyx", r[0])
                ])
                for r in routes
            ]

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["13605509856"] = "2026-12-03T08:03:19Z"
            with mock.patch("monitor.run_parallel_sweep", side_effect=fake_sweep):
                run_single_mode(MultiTierFetcher(allow_playwright=False), state, sp, "dummy-topic", dry_run=True)
        self.assertEqual(len(called_routes), len(MONITORED_ROUTES))
        self.assertNotIn("fr-main", called_routes)
        self.assertNotIn("pt-us", called_routes)

    def test_fr_main_catch_uses_canonical_english_url_advances_newest_us_and_zero_duplicates(self):
        now = datetime(2026, 12, 3, 12, 5, 0, tzinfo=timezone.utc)
        fresh_ts = "2026-12-03T12:03:05.000000Z"
        # Even if a localized slug were ever returned, canonical English URL MUST be used via countryCode="US"
        us_from_fr = PhoneNumber("15204120386", "US", "etats-unis", fresh_ts, "+1 520-412-0386", "telnyx", "fr-main")
        us_from_en = PhoneNumber("15204120386", "US", "united-states", fresh_ts, "+1 520-412-0386", "telnyx", "united-states")

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["13605509856"] = "2026-12-03T08:03:19.000000Z"
            state["newestUS"] = "+1 360-550-9856"
            state["newestUSCreatedAt"] = "2026-12-03T08:03:19.000000Z"

            res_fr = FetchResult("fr-main", "u_fr", 200, "tier1_curl_cffi", 200000, 90, None, "HIT", 1796300000000, [us_from_fr])
            res_en = FetchResult("united-states", "u_en", 200, "tier1_curl_cffi", 174000, 80, None, "HIT", 1796300020000, [us_from_en])

            with mock.patch("monitor.send_ntfy", return_value=True) as mock_send:
                n1, s1 = stream_route_alerts(res_fr, state, sp, "dummy-topic", dry_run=False, now_utc_override=now)
                self.assertEqual((n1, s1), (1, 1))
                payload = mock_send.call_args[0][0]
                self.assertEqual(payload["click"], "https://esimplus.me/temporary-numbers/united-states/15204120386")
                self.assertEqual(payload["actions"][2]["url"], "https://esimplus.me/temporary-numbers/united-states/15204120386")
                self.assertEqual(state["newestUS"], "+1 520-412-0386")
                self.assertEqual(state["newestUSCreatedAt"], fresh_ts)

                # Subsequent English united-states & pt-us sweeps MUST emit 0 duplicates
                n2, s2 = stream_route_alerts(res_en, state, sp, "dummy-topic", dry_run=False, now_utc_override=now)
                self.assertEqual((n2, s2), (0, 0))
                self.assertEqual(mock_send.call_count, 1)

    def test_mirror_failure_is_strictly_non_fatal_no_failures_no_handoff_no_prune_block(self):
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["13605509856"] = "2026-12-03T08:03:19Z"

            burned_tiers = {"tier1_curl_cffi": (403, "challenge"), "tier2_urllib": (403, "challenge")}
            mirror_fail = [
                FetchResult("fr-main", "u_fr", 403, "tier2_urllib", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
                FetchResult("pt-us", "u_pt", 503, "tier2_urllib", 0, 50, None, None, None, []),
            ]
            # Mirror failure alone MUST NOT trigger IP handoff or increment consecutiveFailures
            self.assertFalse(is_burned_ip(mirror_fail))
            dirty, _ = process_results(
                mirror_fail, state, sp, "dummy-topic", "tier1_curl_cffi", dry_run=True, allow_prune=False
            )
            self.assertFalse(dirty)
            self.assertEqual(state["consecutiveFailures"], 0)
            self.assertFalse(state["alertedDown"])

    def test_helpers_extract_paid_digits_and_friendly_formatting(self):
        html = '{"phoneNumber":"+447451258277"} {"number":"+358414007628"} {"phone":"14184314187"}'
        self.assertEqual(extract_paid_digits(html), {"447451258277", "358414007628", "14184314187"})
        self.assertEqual(format_friendly_from_digits("447451258277", "44"), "+44 7451 258277")
        self.assertEqual(format_friendly_from_digits("14184314187", "1"), "+1 418-431-4187")
        self.assertEqual(format_friendly_from_digits("358414007628", "358"), "+358 41 4007628")


if __name__ == "__main__":
    unittest.main()
