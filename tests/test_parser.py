"""Unit tests for parser resilience, country filtering, formatting, and state hygiene."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from config import TARGET_COUNTRIES
from monitor import (
    FetchResult,
    MultiTierFetcher,
    PhoneNumber,
    build_number_alert_payload,
    compute_remaining_minutes,
    extract_national_digits,
    format_freshness,
    is_burned_ip,
    load_state,
    match_target_country,
    parse_rsc_payload,
    process_results,
    prune_old_seen,
    redact_secrets,
    run_drop_window,
    run_single_mode,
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
        pr = PhoneNumber("19396090018", "PR", "puerto-rico", "2026-12-02T04:03:06Z", "+1 939-609-0018", "telnyx")
        au = PhoneNumber("61468129836", "AU", "australia", "2026-11-29T04:03:02Z", "+61 468 129 836", "telnyx")

        self.assertEqual(match_target_country(us)[1].priority, 5)
        self.assertEqual(match_target_country(se)[1].priority, 4)
        self.assertIsNone(match_target_country(pr))
        self.assertIsNone(match_target_country(au))

    def test_ntfy_payload_exact_schema(self):
        now = datetime(2026, 12, 2, 4, 20, 4, tzinfo=timezone.utc)
        us = PhoneNumber("14788870168", "US", "united-states", "2026-12-02T04:03:04.000000Z", "+1 478-887-0168", "telnyx", "united-states")
        payload = build_number_alert_payload("dummy-topic", us, TARGET_COUNTRIES["united-states"], now_utc=now)
        self.assertEqual(payload["title"], "+1 478-887-0168")
        self.assertEqual(payload["priority"], 5)
        self.assertEqual(payload["tags"], ["us"])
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
        self.assertEqual(test_payload["title"], "[TEST] +1 478-887-0168")
        self.assertEqual(test_payload["tags"], ["us"])

    def test_freshness_formatting(self):
        now = datetime(2026, 12, 2, 5, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(format_freshness("2026-12-02T05:04:40Z", now)[0], "just now")
        self.assertEqual(format_freshness("2026-12-02T05:01:00Z", now)[0], "4m ago")
        self.assertEqual(format_freshness("2026-12-02T04:03:00Z", now)[0], "1h 2m ago")

    def test_14_day_pruning_and_failure_health_guard(self):
        now = datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc)
        old_iso = (now - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        seen = {"old_inactive": old_iso, "old_still_live": old_iso, "fresh": fresh_iso}
        removed = prune_old_seen(seen, now_utc=now, active_phones={"old_still_live", "fresh"})
        self.assertEqual(removed, 1)
        self.assertNotIn("old_inactive", seen)
        self.assertIn("old_still_live", seen)
        self.assertIn("fresh", seen)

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


if __name__ == "__main__":
    unittest.main()
