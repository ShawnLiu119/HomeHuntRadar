"""Configuration for Williamson County (North Austin) Housing Market Monitor."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Target Geography & Property Filter
# ---------------------------------------------------------------------------
TARGET_REGION = "Williamson County, TX"
TARGET_PROPERTY_TYPE = "Single Family Residential"

# Phase 3 focus ZIP codes (Round Rock ISD / Leander ISD 10/10 elementary schools)
TARGET_ZIPS: dict[str, str] = {
    "78717": "Avery Ranch / Brushy Creek",
    "78681": "West Round Rock",
    "78613": "Cedar Park",
    "78641": "Leander",
}

# ---------------------------------------------------------------------------
# Official Public Data Sources (No API Key Required)
# ---------------------------------------------------------------------------
# Note: Redfin migrated public S3 downloads from the legacy
# /redfin_market_tracker/*.tsv000.gz paths (which now return 403 AccessDenied)
# to /redfin_data_center/property_types/monthly/*.csv.
# Austin is a top-50 metro, so counties_in_top_50_metros.csv (~92 MB) covers
# Williamson County, TX much faster than all_counties.csv (~561 MB).
REDFIN_S3_BASE = (
    "https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center"
)
REDFIN_COUNTY_URLS: tuple[str, ...] = (
    f"{REDFIN_S3_BASE}/property_types/monthly/counties_in_top_50_metros.csv",
    f"{REDFIN_S3_BASE}/property_types/monthly/all_counties.csv",
)
# Reserved for Phase 3 ZIP-level tracking
REDFIN_ZIP_URLS: tuple[str, ...] = (
    f"{REDFIN_S3_BASE}/property_types/monthly/zips_in_top_50_metros.csv",
    f"{REDFIN_S3_BASE}/property_types/monthly/all_zips.csv",
)

FRED_MORTGAGE30US_URL = (
    "https://fred.stlouisfed.org/graph/fredgraph.csv?id=MORTGAGE30US"
)

# ---------------------------------------------------------------------------
# Processing & Network Parameters
# ---------------------------------------------------------------------------
REDFIN_CHUNK_SIZE = 100_000
REDFIN_ZIP_CHUNK_SIZE = 200_000
HISTORY_MONTHS = 24
HTTP_CONNECT_TIMEOUT_SECONDS = 15
HTTP_READ_TIMEOUT_SECONDS = 120
HTTP_ZIP_READ_TIMEOUT_SECONDS = 300
HTTP_MAX_RETRIES = 3
HTTP_BACKOFF_FACTOR = 1.5
HTTP_USER_AGENT = "WilliamsonHousingMonitor/1.0 (+https://github.com)"

# ---------------------------------------------------------------------------
# Decision Engine Alert Thresholds
# ---------------------------------------------------------------------------
def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return float(raw)


def _optional_float_env(name: str, default: Optional[float] = None) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return float(raw)


@dataclass(frozen=True)
class AlertThresholds:
    """Thresholds that trigger buy-vs-rent market inflection alerts."""

    months_of_supply_below: float = 4.5
    median_dom_below: float = 55.0
    mortgage_30y_below: float = 6.0
    break_even_years_below: float = 5.0
    pending_to_active_above: float = 30.0


def get_thresholds() -> AlertThresholds:
    """Load alert thresholds from env vars with spec defaults."""
    return AlertThresholds(
        months_of_supply_below=_float_env("ALERT_MOI_BELOW", 4.5),
        median_dom_below=_float_env("ALERT_DOM_BELOW", 55.0),
        mortgage_30y_below=_float_env("ALERT_RATE_BELOW", 6.0),
        break_even_years_below=_float_env("ALERT_BREAK_EVEN_BELOW", 5.0),
        pending_to_active_above=_float_env("ALERT_ABSORPTION_ABOVE", 30.0),
    )


THRESHOLDS = get_thresholds()


@dataclass(frozen=True)
class RentVsBuyAssumptions:
    """Texas / North Austin homestead assumptions for dynamic break-even model."""

    down_payment_pct: float = _float_env("RVB_DOWN_PAYMENT_PCT", 0.20)
    loan_term_years: int = int(os.getenv("RVB_LOAN_TERM_YEARS", "30"))
    property_tax_rate: float = _float_env("RVB_PROPERTY_TAX_RATE", 0.019)
    insurance_rate: float = _float_env("RVB_INSURANCE_RATE", 0.0045)
    maintenance_rate: float = _float_env("RVB_MAINTENANCE_RATE", 0.008)
    hoa_annual: float = _float_env("RVB_HOA_ANNUAL", 600.0)
    buying_closing_cost_pct: float = _float_env("RVB_BUY_CLOSING_PCT", 0.03)
    selling_closing_cost_pct: float = _float_env("RVB_SELL_CLOSING_PCT", 0.06)
    home_appreciation_rate: float = _float_env("RVB_APPRECIATION_RATE", 0.038)
    rent_growth_rate: float = _float_env("RVB_RENT_GROWTH_RATE", 0.032)
    investment_return_rate: float = _float_env("RVB_INVESTMENT_RETURN_RATE", 0.048)
    rent_to_price_monthly_ratio: float = _float_env("RVB_RENT_TO_PRICE_RATIO", 0.0058)
    monthly_rent_override: Optional[float] = _optional_float_env("RENT_MONTHLY", None)
    max_years: int = 30


RENT_VS_BUY = RentVsBuyAssumptions()

# ---------------------------------------------------------------------------
# Email / Notification Settings (overridable via environment variables)
# ---------------------------------------------------------------------------
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_TIMEOUT_SECONDS = 30

# ---------------------------------------------------------------------------
# Phase 2: Data Persistence & GitHub Pages Dashboard
# ---------------------------------------------------------------------------
HISTORY_JSON_PATH = Path(
    os.getenv("HISTORY_JSON_PATH", str(BASE_DIR / "docs" / "data" / "history.json"))
)


def get_dashboard_url() -> str:
    """Resolve the GitHub Pages dashboard URL from env vars."""
    explicit = os.getenv("DASHBOARD_URL", "").strip()
    if explicit:
        return explicit

    gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if gh_repo and "/" in gh_repo:
        owner, repo = gh_repo.split("/", 1)
        owner = owner.strip()
        repo = repo.strip()
        if owner and repo:
            if repo.lower() == f"{owner.lower()}.github.io":
                return f"https://{owner}.github.io/"
            return f"https://{owner}.github.io/{repo}/"
    return ""


DASHBOARD_URL = get_dashboard_url()

# ---------------------------------------------------------------------------
# Phase 4: Micro Listing Tracker (HomeHarvest) & Multi-Channel Webhooks
# ---------------------------------------------------------------------------
def _optional_int_env(name: str, default: Optional[int] = None) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw)


@dataclass(frozen=True)
class ListingFilter:
    """Target property filter criteria for weekly HomeHarvest listing scans."""

    property_types: tuple[str, ...] = ("single_family",)
    beds_min: int = int(os.getenv("LISTING_BEDS_MIN", "3"))
    sqft_min: int = int(os.getenv("LISTING_SQFT_MIN", "2000"))
    price_min: int = int(os.getenv("LISTING_PRICE_MIN", "480000"))
    price_max: int = int(os.getenv("LISTING_PRICE_MAX", "600000"))
    year_built_min: Optional[int] = _optional_int_env("LISTING_YEAR_BUILT_MIN", None)
    new_listing_days: int = int(os.getenv("LISTING_NEW_DAYS", "7"))
    max_listings_in_report: int = 10


LISTING_FILTER = ListingFilter()
LISTINGS_JSON_PATH = Path(
    os.getenv("LISTINGS_JSON_PATH", str(BASE_DIR / "docs" / "data" / "listings.json"))
)
LISTING_ZIP_DELAY_SECONDS = 2.0
WEBHOOK_TIMEOUT_SECONDS = 20

# ---------------------------------------------------------------------------
# Interactive Nationwide Search Web App (FastAPI + SQLite Cache + TIGERweb)
# ---------------------------------------------------------------------------
CACHE_DB_PATH = Path(
    os.getenv("CACHE_DB_PATH", str(BASE_DIR / ".cache" / "market_cache.sqlite"))
)
CACHE_TTL_REDFIN_SECONDS = 7 * 24 * 3600
CACHE_TTL_FRED_SECONDS = 6 * 3600
CACHE_TTL_GEO_SECONDS = 30 * 24 * 3600
CACHE_TTL_LISTINGS_SECONDS = 6 * 3600

TIGERWEB_SCHOOL_BASE = (
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/School/MapServer"
)
TIGERWEB_ZCTA_QUERY_URL = (
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/"
    "PUMA_TAD_TAZ_UGA_ZCTA/MapServer/1/query"
)
TIGERWEB_SCHOOL_LAYERS: tuple[tuple[int, str], ...] = (
    (0, "Unified"),
    (2, "Elementary"),
    (1, "Secondary"),
)
