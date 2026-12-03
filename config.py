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
    flag_emoji: str    # Direct Unicode flag emoji rendered at start of notification title
    priority: int      # ntfy.sh priority: 5 = max/urgent (USA), 4 = high (CA/EU)


# ==============================================================================
# TARGET COUNTRY ALLOWLIST (keyed by exact esimplus.me URL slug)
# To include Puerto Rico later, simply uncomment the `puerto-rico` line below.
# Excluded by default: puerto-rico (PR), israel (IL).
# ==============================================================================
TARGET_COUNTRIES: Dict[str, CountryConfig] = {
    # Tier 1 — Primary (Max Priority: 5)
    "united-states":  CountryConfig("US", "USA",            "1",   "\U0001F1FA\U0001F1F8", 5),

    # Tier 2 — High Priority Active Markets (Priority: 4)
    "canada":         CountryConfig("CA", "Canada",         "1",   "\U0001F1E8\U0001F1E6", 4),
    "united-kingdom": CountryConfig("GB", "United Kingdom", "44",  "\U0001F1EC\U0001F1E7", 4),
    "australia":      CountryConfig("AU", "Australia",      "61",  "\U0001F1E6\U0001F1FA", 4),
    "poland":         CountryConfig("PL", "Poland",         "48",  "\U0001F1F5\U0001F1F1", 4),
    "finland":        CountryConfig("FI", "Finland",        "358", "\U0001F1EB\U0001F1EE", 4),
    "netherlands":    CountryConfig("NL", "Netherlands",    "31",  "\U0001F1F3\U0001F1F1", 4),

    # Tier 3 — Secondary Active Rotating Markets (Priority: 3)
    "brazil":         CountryConfig("BR", "Brazil",         "55",  "\U0001F1E7\U0001F1F7", 3),

    # Future-Proof European Restock Slugs (Priority: 4)
    "sweden":         CountryConfig("SE", "Sweden",         "46",  "\U0001F1F8\U0001F1EA", 4),
    "switzerland":    CountryConfig("CH", "Switzerland",    "41",  "\U0001F1E8\U0001F1ED", 4),
    "italy":          CountryConfig("IT", "Italy",          "39",  "\U0001F1EE\U0001F1F9", 4),
    "estonia":        CountryConfig("EE", "Estonia",        "372", "\U0001F1EA\U0001F1EA", 4),
    "lithuania":      CountryConfig("LT", "Lithuania",      "370", "\U0001F1F1\U0001F1F9", 4),

    # Optional — Uncomment the single line below to enable Puerto Rico alerts:
    # "puerto-rico":  CountryConfig("PR", "Puerto Rico",    "1",   "\U0001F1F5\U0001F1F7", 4),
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
    ("australia",      "/temporary-numbers/australia",      False),
    ("poland",         "/temporary-numbers/poland",         False),
    ("finland",        "/temporary-numbers/finland",        False),
    ("netherlands",    "/temporary-numbers/netherlands",    False),
    ("brazil",         "/temporary-numbers/brazil",         False),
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

# Defense-in-depth anti-spam shields & operational tuning
MAX_ALERT_AGE_HOURS = 6
MAX_ALERTS_PER_SWEEP = 8
SEEN_RETENTION_DAYS = 60
STALE_DOUBLE_TAP_DELAY_SEC = 3.0
FAILURE_ALERT_THRESHOLD = 5
DROP_UTC_HOURS = (0, 4, 8, 12, 16, 20)
NTFY_ENDPOINT = "https://ntfy.sh/"

# Priority order for ThreadPoolExecutor submission (highest-value routes enter workers first)
ROUTE_PRIORITY_ORDER = (
    "united-states",
    "canada",
    "united-kingdom",
    "australia",
    "main",
    "finland",
    "poland",
    "netherlands",
    "brazil",
)
