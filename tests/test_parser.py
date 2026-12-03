"""Unit tests for parser resilience, country filtering, formatting, and state hygiene."""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from config import (
    MAX_ALERT_AGE_HOURS,
    MAX_ALERTS_PER_SWEEP,
    ROUTE_PRIORITY_ORDER,
    SEEN_RETENTION_DAYS,
    STALE_DOUBLE_TAP_DELAY_SEC,
    TARGET_COUNTRIES,
)
from monitor import (
    FetchResult,
    MultiTierFetcher,
    PhoneNumber,
    build_number_alert_payload,
    compute_remaining_minutes,
    extract_national_digits,
    format_freshness,
    is_burned_ip,
    is_fresh_for_alert,
    is_strictly_newer_iso,
    load_state,
    match_target_country,
    parse_rsc_payload,
    process_results,
    prune_seen,
    redact_secrets,
    run_drop_window,
    run_parallel_sweep,
    run_single_mode,
    sort_routes_by_priority,
    stream_route_alerts,
)


class TestEsimMonitor(unittest.TestCase):
    def test_primary_rsc_parser_captures_grid_and_featured_tail(self):
        sample_rsc = (
            '1:"$Sreact.fragment"\n'
            '4e:["$","a",null,{"number":{"provider":"telnyx","phoneNumber":"19396090018",'
            '"countryCode":"PR","slug":"puerto-rico","description":null,'
            '"createdAt":"2026-12-02T04:03:06.000000Z","friendlyPhoneNumber":"+1 939-609-0018"}}]\n'
            '4f:["$","div",null,{"number":{"provider":"telnyx","phoneNumber":"14788870168",'
            '"countryCode":"US","slug":"united-states","description":null,'
            '"createdAt":"2026-12-02T04:03:04.000000Z","friendlyPhoneNumber":"+1 478-887-0168"},'
            '"renderedAt":1796185667259}]\n'
        )
        nums, rendered_at, mode = parse_rsc_payload(sample_rsc, "main")
        self.assertEqual(mode, "primary_regex")
        self.assertEqual(rendered_at, 1796185667259)
        self.assertEqual(len(nums), 2)
        self.assertEqual(nums[1].phone_number, "14788870168")
        self.assertEqual(
            nums[1].deep_link,
            "https://esimplus.me/temporary-numbers/united-states/14788870168",
        )

    def test_fallback_json_parser_handles_reordered_keys(self):
        # Pad over 20 KB so fallback activates, with completely reordered keys + extra field
        padding = "x" * 21_000
        reordered = (
            padding
            + '{"friendlyPhoneNumber":"+44 7520 689231","createdAt":"2026-12-01T12:03:07.000000Z",'
            '"extraField":true,"slug":"united-kingdom","countryCode":"GB","phoneNumber":"447520689231","provider":"voximplant"}'
            + '"renderedAt":1796185667259'
        )
        nums, rendered_at, mode = parse_rsc_payload(reordered, "united-kingdom")
        self.assertEqual(mode, "fallback_json")
        self.assertEqual(rendered_at, 1796185667259)
        self.assertEqual(len(nums), 1)
        self.assertEqual(nums[0].phone_number, "447520689231")
        self.assertEqual(nums[0].slug, "united-kingdom")

    def test_html_next_f_chunk_split_reassembly(self):
        chunk1 = '{"provider":"telnyx","phoneNumber":"14503283794","countryCode":"CA","sl'
        chunk2 = 'ug":"canada","description":null,"createdAt":"2026-12-02T00:03:09.000000Z","friendlyPhoneNumber":"+1 450-328-3794"}'
        html = (
            f'<script>self.__next_f.push([1,{json.dumps(chunk1)}])</script>'
            f'<script>self.__next_f.push([1,{json.dumps(chunk2)}])</script>'
        )
        nums, _, mode = parse_rsc_payload(html, "main")
        self.assertEqual(mode, "primary_regex")
        self.assertEqual(len(nums), 1)
        self.assertEqual(nums[0].phone_number, "14503283794")

    def test_national_digits_all_countries(self):
        cases = [
            ("14788870168", "1", "4788870168"),
            ("14503283794", "1", "4503283794"),
            ("447520689231", "44", "7520689231"),
            ("61468126264", "61", "468126264"),
            ("5513918904841", "55", "13918904841"),
            ("48573568084", "48", "573568084"),
            ("358414007619", "358", "414007619"),
            ("3197010224213", "31", "97010224213"),
            ("46701234567", "46", "701234567"),
            ("41791234567", "41", "791234567"),
            ("393401234567", "39", "3401234567"),
            ("37251234567", "372", "51234567"),
            ("37061234567", "370", "61234567"),
        ]
        for phone, dial, expected in cases:
            self.assertEqual(extract_national_digits(phone, dial), expected)

    def test_country_allowlist_and_exclusions(self):
        us = PhoneNumber("14788870168", "US", "united-states", "2026-12-02T04:03:04Z", "+1 478-887-0168", "telnyx")
        se = PhoneNumber("46701234567", "SE", "sweden", "2026-12-02T04:03:04Z", "+46 70 123 45 67", "voximplant")
        au = PhoneNumber("61468126264", "AU", "australia", "2026-12-02T16:03:05Z", "+61 468 126 264", "telnyx")
        br = PhoneNumber("5513918904841", "BR", "brazil", "2026-11-30T04:03:02Z", "+55 13 91890-4841", "telnyx")
        pr = PhoneNumber("19396090018", "PR", "puerto-rico", "2026-12-02T04:03:06Z", "+1 939-609-0018", "telnyx")
        il = PhoneNumber("972555070052", "IL", "israel", "2026-12-02T04:03:06Z", "+972 55-507-0052", "telnyx")

        self.assertEqual(match_target_country(us)[1].priority, 5)
        self.assertEqual(match_target_country(se)[1].priority, 4)
        self.assertEqual(match_target_country(au)[1].priority, 4)
        self.assertEqual(match_target_country(br)[1].priority, 3)
        self.assertIsNone(match_target_country(pr))
        self.assertIsNone(match_target_country(il))

    def test_ntfy_payload_exact_schema(self):
        now = datetime(2026, 12, 2, 4, 20, 4, tzinfo=timezone.utc)
        us = PhoneNumber("14788870168", "US", "united-states", "2026-12-02T04:03:04.000000Z", "+1 478-887-0168", "telnyx", "united-states")
        payload = build_number_alert_payload("dummy-topic", us, TARGET_COUNTRIES["united-states"], now_utc=now)
        self.assertEqual(payload["title"], "\U0001f1fa\U0001f1f8 +1 478-887-0168")
        self.assertEqual(payload["priority"], 5)
        self.assertNotIn("tags", payload)
        self.assertEqual(payload["click"], "https://esimplus.me/temporary-numbers/united-states/14788870168")
        self.assertEqual(payload["message"], "USA \u2022 Added 17m ago (09:03 AM PKT)")
        self.assertEqual(payload["actions"][0], {"action": "copy", "label": "Copy Local", "value": "4788870168"})
        self.assertEqual(payload["actions"][1], {"action": "copy", "label": "Copy Full", "value": "+14788870168"})
        self.assertEqual(
            payload["actions"][2],
            {
                "action": "view",
                "label": "Open Inbox",
                "url": "https://esimplus.me/temporary-numbers/united-states/14788870168",
                "clear": False,
            },
        )
        test_payload = build_number_alert_payload("dummy-topic", us, TARGET_COUNTRIES["united-states"], now_utc=now, is_test=True)
        self.assertEqual(test_payload["title"], "[TEST] \U0001f1fa\U0001f1f8 +1 478-887-0168")
        self.assertNotIn("tags", test_payload)

    def test_unicode_flags_usa_and_canada_without_tags(self):
        now = datetime(2026, 12, 2, 4, 20, 4, tzinfo=timezone.utc)
        ca = PhoneNumber("12899046551", "CA", "canada", "2026-12-02T04:03:04.000000Z", "+1 289-904-6551", "telnyx", "canada")
        ca_payload = build_number_alert_payload("dummy-topic", ca, TARGET_COUNTRIES["canada"], now_utc=now)
        self.assertEqual(ca_payload["title"], "\U0001f1e8\U0001f1e6 +1 289-904-6551")
        self.assertEqual(ca_payload["priority"], 4)
        self.assertNotIn("tags", ca_payload)
        self.assertEqual(ca_payload["message"], "Canada \u2022 Added 17m ago (09:03 AM PKT)")

        # Every allowlisted country must carry a non-empty Unicode flag emoji
        for slug, cfg in TARGET_COUNTRIES.items():
            self.assertTrue(cfg.flag_emoji, f"Missing flag_emoji for {slug}")

    def test_freshness_formatting(self):
        now = datetime(2026, 12, 2, 5, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(format_freshness("2026-12-02T05:04:40Z", now)[0], "just now")
        self.assertEqual(format_freshness("2026-12-02T05:01:00Z", now)[0], "4m ago")
        self.assertEqual(format_freshness("2026-12-02T04:03:00Z", now)[0], "1h 2m ago")

    def test_freshness_gate_skips_old_and_unparseable_and_dedups_immediately(self):
        self.assertEqual(MAX_ALERT_AGE_HOURS, 6)
        now = datetime(2026, 12, 2, 8, 5, 0, tzinfo=timezone.utc)
        old_14d = (now - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_29d = (now - timedelta(days=29, hours=16)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertFalse(is_fresh_for_alert(old_14d, now_utc=now))
        self.assertFalse(is_fresh_for_alert(old_29d, now_utc=now))
        self.assertFalse(is_fresh_for_alert("not-a-timestamp", now_utc=now))
        self.assertFalse(is_fresh_for_alert("", now_utc=now))

        nums = [
            PhoneNumber("12527012133", "US", "united-states", old_14d, "+1 252-701-2133", "telnyx", "united-states"),
            PhoneNumber("12899046551", "CA", "canada", old_29d, "+1 289-904-6551", "telnyx", "canada"),
            PhoneNumber("18122869798", "US", "united-states", "invalid-date", "+1 812-286-9798", "telnyx", "united-states"),
        ]
        results = [FetchResult("main", "u", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, nums)]

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            with mock.patch("monitor.send_ntfy") as mock_send:
                dirty, _ = process_results(
                    results, state, sp, "dummy-topic", "tier1_curl_cffi",
                    dry_run=True, allow_prune=False, now_utc_override=now,
                )
                self.assertTrue(dirty)
                mock_send.assert_not_called()
                for n in nums:
                    self.assertIn(n.phone_number, state["seen"])

                # Second sweep with identical numbers must remain silent (in-memory dedup)
                process_results(
                    results, state, sp, "dummy-topic", "tier1_curl_cffi",
                    dry_run=True, allow_prune=False, now_utc_override=now,
                )
                mock_send.assert_not_called()

    def test_freshness_gate_alerts_fresh_number(self):
        now = datetime(2026, 12, 2, 8, 25, 0, tzinfo=timezone.utc)
        fresh_20m = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(is_fresh_for_alert(fresh_20m, now_utc=now))

        us = PhoneNumber("14788870168", "US", "united-states", fresh_20m, "+1 478-887-0168", "telnyx", "united-states")
        results = [FetchResult("united-states", "u", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, [us])]

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            with mock.patch("monitor.send_ntfy", return_value=True) as mock_send:
                process_results(
                    results, state, sp, "dummy-topic", "tier1_curl_cffi",
                    dry_run=False, allow_prune=False, now_utc_override=now,
                )
                self.assertEqual(mock_send.call_count, 1)
                sent_payload = mock_send.call_args[0][0]
                self.assertEqual(sent_payload["title"], "\U0001f1fa\U0001f1f8 +1 478-887-0168")
                self.assertNotIn("tags", sent_payload)
                self.assertIn("14788870168", state["seen"])

                # Subsequent tick must not re-alert
                process_results(
                    results, state, sp, "dummy-topic", "tier1_curl_cffi",
                    dry_run=False, allow_prune=False, now_utc_override=now,
                )
                self.assertEqual(mock_send.call_count, 1)

    def test_burst_cap_limits_alerts_to_8_and_saves_all_20(self):
        self.assertEqual(MAX_ALERTS_PER_SWEEP, 8)
        now = datetime(2026, 12, 2, 8, 30, 0, tzinfo=timezone.utc)
        nums = []
        for i in range(1, 21):
            created = (now - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            phone = f"1478000{i:04d}"
            nums.append(
                PhoneNumber(phone, "US", "united-states", created, f"+1 478-000-{i:04d}", "telnyx", "united-states")
            )
        results = [FetchResult("united-states", "u", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, nums)]

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            with mock.patch("monitor.time.sleep"):
                with mock.patch("monitor.send_ntfy", return_value=True) as mock_send:
                    process_results(
                        results, state, sp, "dummy-topic", "tier1_curl_cffi",
                        dry_run=False, allow_prune=False, now_utc_override=now,
                    )
                    self.assertEqual(mock_send.call_count, 8)
                    sent_titles = [call[0][0]["title"] for call in mock_send.call_args_list]
                    # Top 8 newest (i=1..8), dispatched oldest-to-newest (8 down to 1)
                    expected_titles = [f"\U0001f1fa\U0001f1f8 +1 478-000-{i:04d}" for i in range(8, 0, -1)]
                    self.assertEqual(sent_titles, expected_titles)
                    # All 20 must be saved in state["seen"]
                    for n in nums:
                        self.assertIn(n.phone_number, state["seen"])

    def test_60_day_live_safe_pruning_and_failure_health_guard(self):
        self.assertEqual(SEEN_RETENTION_DAYS, 60)
        now = datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc)
        age_59d = (now - timedelta(days=59)).strftime("%Y-%m-%dT%H:%M:%SZ")
        age_61d = (now - timedelta(days=61)).strftime("%Y-%m-%dT%H:%M:%SZ")
        age_90d = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        seen = {
            "inactive_59d": age_59d,
            "inactive_61d": age_61d,
            "live_90d": age_90d,
        }
        removed = prune_seen(seen, now_utc=now, active_phones={"live_90d"})
        self.assertEqual(removed, 1)
        self.assertIn("inactive_59d", seen)
        self.assertNotIn("inactive_61d", seen)
        self.assertIn("live_90d", seen)

        # Partial sweep (allow_prune=False) must NEVER prune even 90d-old entries
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["other_route_90d"] = age_90d
            us = PhoneNumber("14788870168", "US", "united-states", age_59d, "+1 478-887-0168", "telnyx", "united-states")
            res = [FetchResult("united-states", "u", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, [us])]
            process_results(res, state, sp, "dummy-topic", "tier1_curl_cffi", dry_run=True, allow_prune=False, now_utc_override=now)
            self.assertIn("other_route_90d", state["seen"])

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            fail_res = [FetchResult("main", "u", 403, "tier1", 0, 50, "challenge", None, None, [])]
            for _ in range(5):
                process_results(fail_res, state, sp, "dummy-topic", "tier1", dry_run=True)
            self.assertEqual(state["consecutiveFailures"], 5)
            self.assertTrue(state["alertedDown"])

    def test_redact_secrets_masks_sensitive_values(self):
        raw = "HTTP 400 invalid topic my-secret-topic with token tok_12345"
        masked = redact_secrets(raw, ("my-secret-topic", "tok_12345"))
        self.assertNotIn("my-secret-topic", masked)
        self.assertNotIn("tok_12345", masked)
        self.assertEqual(masked, "HTTP 400 invalid topic [REDACTED] with token [REDACTED]")

    def test_compute_remaining_minutes_clamping(self):
        self.assertEqual(compute_remaining_minutes(0, "drop-window"), 3)
        self.assertEqual(compute_remaining_minutes(90, "drop-window"), 3)
        self.assertEqual(compute_remaining_minutes(610, "drop-window"), 11)
        self.assertEqual(compute_remaining_minutes(3600, "drop-window"), 42)
        self.assertEqual(compute_remaining_minutes(3600, "single"), 1)

    def test_ip_handoff_when_both_critical_routes_403(self):
        burned_tiers = {"tier1_curl_cffi": (403, "challenge"), "tier2_urllib": (403, "challenge")}
        burned_results = [
            FetchResult("main", "u1", 403, "tier2_urllib", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
            FetchResult("united-states", "u2", 403, "tier2_urllib", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
        ]
        self.assertTrue(is_burned_ip(burned_results))

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            gh_out = Path(td) / "gh_output.txt"
            state = load_state(sp)
            fetcher = MultiTierFetcher(allow_playwright=False)

            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                with mock.patch("monitor.run_parallel_sweep", return_value=burned_results):
                    with mock.patch("monitor.send_live_test_alert") as mock_test_alert:
                        rc, retry, rem = run_single_mode(
                            fetcher, state, sp, "dummy-topic",
                            send_test=True, dry_run=True, allow_ip_handoff=True,
                        )
                        self.assertEqual(rc, 0)
                        self.assertTrue(retry)
                        self.assertEqual(rem, 1)
                        self.assertEqual(state["consecutiveFailures"], 0)
                        mock_test_alert.assert_not_called()

            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("retry_needed=true\n", out_text)
            self.assertIn("remaining_minutes=1\n", out_text)

            # Drop-window startup handoff clamps remaining_minutes within 3..42
            gh_out2 = Path(td) / "gh_output_dw.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out2)}):
                with mock.patch("monitor.run_parallel_sweep", return_value=burned_results):
                    retry_dw, rem_dw = run_drop_window(
                        fetcher, state, sp, "dummy-topic",
                        duration_minutes=20, dry_run=True, allow_ip_handoff=True,
                    )
                    self.assertTrue(retry_dw)
                    self.assertTrue(3 <= rem_dw <= 42)
                    self.assertEqual(state["consecutiveFailures"], 0)
            out_dw = gh_out2.read_text(encoding="utf-8")
            self.assertIn("retry_needed=true\n", out_dw)
            self.assertIn(f"remaining_minutes={rem_dw}\n", out_dw)

    def test_no_ip_handoff_on_partial_block(self):
        us_num = PhoneNumber("14788870168", "US", "united-states", "2026-12-02T04:03:04Z", "+1 478-887-0168", "telnyx", "main")
        burned_tiers = {"tier1_curl_cffi": (403, "challenge"), "tier2_urllib": (403, "challenge")}
        partial_results = [
            FetchResult("main", "u1", 200, "tier1_curl_cffi", 190000, 120, None, "HIT", 1796185667259, [us_num]),
            FetchResult("united-states", "u2", 403, "tier2_urllib", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
            FetchResult("poland", "u3", 403, "tier2_urllib", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
        ]
        self.assertFalse(is_burned_ip(partial_results))

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            gh_out = Path(td) / "gh_output.txt"
            state = load_state(sp)
            fetcher = MultiTierFetcher(allow_playwright=False)

            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                with mock.patch("monitor.run_parallel_sweep", return_value=partial_results):
                    rc, retry, rem = run_single_mode(
                        fetcher, state, sp, "dummy-topic",
                        send_test=False, dry_run=True, allow_ip_handoff=True,
                    )
                    self.assertEqual(rc, 0)
                    self.assertFalse(retry)
                    self.assertEqual(rem, 0)
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("retry_needed=false\n", out_text)
            self.assertIn("remaining_minutes=0\n", out_text)

    def test_final_attempt_records_failure_and_no_handoff(self):
        burned_tiers = {"tier1_curl_cffi": (403, "challenge"), "tier2_urllib": (403, "challenge")}
        burned_results = [
            FetchResult("main", "u1", 403, "tier3_playwright", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
            FetchResult("united-states", "u2", 403, "tier3_playwright", 0, 50, "challenge", None, None, [], http_tier_statuses=burned_tiers),
        ]
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            gh_out = Path(td) / "gh_output.txt"
            state = load_state(sp)
            fetcher = MultiTierFetcher(allow_playwright=True)

            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                with mock.patch("monitor.run_parallel_sweep", return_value=burned_results):
                    rc, retry, rem = run_single_mode(
                        fetcher, state, sp, "dummy-topic",
                        send_test=False, dry_run=True, allow_ip_handoff=False,
                    )
                    self.assertEqual(rc, 2)
                    self.assertFalse(retry)
                    self.assertEqual(rem, 0)
                    self.assertEqual(state["consecutiveFailures"], 1)
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("retry_needed=false\n", out_text)
            self.assertIn("remaining_minutes=0\n", out_text)

    def test_route_priority_ordering_and_stale_double_tap_delay(self):
        self.assertEqual(STALE_DOUBLE_TAP_DELAY_SEC, 3.0)
        shuffled = [
            ("brazil", "/temporary-numbers/brazil", False),
            ("poland", "/temporary-numbers/poland", False),
            ("netherlands", "/temporary-numbers/netherlands", False),
            ("finland", "/temporary-numbers/finland", False),
            ("fr-main", "/fr/temporary-numbers", True),
            ("pt-us", "/pt/temporary-numbers/united-states", True),
            ("main", "/temporary-numbers", True),
            ("australia", "/temporary-numbers/australia", False),
            ("united-kingdom", "/temporary-numbers/united-kingdom", False),
            ("canada", "/temporary-numbers/canada", False),
            ("united-states", "/temporary-numbers/united-states", True),
        ]
        ordered = sort_routes_by_priority(shuffled)
        ordered_keys = [r[0] for r in ordered]
        self.assertEqual(tuple(ordered_keys), ROUTE_PRIORITY_ORDER)
        # First 5 must be core EN routes; pt-us & fr-main immediately follow ahead of secondary EU/BR
        self.assertEqual(ordered_keys[:7], ["united-states", "canada", "united-kingdom", "australia", "main", "pt-us", "fr-main"])
        # Unknown route sorts cleanly at the tail
        self.assertEqual(
            [r[0] for r in sort_routes_by_priority([("sweden", "/s", False), ("united-states", "/us", True)])],
            ["united-states", "sweden"],
        )

    def test_monotonic_newest_us_rejects_stale_and_equal_format_variants(self):
        self.assertFalse(is_strictly_newer_iso("2026-12-03T04:03:04Z", "2026-12-03T08:03:19.000000Z"))
        self.assertTrue(is_strictly_newer_iso("2026-12-03T08:03:19Z", "2026-12-03T04:03:04.000000Z"))
        # Same instant with different fractional-second formatting must NOT trigger a dirty update
        self.assertFalse(is_strictly_newer_iso("2026-12-03T08:03:19Z", "2026-12-03T08:03:19.000000Z"))
        self.assertFalse(is_strictly_newer_iso("2026-12-03T08:03:19.000000Z", "2026-12-03T08:03:19Z"))
        self.assertTrue(is_strictly_newer_iso("2026-12-03T08:03:19Z", None))

        now = datetime(2026, 12, 3, 8, 25, 0, tzinfo=timezone.utc)
        stale_pod_us = PhoneNumber(
            "15417170535", "US", "united-states", "2026-12-03T04:03:04.000000Z", "+1 541-717-0535", "telnyx", "main"
        )
        equal_fmt_us = PhoneNumber(
            "13605509856", "US", "united-states", "2026-12-03T08:03:19Z", "+1 360-550-9856", "telnyx", "united-states"
        )
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["15417170535"] = "2026-12-03T04:03:04.000000Z"
            state["seen"]["13605509856"] = "2026-12-03T08:03:19.000000Z"
            state["newestUS"] = "+1 360-550-9856"
            state["newestUSCreatedAt"] = "2026-12-03T08:03:19.000000Z"
            state["lastSuccessAt"] = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

            res = [
                FetchResult("main", "u1", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, [stale_pod_us]),
                FetchResult("united-states", "u2", 200, "tier1_curl_cffi", 100000, 80, None, "HIT", 1796185667259, [equal_fmt_us]),
            ]
            dirty, _ = process_results(
                res, state, sp, "dummy-topic", "tier1_curl_cffi",
                dry_run=True, allow_prune=False, now_utc_override=now,
            )
            self.assertFalse(dirty)
            self.assertEqual(state["newestUS"], "+1 360-550-9856")
            self.assertEqual(state["newestUSCreatedAt"], "2026-12-03T08:03:19.000000Z")

    def test_streaming_dispatches_fast_us_before_slow_poland_without_duplicates(self):
        now = datetime(2026, 12, 3, 8, 10, 0, tzinfo=timezone.utc)
        fresh_ts = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        us_num = PhoneNumber("13605509856", "US", "united-states", fresh_ts, "+1 360-550-9856", "telnyx", "united-states")
        us_dup_on_main = PhoneNumber("13605509856", "US", "united-states", fresh_ts, "+1 360-550-9856", "telnyx", "main")
        pl_num = PhoneNumber("48573568084", "PL", "poland", fresh_ts, "+48 573 568 084", "telnyx", "poland")

        us_alert_sent = threading.Event()
        events: list[str] = []

        class ControlledFetcher:
            def fetch_route(self, route: str, path: str, stale_double_tap: bool = True) -> FetchResult:
                if route == "united-states":
                    return FetchResult(route, "u1", 200, "tier1_curl_cffi", 100000, 20, None, "HIT", 1796185667259, [us_num])
                if route == "main":
                    us_alert_sent.wait(timeout=2.0)
                    return FetchResult(route, "u2", 200, "tier1_curl_cffi", 100000, 40, None, "HIT", 1796185667259, [us_dup_on_main])
                # Slow secondary route waits until US alert was already streamed!
                waited_ok = us_alert_sent.wait(timeout=2.0)
                events.append(f"poland_unblocked:{waited_ok}")
                return FetchResult(route, "u3", 200, "tier1_curl_cffi", 100000, 150, None, "HIT", 1796185667259, [pl_num])

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            streamed_routes: set[str] = set()
            streamed_new = [0]
            cycle_sent = [0]

            def fake_send(payload, dry_run=False):
                events.append(f"alert:{payload['title']}")
                if "360-550-9856" in payload["title"]:
                    us_alert_sent.set()
                return True

            def on_route(res: FetchResult) -> None:
                rem_budget = max(0, MAX_ALERTS_PER_SWEEP - cycle_sent[0])
                n_new, n_sent = stream_route_alerts(
                    res, state, sp, "dummy-topic",
                    dry_run=False, remaining_alert_budget=rem_budget, now_utc_override=now,
                )
                streamed_routes.add(res.route_key)
                streamed_new[0] += n_new
                cycle_sent[0] += n_sent

            with mock.patch("monitor.send_ntfy", side_effect=fake_send) as mock_send:
                results = run_parallel_sweep(
                    ControlledFetcher(),
                    [
                        ("poland", "/temporary-numbers/poland", False),
                        ("main", "/temporary-numbers", True),
                        ("united-states", "/temporary-numbers/united-states", True),
                    ],
                    on_route_result=on_route,
                )
                process_results(
                    results, state, sp, "dummy-topic", "tier1_curl_cffi",
                    dry_run=False, allow_prune=False, now_utc_override=now,
                    already_streamed_routes=streamed_routes,
                    streamed_new_count=streamed_new[0],
                    cycle_alerts_already_sent=cycle_sent[0],
                )

            self.assertTrue(us_alert_sent.is_set())
            self.assertEqual(mock_send.call_count, 2)
            self.assertIn("poland_unblocked:True", events)
            # US alert MUST fire strictly before poland finished & alerted
            us_idx = next(i for i, e in enumerate(events) if "360-550-9856" in e)
            pl_idx = next(i for i, e in enumerate(events) if "573 568 084" in e)
            self.assertLess(us_idx, pl_idx)
            self.assertEqual(state["newestUS"], "+1 360-550-9856")
            self.assertEqual(state["newestUSCreatedAt"], fresh_ts)

    def test_streaming_enforces_shared_per_cycle_alert_cap_across_routes(self):
        now = datetime(2026, 12, 3, 8, 15, 0, tzinfo=timezone.utc)
        us_nums = [
            PhoneNumber(
                f"1360000{i:04d}", "US", "united-states",
                (now - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                f"+1 360-000-{i:04d}", "telnyx", "united-states",
            )
            for i in range(1, 6)
        ]
        ca_nums = [
            PhoneNumber(
                f"1418000{i:04d}", "CA", "canada",
                (now - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                f"+1 418-000-{i:04d}", "telnyx", "canada",
            )
            for i in range(1, 6)
        ]

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "seen.json"
            state = load_state(sp)
            state["seen"]["10000000000"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            res_us = FetchResult("united-states", "u1", 200, "tier1_curl_cffi", 100000, 30, None, "HIT", 1796185667259, us_nums)
            res_ca = FetchResult("canada", "u2", 200, "tier1_curl_cffi", 100000, 50, None, "HIT", 1796185667259, ca_nums)

            with mock.patch("monitor.time.sleep"):
                with mock.patch("monitor.send_ntfy", return_value=True) as mock_send:
                    n_new_us, n_sent_us = stream_route_alerts(
                        res_us, state, sp, "dummy-topic",
                        dry_run=False, remaining_alert_budget=MAX_ALERTS_PER_SWEEP, now_utc_override=now,
                    )
                    n_new_ca, n_sent_ca = stream_route_alerts(
                        res_ca, state, sp, "dummy-topic",
                        dry_run=False, remaining_alert_budget=MAX_ALERTS_PER_SWEEP - n_sent_us, now_utc_override=now,
                    )
                    process_results(
                        [res_us, res_ca], state, sp, "dummy-topic", "tier1_curl_cffi",
                        dry_run=False, allow_prune=False, now_utc_override=now,
                        already_streamed_routes={"united-states", "canada"},
                        streamed_new_count=n_new_us + n_new_ca,
                        cycle_alerts_already_sent=n_sent_us + n_sent_ca,
                    )

            self.assertEqual(n_sent_us, 5)
            self.assertEqual(n_sent_ca, 3)
            self.assertEqual(mock_send.call_count, MAX_ALERTS_PER_SWEEP)
            # All 10 numbers (5 US + 5 CA) must be persisted in state["seen"]
            for n in us_nums + ca_nums:
                self.assertIn(n.phone_number, state["seen"])


if __name__ == "__main__":
    unittest.main()
