"""Configuration for eSIM Plus Temporary Number Alert Bot.

Edit TARGET_COUNTRIES below to add or remove monitored countries in one line.
Matching is performed strictly by exact `slug` or ISO-2 `countryCode` (never by
display text or the cosmetic NEW badge).
"""

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class CountryConfig:
    code: str          # ISO-2 country code in RSC JSON (e.g., "US")
    name: str          # Clean display name for Android push notifications
    dial_code: str     # Leading country calling code to strip for "Copy Local"
    flag_tag: str      # ntfy.sh emoji shortcode (e.g., "us", "gb")
    priority: int      # ntfy.sh priority: 5 = max/urgent (USA), 4 = high (CA/EU)


# ==============================================================================
# TARGET COUNTRY ALLOWLIST (keyed by exact esimplus.me URL slug)
# To include Puerto Rico later, simply uncomment the `puerto-rico` line below.
# Excluded by default: puerto-rico, australia, brazil, israel.
# ==============================================================================
TARGET_COUNTRIES: Dict[str, CountryConfig] = {
    # Tier 1 — Primary (Max Priority: 5)
    "united-states":  CountryConfig("US", "USA",            "1",   "us", 5),

    # Tier 2 — High Priority Active Markets (Priority: 4)
    "canada":         CountryConfig("CA", "Canada",         "1",   "ca", 4),
    "united-kingdom": CountryConfig("GB", "United Kingdom", "44",  "gb", 4),
    "poland":         CountryConfig("PL", "Poland",         "48",  "pl", 4),
    "finland":        CountryConfig("FI", "Finland",        "358", "fi", 4),
    "netherlands":    CountryConfig("NL", "Netherlands",    "31",  "nl", 4),

    # Future-Proof European Restock Slugs (Priority: 4)
    "sweden":         CountryConfig("SE", "Sweden",         "46",  "se", 4),
    "switzerland":    CountryConfig("CH", "Switzerland",    "41",  "ch", 4),
    "italy":          CountryConfig("IT", "Italy",          "39",  "it", 4),
    "estonia":        CountryConfig("EE", "Estonia",        "372", "ee", 4),
    "lithuania":      CountryConfig("LT", "Lithuania",      "370", "lt", 4),

    # Optional — Uncomment the single line below to enable Puerto Rico alerts:
    # "puerto-rico":  CountryConfig("PR", "Puerto Rico",    "1",   "pr", 4),
}

# Reverse lookup by ISO-2 code (handles any future slug aliasing safely)
TARGET_BY_CODE: Dict[str, Tuple[str, CountryConfig]] = {
    cfg.code: (slug, cfg) for slug, cfg in TARGET_COUNTRIES.items()
}

# Monitored RSC routes: (route_key, url_path, is_core_high_freq)
# Exact `?_rsc` (empty value) avoids Next.js 307 redirect.
BASE_URL = "https://esimplus.me"

MONITORED_ROUTES = [
    ("main",           "/temporary-numbers",                True),
    ("united-states",  "/temporary-numbers/united-states",  True),
    ("canada",         "/temporary-numbers/canada",         False),
    ("united-kingdom", "/temporary-numbers/united-kingdom", False),
    ("poland",         "/temporary-numbers/poland",         False),
    ("finland",        "/temporary-numbers/finland",        False),
    ("netherlands",    "/temporary-numbers/netherlands",    False),
]

RSC_HEADERS = {
    "RSC": "1",
    "Accept": "*/*",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}

# Operational tuning
STALE_DOUBLE_TAP_DELAY_SEC = 2.5
SEEN_RETENTION_DAYS = 14
FAILURE_ALERT_THRESHOLD = 5
DROP_UTC_HOURS = (0, 4, 8, 12, 16, 20)
NTFY_ENDPOINT = "https://ntfy.sh/"
