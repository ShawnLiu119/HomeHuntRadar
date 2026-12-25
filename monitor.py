"""Williamson County (North Austin) Housing Market Monitor - Phase 1 MVP.

Fetches official Redfin S3 County Single Family Residential housing data
(streamed in chunks for low memory footprint) and FRED 30-Year Fixed Mortgage
Rate data, evaluates buy-vs-rent decision thresholds, and sends a weekly
briefing email via Gmail SMTP (or prints to stdout when DRY_RUN=true).
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import smtplib
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterable, Optional

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config
import listings as listings_mod
import notifiers

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# Canonical column mapping supporting both current Redfin Data Center CSVs
# and legacy Redfin Market Tracker TSV column names.
REDFIN_COLUMN_ALIASES: dict[str, str] = {
    "last updated": "last_updated",
    "last_updated": "last_updated",
    "period begin": "period_begin",
    "period_begin": "period_begin",
    "period end": "period_end",
    "period_end": "period_end",
    "region name": "region",
    "region": "region",
    "property type": "property_type",
    "property_type": "property_type",
    "is seasonally adjusted": "is_seasonally_adjusted",
    "is_seasonally_adjusted": "is_seasonally_adjusted",
    "months of supply": "months_of_supply",
    "months_of_supply": "months_of_supply",
    "pending sales": "pending_sales",
    "pending_sales": "pending_sales",
    "median days on market (days)": "median_dom",
    "median_dom": "median_dom",
    "inventory": "inventory",
    "active listings": "active_listings",
    "median sale price nsa ($)": "median_sale_price",
    "median sale price ($)": "median_sale_price",
    "median_sale_price": "median_sale_price",
    "homes sold": "homes_sold",
    "homes_sold": "homes_sold",
}

NUMERIC_HOUSING_COLUMNS: tuple[str, ...] = (
    "months_of_supply",
    "pending_sales",
    "median_dom",
    "inventory",
    "active_listings",
    "median_sale_price",
    "homes_sold",
)


@dataclass(frozen=True)
class MetricComparison:
    """Latest metric value along with period-over-period and YoY deltas."""

    latest: Optional[float]
    prev_period: Optional[float]
    yoy_baseline: Optional[float]

    @property
    def mom_diff(self) -> Optional[float]:
        if _is_valid(self.latest) and _is_valid(self.prev_period):
            return self.latest - self.prev_period  # type: ignore[operator]
        return None

    @property
    def mom_pct(self) -> Optional[float]:
        if _is_valid(self.latest) and _is_valid(self.prev_period) and self.prev_period != 0:
            return ((self.latest - self.prev_period) / abs(self.prev_period)) * 100.0  # type: ignore[operator]
        return None

    @property
    def yoy_diff(self) -> Optional[float]:
        if _is_valid(self.latest) and _is_valid(self.yoy_baseline):
            return self.latest - self.yoy_baseline  # type: ignore[operator]
        return None

    @property
    def yoy_pct(self) -> Optional[float]:
        if _is_valid(self.latest) and _is_valid(self.yoy_baseline) and self.yoy_baseline != 0:
            return ((self.latest - self.yoy_baseline) / abs(self.yoy_baseline)) * 100.0  # type: ignore[operator]
        return None


@dataclass(frozen=True)
class AlertItem:
    """Single triggered alert from the decision engine."""

    code: str
    severity: str  # "red" | "yellow"
    emoji: str
    label: str
    detail: str
    guidance: str


@dataclass(frozen=True)
class DecisionResult:
    """Overall market status and all triggered signals."""

    overall_level: str  # "red" | "yellow" | "green"
    overall_emoji: str
    overall_label: str
    overall_summary: str
    alerts: tuple[AlertItem, ...]


def _is_valid(val: Optional[float]) -> bool:
    return val is not None and not math.isnan(val)


def _to_float(val: Any) -> Optional[float]:
    if val is None or pd.isna(val):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(num) or math.isinf(num) else num


def _round_opt(
    val: Optional[float], decimals: Optional[int] = None
) -> Optional[float | int]:
    """Round a finite float for JSON serialization, converting invalid values to None."""
    if val is None or math.isnan(val) or math.isinf(val):
        return None
    if decimals == 0:
        return int(round(val))
    if decimals is not None:
        return round(float(val), decimals)
    return float(val)


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def create_http_session() -> requests.Session:
    """Create a requests Session configured with retries and User-Agent."""
    session = requests.Session()
    retry = Retry(
        total=config.HTTP_MAX_RETRIES,
        connect=config.HTTP_MAX_RETRIES,
        read=config.HTTP_MAX_RETRIES,
        status=config.HTTP_MAX_RETRIES,
        backoff_factor=config.HTTP_BACKOFF_FACTOR,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD"),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": config.HTTP_USER_AGENT})
    return session


def _filter_non_seasonally_adjusted(df: pd.DataFrame) -> pd.DataFrame:
    """Keep non-seasonally-adjusted rows when that column is present."""
    if "is_seasonally_adjusted" not in df.columns:
        return df
    col = df["is_seasonally_adjusted"]
    if pd.api.types.is_bool_dtype(col):
        return df[~col]
    normalized = col.astype(str).str.strip().str.lower()
    return df[normalized.isin({"false", "0", "f", "no", "nan", ""})]


def _normalize_zip_series(series: pd.Series) -> pd.Series:
    """Normalize Redfin ZIP region values (ints, float-strings, or labels) to 5-digit strings."""
    cleaned = (
        series.astype(str)
        .str.strip()
        .str.replace(r"(?i)^zip\s*code:\s*", "", regex=True)
        .str.replace(r"\.0$", "", regex=True)
    )
    is_short_digits = cleaned.str.fullmatch(r"\d{1,5}")
    return cleaned.where(~is_short_digits, cleaned.str.zfill(5))


def _finalize_housing_df(df: pd.DataFrame, history_months: int) -> pd.DataFrame:
    """Parse dates/numerics, deduplicate by period_begin, and keep most recent months."""
    result = df.copy()
    result["period_begin"] = pd.to_datetime(result["period_begin"], errors="coerce")
    if "period_end" in result.columns:
        result["period_end"] = pd.to_datetime(result["period_end"], errors="coerce")
    result = result.dropna(subset=["period_begin"])

    for col in NUMERIC_HOUSING_COLUMNS:
        if col in result.columns:
            result[col] = pd.to_numeric(result[col], errors="coerce")
        else:
            result[col] = math.nan

    return (
        result.sort_values("period_begin")
        .drop_duplicates(subset=["period_begin"], keep="last")
        .tail(history_months)
        .reset_index(drop=True)
    )


def parse_redfin_stream(
    stream: Any,
    *,
    region: str = config.TARGET_REGION,
    property_type: str = config.TARGET_PROPERTY_TYPE,
    history_months: int = config.HISTORY_MONTHS,
    chunksize: int = config.REDFIN_CHUNK_SIZE,
    sep: str = ",",
    compression: Optional[str] = None,
) -> pd.DataFrame:
    """Stream-parse a Redfin CSV/TSV file in chunks and return recent records.

    Lowercases all column headers and selects only required columns during read
    to keep peak memory low on GitHub Actions runners.
    """
    wanted_lower = set(REDFIN_COLUMN_ALIASES.keys())
    matched_chunks: list[pd.DataFrame] = []

    reader = pd.read_csv(
        stream,
        sep=sep,
        compression=compression,
        chunksize=chunksize,
        usecols=lambda c: c.strip().lower() in wanted_lower,
        low_memory=False,
    )

    target_region_lower = region.strip().lower()
    target_prop_lower = property_type.strip().lower()

    for chunk in reader:
        chunk.columns = [c.strip().lower() for c in chunk.columns]
        chunk = chunk.rename(columns=REDFIN_COLUMN_ALIASES)

        # Deduplicate columns if an alias appeared twice in a dataset
        if chunk.columns.duplicated().any():
            chunk = chunk.loc[:, ~chunk.columns.duplicated()]

        if "region" not in chunk.columns or "property_type" not in chunk.columns:
            raise ValueError(
                f"Redfin dataset missing required filter columns. Got: {list(chunk.columns)}"
            )

        mask = (
            chunk["region"].astype(str).str.strip().str.lower().eq(target_region_lower)
            & chunk["property_type"]
            .astype(str)
            .str.strip()
            .str.lower()
            .eq(target_prop_lower)
        )
        filtered = chunk.loc[mask]
        if filtered.empty:
            continue

        filtered = _filter_non_seasonally_adjusted(filtered)
        if not filtered.empty:
            matched_chunks.append(filtered.copy())

    if not matched_chunks:
        raise ValueError(
            f"No Redfin rows found for region='{region}', property_type='{property_type}'."
        )

    df = pd.concat(matched_chunks, ignore_index=True)
    return _finalize_housing_df(df, history_months)


def parse_redfin_zip_stream(
    stream: Any,
    *,
    target_zips: Iterable[str] = config.TARGET_ZIPS.keys(),
    property_type: str = config.TARGET_PROPERTY_TYPE,
    history_months: int = config.HISTORY_MONTHS,
    chunksize: int = config.REDFIN_ZIP_CHUNK_SIZE,
    sep: str = ",",
    compression: Optional[str] = None,
) -> dict[str, pd.DataFrame]:
    """Single-pass chunked read of Redfin ZIP CSV/TSV returning a dict of DataFrames by ZIP."""
    ordered_zips = [str(z).strip().zfill(5) for z in target_zips]
    target_set = set(ordered_zips)
    if not target_set:
        return {}

    wanted_lower = set(REDFIN_COLUMN_ALIASES.keys())
    target_prop_lower = property_type.strip().lower()
    buckets: dict[str, list[pd.DataFrame]] = {z: [] for z in ordered_zips}

    reader = pd.read_csv(
        stream,
        sep=sep,
        compression=compression,
        chunksize=chunksize,
        usecols=lambda c: c.strip().lower() in wanted_lower,
        low_memory=False,
    )

    for chunk in reader:
        chunk.columns = [c.strip().lower() for c in chunk.columns]
        chunk = chunk.rename(columns=REDFIN_COLUMN_ALIASES)

        if chunk.columns.duplicated().any():
            chunk = chunk.loc[:, ~chunk.columns.duplicated()]

        if "region" not in chunk.columns or "property_type" not in chunk.columns:
            raise ValueError(
                f"Redfin ZIP dataset missing required filter columns. Got: {list(chunk.columns)}"
            )

        zip_codes = _normalize_zip_series(chunk["region"])
        mask = zip_codes.isin(target_set) & (
            chunk["property_type"]
            .astype(str)
            .str.strip()
            .str.lower()
            .eq(target_prop_lower)
        )
        if not mask.any():
            continue

        filtered = chunk.loc[mask].copy()
        filtered["_zip_code"] = zip_codes.loc[mask].values
        filtered = _filter_non_seasonally_adjusted(filtered)
        if filtered.empty:
            continue

        for zc, group in filtered.groupby("_zip_code"):
            buckets[zc].append(group.drop(columns=["_zip_code"]).copy())

    results: dict[str, pd.DataFrame] = {}
    for zc in ordered_zips:
        if not buckets[zc]:
            logger.warning(
                "No Redfin rows found for ZIP '%s' (property_type='%s').",
                zc,
                property_type,
            )
            continue
        combined = pd.concat(buckets[zc], ignore_index=True)
        finalized = _finalize_housing_df(combined, history_months)
        if not finalized.empty:
            results[zc] = finalized

    if not results:
        raise ValueError(
            f"No Redfin rows found for any target ZIPs {ordered_zips} "
            f"(property_type='{property_type}')."
        )
    return results


def fetch_zip_data(
    urls: Iterable[str] = config.REDFIN_ZIP_URLS,
    target_zips: dict[str, str] = config.TARGET_ZIPS,
    property_type: str = config.TARGET_PROPERTY_TYPE,
    history_months: int = config.HISTORY_MONTHS,
    session: Optional[requests.Session] = None,
) -> dict[str, pd.DataFrame]:
    """Stream-parse Redfin ZIP-level data for configured school-district ZIP codes."""
    own_session = session is None
    sess = session or create_http_session()
    errors: list[str] = []

    try:
        for url in urls:
            logger.info("Streaming Redfin ZIP data from %s", url)
            sep = "\t" if ".tsv" in url.lower() else ","
            compression = "gzip" if url.lower().endswith(".gz") else None
            try:
                with sess.get(
                    url,
                    stream=True,
                    timeout=(
                        config.HTTP_CONNECT_TIMEOUT_SECONDS,
                        config.HTTP_ZIP_READ_TIMEOUT_SECONDS,
                    ),
                ) as resp:
                    resp.raise_for_status()
                    resp.raw.decode_content = True
                    zip_dfs = parse_redfin_zip_stream(
                        resp.raw,
                        target_zips=target_zips.keys(),
                        property_type=property_type,
                        history_months=history_months,
                        chunksize=config.REDFIN_ZIP_CHUNK_SIZE,
                        sep=sep,
                        compression=compression,
                    )
                    summary_parts = [
                        f"{zc}:{len(df)}m" for zc, df in zip_dfs.items()
                    ]
                    logger.info(
                        "Loaded %d target ZIPs (%s)",
                        len(zip_dfs),
                        ", ".join(summary_parts),
                    )
                    return zip_dfs
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to fetch/parse Redfin ZIP URL %s: %s", url, exc)
                errors.append(f"{url}: {exc}")
    finally:
        if own_session:
            sess.close()

    raise RuntimeError(
        "Unable to fetch Redfin ZIP data from any configured URL:\n" + "\n".join(errors)
    )


def fetch_williamson_data(
    urls: Iterable[str] = config.REDFIN_COUNTY_URLS,
    region: str = config.TARGET_REGION,
    property_type: str = config.TARGET_PROPERTY_TYPE,
    history_months: int = config.HISTORY_MONTHS,
    session: Optional[requests.Session] = None,
) -> pd.DataFrame:
    """Download and stream-parse Redfin county data for Williamson County, TX."""
    own_session = session is None
    sess = session or create_http_session()
    errors: list[str] = []

    try:
        for url in urls:
            logger.info("Streaming Redfin county data from %s", url)
            sep = "\t" if ".tsv" in url.lower() else ","
            compression = "gzip" if url.lower().endswith(".gz") else None
            try:
                with sess.get(
                    url,
                    stream=True,
                    timeout=(
                        config.HTTP_CONNECT_TIMEOUT_SECONDS,
                        config.HTTP_READ_TIMEOUT_SECONDS,
                    ),
                ) as resp:
                    resp.raise_for_status()
                    resp.raw.decode_content = True
                    df = parse_redfin_stream(
                        resp.raw,
                        region=region,
                        property_type=property_type,
                        history_months=history_months,
                        chunksize=config.REDFIN_CHUNK_SIZE,
                        sep=sep,
                        compression=compression,
                    )
                    logger.info(
                        "Loaded %d monthly Redfin records (%s to %s)",
                        len(df),
                        df["period_begin"].min().strftime("%Y-%m-%d"),
                        df["period_begin"].max().strftime("%Y-%m-%d"),
                    )
                    return df
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to fetch/parse Redfin URL %s: %s", url, exc)
                errors.append(f"{url}: {exc}")
    finally:
        if own_session:
            sess.close()

    raise RuntimeError(
        "Unable to fetch Redfin data from any configured URL:\n" + "\n".join(errors)
    )


def parse_fred_csv(
    csv_text: str,
    *,
    history_months: int = config.HISTORY_MONTHS,
) -> pd.DataFrame:
    """Parse FRED MORTGAGE30US CSV text, dropping missing/'.' values."""
    df = pd.read_csv(io.StringIO(csv_text))
    df.columns = [c.strip().lower() for c in df.columns]

    date_col = next(
        (c for c in ("observation_date", "date") if c in df.columns),
        None,
    )
    value_col = next(
        (c for c in ("mortgage30us", "value") if c in df.columns),
        None,
    )
    if not date_col or not value_col:
        raise ValueError(f"Unexpected FRED CSV columns: {list(df.columns)}")

    df = df.rename(columns={date_col: "date", value_col: "rate"})
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["rate"] = df["rate"].astype(str).str.strip().replace({".": None, "": None})
    df["rate"] = pd.to_numeric(df["rate"], errors="coerce")
    df = (
        df.dropna(subset=["date", "rate"])
        .sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
    )

    if df.empty:
        raise ValueError("FRED MORTGAGE30US dataset returned no valid observations.")

    cutoff = df["date"].max() - pd.DateOffset(months=history_months)
    df = df[df["date"] >= cutoff].reset_index(drop=True)
    return df[["date", "rate"]]


def fetch_mortgage_rate(
    url: str = config.FRED_MORTGAGE30US_URL,
    history_months: int = config.HISTORY_MONTHS,
    session: Optional[requests.Session] = None,
) -> pd.DataFrame:
    """Fetch recent 24 months of FRED 30-Year Fixed Mortgage Rate (MORTGAGE30US)."""
    own_session = session is None
    sess = session or create_http_session()
    try:
        logger.info("Fetching FRED MORTGAGE30US data from %s", url)
        resp = sess.get(
            url,
            timeout=(
                config.HTTP_CONNECT_TIMEOUT_SECONDS,
                config.HTTP_READ_TIMEOUT_SECONDS,
            ),
        )
        resp.raise_for_status()
        df = parse_fred_csv(resp.text, history_months=history_months)
        logger.info(
            "Loaded %d weekly FRED records (%s to %s)",
            len(df),
            df["date"].min().strftime("%Y-%m-%d"),
            df["date"].max().strftime("%Y-%m-%d"),
        )
        return df
    finally:
        if own_session:
            sess.close()


def _find_row_near_date(
    df: pd.DataFrame,
    date_col: str,
    target_date: pd.Timestamp,
    max_days_diff: int,
) -> Optional[pd.Series]:
    """Return the row whose date is closest to target_date within tolerance."""
    if df.empty:
        return None
    diffs = (df[date_col] - target_date).abs()
    min_idx = diffs.idxmin()
    if diffs.loc[min_idx] <= pd.Timedelta(days=max_days_diff):
        return df.loc[min_idx]
    return None


def calculate_pending_to_active_ratio(
    pending_sales: Optional[float],
    active_listings: Optional[float],
    inventory: Optional[float] = None,
) -> Optional[float]:
    """Compute Pending-to-Active absorption ratio (%) with Inventory fallback."""
    if not _is_valid(pending_sales):
        return None
    denom: Optional[float] = None
    if _is_valid(active_listings) and active_listings > 0:  # type: ignore[operator]
        denom = active_listings
    elif _is_valid(inventory) and inventory > 0:  # type: ignore[operator]
        denom = inventory
    if denom is None:
        return None
    return round((pending_sales / denom) * 100.0, 1)  # type: ignore[operator]


def calculate_break_even_metrics(
    median_sale_price: Optional[float],
    mortgage_rate_pct: Optional[float],
    *,
    baseline_price: Optional[float] = None,
    assumptions: config.RentVsBuyAssumptions = config.RENT_VS_BUY,
) -> dict[str, Optional[float]]:
    """Simulate monthly net worth of buying vs renting to find break-even years."""
    if (
        not _is_valid(median_sale_price)
        or median_sale_price <= 0  # type: ignore[operator]
        or not _is_valid(mortgage_rate_pct)
        or mortgage_rate_pct < 0  # type: ignore[operator]
    ):
        return {
            "break_even_years": None,
            "monthly_rent": None,
            "monthly_own_cost": None,
            "monthly_pi": None,
        }

    price = float(median_sale_price)  # type: ignore[arg-type]
    rate_m = (float(mortgage_rate_pct) / 100.0) / 12.0  # type: ignore[arg-type]
    n_months = max(1, int(assumptions.loan_term_years) * 12)
    loan = price * (1.0 - assumptions.down_payment_pct)
    if rate_m > 0:
        factor = (1.0 + rate_m) ** n_months
        pi = loan * (rate_m * factor) / (factor - 1.0)
    else:
        pi = loan / n_months

    if assumptions.monthly_rent_override and assumptions.monthly_rent_override > 0:
        initial_rent = float(assumptions.monthly_rent_override)
    else:
        ref_price = (
            float(baseline_price)
            if (_is_valid(baseline_price) and baseline_price > 0)  # type: ignore[operator]
            else price
        )
        initial_rent = ref_price * assumptions.rent_to_price_monthly_ratio

    inv_m = (1.0 + assumptions.investment_return_rate) ** (1.0 / 12.0) - 1.0
    appr_m = (1.0 + assumptions.home_appreciation_rate) ** (1.0 / 12.0) - 1.0
    rent_m = (1.0 + assumptions.rent_growth_rate) ** (1.0 / 12.0) - 1.0
    carry_rate_m = (
        assumptions.property_tax_rate
        + assumptions.insurance_rate
        + assumptions.maintenance_rate
    ) / 12.0
    hoa_m = assumptions.hoa_annual / 12.0

    initial_own_cost = pi + price * carry_rate_m + hoa_m
    renter_portfolio = price * (
        assumptions.down_payment_pct + assumptions.buying_closing_cost_pct
    )
    buyer_portfolio = 0.0
    loan_bal = loan
    home_val = price
    monthly_rent = initial_rent
    prev_diff: Optional[float] = None
    break_even_years: Optional[float] = None

    for month in range(1, assumptions.max_years * 12 + 1):
        interest = loan_bal * rate_m
        principal = pi - interest
        loan_bal = max(0.0, loan_bal - principal)
        home_val *= 1.0 + appr_m

        own_cost = pi + home_val * carry_rate_m + hoa_m
        renter_portfolio *= 1.0 + inv_m
        buyer_portfolio *= 1.0 + inv_m
        if own_cost > monthly_rent:
            renter_portfolio += own_cost - monthly_rent
        else:
            buyer_portfolio += monthly_rent - own_cost

        buyer_net = home_val * (1.0 - assumptions.selling_closing_cost_pct) - loan_bal + buyer_portfolio
        diff = buyer_net - renter_portfolio
        if diff >= 0:
            if prev_diff is not None and prev_diff < 0:
                frac = -prev_diff / (diff - prev_diff)
                break_even_years = round((month - 1 + frac) / 12.0, 1)
            else:
                break_even_years = round(month / 12.0, 1)
            break

        prev_diff = diff
        monthly_rent *= 1.0 + rent_m

    return {
        "break_even_years": break_even_years,
        "monthly_rent": round(initial_rent, 0),
        "monthly_own_cost": round(initial_own_cost, 0),
        "monthly_pi": round(pi, 0),
    }


def _match_rate_for_period(
    mortgage_sorted: pd.DataFrame,
    period_begin: pd.Timestamp,
    period_end: Any,
    *,
    use_latest: bool = False,
) -> Optional[float]:
    if mortgage_sorted.empty:
        return None
    if use_latest:
        return _to_float(mortgage_sorted.iloc[-1]["rate"])
    cutoff = (
        period_end
        if isinstance(period_end, pd.Timestamp) and not pd.isna(period_end)
        else period_begin + pd.Timedelta(days=30)
    )
    prior = mortgage_sorted[mortgage_sorted["date"] <= cutoff]
    if not prior.empty:
        return _to_float(prior.iloc[-1]["rate"])
    return _to_float(mortgage_sorted.iloc[0]["rate"])


def _enrich_housing_derived_columns(
    housing_df: pd.DataFrame,
    mortgage_df: Optional[pd.DataFrame] = None,
    assumptions: config.RentVsBuyAssumptions = config.RENT_VS_BUY,
) -> tuple[pd.DataFrame, Optional[dict[str, Optional[float]]]]:
    """Attach pending_to_active_ratio and (if mortgage_df given) break_even_years."""
    df = housing_df.sort_values("period_begin").reset_index(drop=True).copy()
    df["pending_to_active_ratio"] = [
        calculate_pending_to_active_ratio(
            _to_float(row.get("pending_sales")),
            _to_float(row.get("active_listings")),
            _to_float(row.get("inventory")),
        )
        for _, row in df.iterrows()
    ]

    latest_detail: Optional[dict[str, Optional[float]]] = None
    if mortgage_df is not None and not mortgage_df.empty:
        m_sorted = mortgage_df.sort_values("date").reset_index(drop=True)
        prices = pd.to_numeric(df["median_sale_price"], errors="coerce").dropna()
        baseline_price = float(prices.mean()) if not prices.empty else None
        be_values: list[Optional[float]] = []
        last_idx = len(df) - 1
        for idx, row in df.iterrows():
            rate_used = _match_rate_for_period(
                m_sorted,
                row["period_begin"],
                row.get("period_end"),
                use_latest=(idx == last_idx),
            )
            price_used = _to_float(row.get("median_sale_price"))
            detail = calculate_break_even_metrics(
                price_used,
                rate_used,
                baseline_price=baseline_price,
                assumptions=assumptions,
            )
            be_values.append(detail["break_even_years"])
            if idx == last_idx:
                latest_detail = {
                    **detail,
                    "rate_used": rate_used,
                    "price_used": price_used,
                    "baseline_price": round(baseline_price, 0) if baseline_price else None,
                }
        df["break_even_years"] = [
            float(v) if v is not None else math.nan for v in be_values
        ]
    elif "break_even_years" not in df.columns:
        df["break_even_years"] = math.nan

    return df, latest_detail


def compute_housing_metrics(
    housing_df: pd.DataFrame,
    *,
    mortgage_df: Optional[pd.DataFrame] = None,
    assumptions: config.RentVsBuyAssumptions = config.RENT_VS_BUY,
) -> dict[str, Any]:
    """Compute latest values, MoM, and YoY comparisons for housing metrics."""
    if housing_df.empty:
        raise ValueError("Housing DataFrame is empty.")

    df, break_even_detail = _enrich_housing_derived_columns(
        housing_df, mortgage_df=mortgage_df, assumptions=assumptions
    )
    latest_row = df.iloc[-1]
    latest_date: pd.Timestamp = latest_row["period_begin"]

    # Previous month: prefer exact 1-month offset, fallback to second-to-last row
    prev_row = _find_row_near_date(
        df.iloc[:-1], "period_begin", latest_date - pd.DateOffset(months=1), max_days_diff=5
    )
    if prev_row is None and len(df) >= 2:
        prev_row = df.iloc[-2]

    # Year-over-year: same calendar month one year earlier
    yoy_row = _find_row_near_date(
        df.iloc[:-1], "period_begin", latest_date - pd.DateOffset(months=12), max_days_diff=10
    )

    metrics: dict[str, MetricComparison] = {}
    for col in NUMERIC_HOUSING_COLUMNS:
        metrics[col] = MetricComparison(
            latest=_to_float(latest_row.get(col)),
            prev_period=_to_float(prev_row.get(col)) if prev_row is not None else None,
            yoy_baseline=_to_float(yoy_row.get(col)) if yoy_row is not None else None,
        )

    metrics["pending_to_active_ratio"] = MetricComparison(
        latest=_to_float(latest_row.get("pending_to_active_ratio")),
        prev_period=(
            _to_float(prev_row.get("pending_to_active_ratio"))
            if prev_row is not None
            else None
        ),
        yoy_baseline=(
            _to_float(yoy_row.get("pending_to_active_ratio"))
            if yoy_row is not None
            else None
        ),
    )

    if mortgage_df is not None and not mortgage_df.empty:
        metrics["break_even_years"] = MetricComparison(
            latest=_to_float(latest_row.get("break_even_years")),
            prev_period=(
                _to_float(prev_row.get("break_even_years"))
                if prev_row is not None
                else None
            ),
            yoy_baseline=(
                _to_float(yoy_row.get("break_even_years"))
                if yoy_row is not None
                else None
            ),
        )

    period_end = latest_row.get("period_end")
    last_updated = latest_row.get("last_updated")

    return {
        "period_begin": latest_date.strftime("%Y-%m-%d"),
        "period_end": (
            period_end.strftime("%Y-%m-%d")
            if isinstance(period_end, pd.Timestamp) and not pd.isna(period_end)
            else None
        ),
        "prev_period": (
            prev_row["period_begin"].strftime("%Y-%m-%d")
            if prev_row is not None
            else None
        ),
        "yoy_period": (
            yoy_row["period_begin"].strftime("%Y-%m-%d")
            if yoy_row is not None
            else None
        ),
        "source_last_updated": (
            str(last_updated)
            if last_updated is not None and not pd.isna(last_updated)
            else None
        ),
        "metrics": metrics,
        "break_even_detail": break_even_detail,
    }


def compute_mortgage_metrics(mortgage_df: pd.DataFrame) -> dict[str, Any]:
    """Compute latest 30Y mortgage rate, WoW (previous reading), and YoY."""
    if mortgage_df.empty:
        raise ValueError("Mortgage DataFrame is empty.")

    df = mortgage_df.sort_values("date").reset_index(drop=True)
    latest_row = df.iloc[-1]
    latest_date: pd.Timestamp = latest_row["date"]
    prev_row = df.iloc[-2] if len(df) >= 2 else None
    yoy_row = _find_row_near_date(
        df.iloc[:-1], "date", latest_date - pd.DateOffset(years=1), max_days_diff=10
    )

    comparison = MetricComparison(
        latest=_to_float(latest_row["rate"]),
        prev_period=_to_float(prev_row["rate"]) if prev_row is not None else None,
        yoy_baseline=_to_float(yoy_row["rate"]) if yoy_row is not None else None,
    )

    return {
        "date": latest_date.strftime("%Y-%m-%d"),
        "prev_date": prev_row["date"].strftime("%Y-%m-%d") if prev_row is not None else None,
        "yoy_date": yoy_row["date"].strftime("%Y-%m-%d") if yoy_row is not None else None,
        "rate": comparison,
    }


def evaluate_alerts(
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> DecisionResult:
    """Evaluate decision rules against latest housing and mortgage metrics."""
    metrics: dict[str, MetricComparison] = housing_summary["metrics"]
    moi = metrics["months_of_supply"].latest
    dom = metrics["median_dom"].latest
    rate = mortgage_summary["rate"].latest

    alerts: list[AlertItem] = []

    if _is_valid(moi) and moi < thresholds.months_of_supply_below:  # type: ignore[operator]
        alerts.append(
            AlertItem(
                code="MOI_TIGHTENING",
                severity="red",
                emoji="🔴",
                label="库存收紧预警",
                detail=(
                    f"待售库存月数 (MOI) = {moi:.1f} 个月 "
                    f"(低于预警线 {thresholds.months_of_supply_below:.1f} 个月)"
                ),
                guidance="买方议价空间和 Seller Credit / 2-1 Buydown 补贴可能收窄。",
            )
        )

    if _is_valid(dom) and dom < thresholds.median_dom_below:  # type: ignore[operator]
        alerts.append(
            AlertItem(
                code="DOM_ACCELERATING",
                severity="yellow",
                emoji="🟡",
                label="去化加速信号",
                detail=(
                    f"库存周转天数 (Median DOM) = {dom:.0f} 天 "
                    f"(低于预警线 {thresholds.median_dom_below:.0f} 天)"
                ),
                guidance="房屋周转明显变快，市场活跃度回升。",
            )
        )

    if _is_valid(rate) and rate < thresholds.mortgage_30y_below:  # type: ignore[operator]
        alerts.append(
            AlertItem(
                code="RATE_INFLECTION",
                severity="yellow",
                emoji="🟡",
                label="利率拐点信号",
                detail=(
                    f"30 年固定房贷利率 (MORTGAGE30US) = {rate:.2f}% "
                    f"(低于预警线 {thresholds.mortgage_30y_below:.2f}%)"
                ),
                guidance="买房盈亏平衡点大幅前移，观望买家可能集中入场。",
            )
        )

    be_cmp = metrics.get("break_even_years")
    be_val = be_cmp.latest if be_cmp is not None else None
    if _is_valid(be_val) and be_val < thresholds.break_even_years_below:  # type: ignore[operator]
        alerts.append(
            AlertItem(
                code="BREAK_EVEN_READY",
                severity="red",
                emoji="🔴",
                label="盈亏平衡出手信号",
                detail=(
                    f"动态盈亏平衡年限 = {be_val:.1f} 年 "
                    f"(低于出手线 {thresholds.break_even_years_below:.1f} 年)"
                ),
                guidance="按当前利率和房价，买房持有不到 5 年即可跑赢租房，属于硬核出手窗口。",
            )
        )

    p2a_cmp = metrics.get("pending_to_active_ratio")
    p2a_val = p2a_cmp.latest if p2a_cmp is not None else None
    if _is_valid(p2a_val) and p2a_val > thresholds.pending_to_active_above:  # type: ignore[operator]
        alerts.append(
            AlertItem(
                code="ABSORPTION_SURGE",
                severity="yellow",
                emoji="🟡",
                label="吸收速度回暖信号",
                detail=(
                    f"市场吸收速度 (Pending/Active) = {p2a_val:.1f}% "
                    f"(高于预警线 {thresholds.pending_to_active_above:.1f}%)"
                ),
                guidance="买方需求正在加速消化挂牌库存，往往领先成交价反弹 1–2 个月。",
            )
        )

    if any(a.severity == "red" for a in alerts):
        return DecisionResult(
            overall_level="red",
            overall_emoji="🔴",
            overall_label="库存收紧预警",
            overall_summary="核心买方窗口出现收紧信号，建议密切评估看房与议价节奏。",
            alerts=tuple(alerts),
        )
    if alerts:
        return DecisionResult(
            overall_level="yellow",
            overall_emoji="🟡",
            overall_label="市场拐点关注",
            overall_summary="出现去化加速或利率下行信号，建议提升关注频率。",
            alerts=tuple(alerts),
        )
    return DecisionResult(
        overall_level="green",
        overall_emoji="🟢",
        overall_label="买方占优 / 维持观望",
        overall_summary="库存与周转仍偏向买家，可继续按原计划租房观察或从容议价。",
        alerts=(),
    )


def _fmt_num(val: Optional[float], decimals: int = 0, prefix: str = "", suffix: str = "") -> str:
    if not _is_valid(val):
        return "N/A"
    if decimals == 0:
        return f"{prefix}{val:,.0f}{suffix}"
    return f"{prefix}{val:,.{decimals}f}{suffix}"


def _fmt_delta(
    diff: Optional[float],
    pct: Optional[float],
    *,
    decimals: int = 1,
    prefix: str = "",
    unit: str = "",
    show_pct: bool = True,
) -> str:
    if not _is_valid(diff):
        return "N/A"
    sign = "+" if diff > 0 else ("-" if diff < 0 else "")
    abs_val = abs(diff)  # type: ignore[arg-type]
    if decimals == 0:
        base = f"{sign}{prefix}{abs_val:,.0f}{unit}"
    else:
        base = f"{sign}{prefix}{abs_val:,.{decimals}f}{unit}"
    if show_pct and _is_valid(pct):
        pct_sign = "+" if pct > 0 else ""  # type: ignore[operator]
        return f"{base} ({pct_sign}{pct:.1f}%)"
    return base


def _kpi_dict(
    cmp: MetricComparison, *, value_decimals: int = 0, diff_decimals: int = 0
) -> dict[str, Optional[float | int]]:
    return {
        "value": _round_opt(cmp.latest, value_decimals),
        "mom_diff": _round_opt(cmp.mom_diff, diff_decimals),
        "mom_pct": _round_opt(cmp.mom_pct, 1),
        "yoy_diff": _round_opt(cmp.yoy_diff, diff_decimals),
        "yoy_pct": _round_opt(cmp.yoy_pct, 1),
    }


def _normalize_existing_housing_row(row: Any) -> Optional[dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    period_begin = row.get("period_begin")
    if not isinstance(period_begin, str) or not period_begin.strip():
        return None
    period_end = row.get("period_end")
    return {
        "period_begin": period_begin.strip(),
        "period_end": period_end.strip() if isinstance(period_end, str) and period_end.strip() else None,
        "months_of_supply": _round_opt(_to_float(row.get("months_of_supply")), 1),
        "pending_sales": _round_opt(_to_float(row.get("pending_sales")), 0),
        "median_dom": _round_opt(_to_float(row.get("median_dom")), 0),
        "inventory": _round_opt(_to_float(row.get("inventory")), 0),
        "active_listings": _round_opt(_to_float(row.get("active_listings")), 0),
        "median_sale_price": _round_opt(_to_float(row.get("median_sale_price")), 0),
        "homes_sold": _round_opt(_to_float(row.get("homes_sold")), 0),
        "pending_to_active_ratio": _round_opt(
            _to_float(row.get("pending_to_active_ratio")), 1
        ),
        "break_even_years": _round_opt(_to_float(row.get("break_even_years")), 1),
    }


def _normalize_existing_mortgage_row(row: Any) -> Optional[dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    date_str = row.get("date")
    if not isinstance(date_str, str) or not date_str.strip():
        return None
    rate_val = _round_opt(_to_float(row.get("rate")), 2)
    if rate_val is None:
        return None
    return {"date": date_str.strip(), "rate": rate_val}


def _decision_to_dict(decision: DecisionResult) -> dict[str, Any]:
    return {
        "level": decision.overall_level,
        "emoji": decision.overall_emoji,
        "label": decision.overall_label,
        "summary": decision.overall_summary,
        "alerts": [
            {
                "code": item.code,
                "severity": item.severity,
                "emoji": item.emoji,
                "label": item.label,
                "detail": item.detail,
                "guidance": item.guidance,
            }
            for item in decision.alerts
        ],
    }


def _merge_housing_history(
    housing_df: pd.DataFrame,
    existing_rows: Any,
    mortgage_df: Optional[pd.DataFrame] = None,
) -> list[dict[str, Any]]:
    housing_by_date: dict[str, dict[str, Any]] = {}
    if isinstance(existing_rows, list):
        for old_row in existing_rows:
            norm = _normalize_existing_housing_row(old_row)
            if norm is not None:
                housing_by_date[norm["period_begin"]] = norm

    enriched_df, _ = _enrich_housing_derived_columns(
        housing_df, mortgage_df=mortgage_df
    )

    for _, row in enriched_df.sort_values("period_begin").iterrows():
        pb = row["period_begin"].strftime("%Y-%m-%d")
        pe_val = row.get("period_end")
        pe_str = (
            pe_val.strftime("%Y-%m-%d")
            if isinstance(pe_val, pd.Timestamp) and not pd.isna(pe_val)
            else None
        )
        housing_by_date[pb] = {
            "period_begin": pb,
            "period_end": pe_str,
            "months_of_supply": _round_opt(_to_float(row.get("months_of_supply")), 1),
            "pending_sales": _round_opt(_to_float(row.get("pending_sales")), 0),
            "median_dom": _round_opt(_to_float(row.get("median_dom")), 0),
            "inventory": _round_opt(_to_float(row.get("inventory")), 0),
            "active_listings": _round_opt(_to_float(row.get("active_listings")), 0),
            "median_sale_price": _round_opt(_to_float(row.get("median_sale_price")), 0),
            "homes_sold": _round_opt(_to_float(row.get("homes_sold")), 0),
            "pending_to_active_ratio": _round_opt(
                _to_float(row.get("pending_to_active_ratio")), 1
            ),
            "break_even_years": _round_opt(_to_float(row.get("break_even_years")), 1),
        }

    return [housing_by_date[k] for k in sorted(housing_by_date)]


def _build_break_even_kpi_dict(summary: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, MetricComparison] = summary["metrics"]
    be_cmp = metrics.get("break_even_years")
    detail = summary.get("break_even_detail") or {}
    base = (
        _kpi_dict(be_cmp, value_decimals=1, diff_decimals=1)
        if be_cmp is not None
        else {"value": None, "mom_diff": None, "mom_pct": None, "yoy_diff": None, "yoy_pct": None}
    )
    return {
        **base,
        "monthly_rent": _round_opt(_to_float(detail.get("monthly_rent")), 0),
        "monthly_own_cost": _round_opt(_to_float(detail.get("monthly_own_cost")), 0),
        "monthly_pi": _round_opt(_to_float(detail.get("monthly_pi")), 0),
        "rate_used": _round_opt(_to_float(detail.get("rate_used")), 2),
        "price_used": _round_opt(_to_float(detail.get("price_used")), 0),
        "baseline_price": _round_opt(_to_float(detail.get("baseline_price")), 0),
    }


def _build_absorption_kpi_dict(summary: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, MetricComparison] = summary["metrics"]
    p2a_cmp = metrics.get("pending_to_active_ratio")
    if p2a_cmp is not None:
        return _kpi_dict(p2a_cmp, value_decimals=1, diff_decimals=1)
    return {"value": None, "mom_diff": None, "mom_pct": None, "yoy_diff": None, "yoy_pct": None}


def build_history_payload(
    housing_df: pd.DataFrame,
    mortgage_df: pd.DataFrame,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: DecisionResult,
    *,
    existing_data: Optional[dict[str, Any]] = None,
    zip_dfs: Optional[dict[str, pd.DataFrame]] = None,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, DecisionResult]] = None,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
    now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """Build JSON payload with incremental merge of county and ZIP snapshots."""
    existing_housing_rows = (
        existing_data.get("housing_history", []) if isinstance(existing_data, dict) else []
    )
    housing_history = _merge_housing_history(
        housing_df, existing_housing_rows, mortgage_df=mortgage_df
    )

    mortgage_by_date: dict[str, dict[str, Any]] = {}
    if isinstance(existing_data, dict):
        for old_row in existing_data.get("mortgage_history", []):
            norm = _normalize_existing_mortgage_row(old_row)
            if norm is not None:
                mortgage_by_date[norm["date"]] = norm

    for _, row in mortgage_df.sort_values("date").iterrows():
        dt_str = row["date"].strftime("%Y-%m-%d")
        rate_val = _round_opt(_to_float(row.get("rate")), 2)
        if rate_val is not None:
            mortgage_by_date[dt_str] = {"date": dt_str, "rate": rate_val}

    # Merge ZIP-level entries while preserving any previously stored ZIP data if skipped
    existing_zips = (
        existing_data.get("zip_codes", {})
        if isinstance(existing_data, dict) and isinstance(existing_data.get("zip_codes"), dict)
        else {}
    )
    zip_codes_payload: dict[str, Any] = {}
    for zip_code, zip_label in config.TARGET_ZIPS.items():
        if (
            zip_dfs
            and zip_summaries
            and zip_decisions
            and zip_code in zip_dfs
            and zip_code in zip_summaries
            and zip_code in zip_decisions
        ):
            z_existing = existing_zips.get(zip_code, {})
            z_existing_rows = (
                z_existing.get("housing_history", [])
                if isinstance(z_existing, dict)
                else []
            )
            z_summary = zip_summaries[zip_code]
            z_metrics: dict[str, MetricComparison] = z_summary["metrics"]
            z_decision = zip_decisions[zip_code]
            zip_codes_payload[zip_code] = {
                "code": zip_code,
                "label": zip_label,
                "name": f"{zip_code} ({zip_label})",
                "status": _decision_to_dict(z_decision),
                "latest": {
                    "housing_period": z_summary["period_begin"],
                    "housing_period_end": z_summary.get("period_end"),
                    "housing_source_updated": z_summary.get("source_last_updated"),
                    "kpis": {
                        "months_of_supply": _kpi_dict(
                            z_metrics["months_of_supply"],
                            value_decimals=1,
                            diff_decimals=1,
                        ),
                        "pending_sales": _kpi_dict(z_metrics["pending_sales"]),
                        "median_dom": _kpi_dict(z_metrics["median_dom"]),
                        "inventory": _kpi_dict(z_metrics["inventory"]),
                        "active_listings": _kpi_dict(z_metrics["active_listings"]),
                        "median_sale_price": _kpi_dict(z_metrics["median_sale_price"]),
                        "homes_sold": _kpi_dict(z_metrics["homes_sold"]),
                        "pending_to_active_ratio": _build_absorption_kpi_dict(z_summary),
                        "break_even_years": _build_break_even_kpi_dict(z_summary),
                    },
                },
                "housing_history": _merge_housing_history(
                    zip_dfs[zip_code], z_existing_rows, mortgage_df=mortgage_df
                ),
            }
        elif zip_code in existing_zips:
            zip_codes_payload[zip_code] = existing_zips[zip_code]

    # Preserve any extra historical ZIP keys that may already exist in JSON
    for extra_zip, extra_val in existing_zips.items():
        if extra_zip not in zip_codes_payload:
            zip_codes_payload[extra_zip] = extra_val

    metrics: dict[str, MetricComparison] = housing_summary["metrics"]
    rate_cmp: MetricComparison = mortgage_summary["rate"]

    timestamp = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema_version": 2,
        "region": config.TARGET_REGION,
        "property_type": config.TARGET_PROPERTY_TYPE,
        "last_updated": timestamp,
        "thresholds": {
            "months_of_supply_below": float(thresholds.months_of_supply_below),
            "median_dom_below": float(thresholds.median_dom_below),
            "mortgage_30y_below": float(thresholds.mortgage_30y_below),
            "break_even_years_below": float(thresholds.break_even_years_below),
            "pending_to_active_above": float(thresholds.pending_to_active_above),
        },
        "status": _decision_to_dict(decision),
        "latest": {
            "housing_period": housing_summary["period_begin"],
            "housing_period_end": housing_summary.get("period_end"),
            "housing_source_updated": housing_summary.get("source_last_updated"),
            "mortgage_date": mortgage_summary["date"],
            "kpis": {
                "months_of_supply": _kpi_dict(
                    metrics["months_of_supply"], value_decimals=1, diff_decimals=1
                ),
                "pending_sales": _kpi_dict(metrics["pending_sales"]),
                "median_dom": _kpi_dict(metrics["median_dom"]),
                "mortgage_30y": {
                    "value": _round_opt(rate_cmp.latest, 2),
                    "wow_diff": _round_opt(rate_cmp.mom_diff, 2),
                    "yoy_diff": _round_opt(rate_cmp.yoy_diff, 2),
                    "prev_date": mortgage_summary.get("prev_date"),
                    "yoy_date": mortgage_summary.get("yoy_date"),
                },
                "inventory": _kpi_dict(metrics["inventory"]),
                "active_listings": _kpi_dict(metrics["active_listings"]),
                "median_sale_price": _kpi_dict(metrics["median_sale_price"]),
                "homes_sold": _kpi_dict(metrics["homes_sold"]),
                "pending_to_active_ratio": _build_absorption_kpi_dict(housing_summary),
                "break_even_years": _build_break_even_kpi_dict(housing_summary),
            },
        },
        "housing_history": housing_history,
        "mortgage_history": [mortgage_by_date[k] for k in sorted(mortgage_by_date)],
        "zip_codes": zip_codes_payload,
    }


def _strip_volatile_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "last_updated"}


def save_history_json(
    housing_df: pd.DataFrame,
    mortgage_df: pd.DataFrame,
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: DecisionResult,
    *,
    zip_dfs: Optional[dict[str, pd.DataFrame]] = None,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, DecisionResult]] = None,
    output_path: Optional[Path] = None,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> bool:
    """Persist and incrementally merge history.json. Returns True if file changed."""
    target_path = Path(output_path) if output_path is not None else config.HISTORY_JSON_PATH
    existing_data: Optional[dict[str, Any]] = None

    if target_path.exists():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_data = loaded
            else:
                logger.warning("Existing %s is not a JSON object; rebuilding.", target_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to read existing %s (%s); rebuilding.", target_path, exc)

    payload = build_history_payload(
        housing_df=housing_df,
        mortgage_df=mortgage_df,
        housing_summary=housing_summary,
        mortgage_summary=mortgage_summary,
        decision=decision,
        existing_data=existing_data,
        zip_dfs=zip_dfs,
        zip_summaries=zip_summaries,
        zip_decisions=zip_decisions,
        thresholds=thresholds,
    )

    if existing_data is not None and _strip_volatile_fields(payload) == _strip_volatile_fields(
        existing_data
    ):
        logger.info("No data changes detected; keeping existing %s", target_path)
        return False

    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    target_path.write_text(serialized, encoding="utf-8")
    logger.info(
        "Updated %s (%d housing months, %d mortgage weeks, %d ZIPs)",
        target_path,
        len(payload["housing_history"]),
        len(payload["mortgage_history"]),
        len(payload["zip_codes"]),
    )
    return True


def build_report(
    housing_summary: dict[str, Any],
    mortgage_summary: dict[str, Any],
    decision: DecisionResult,
    housing_df: pd.DataFrame,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
    dashboard_url: Optional[str] = None,
    zip_summaries: Optional[dict[str, dict[str, Any]]] = None,
    zip_decisions: Optional[dict[str, DecisionResult]] = None,
    listings_payload: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Generate email subject and plain-text weekly briefing body."""
    period_label = housing_summary["period_begin"][:7]
    metrics: dict[str, MetricComparison] = housing_summary["metrics"]
    rate_cmp: MetricComparison = mortgage_summary["rate"]

    moi_str = _fmt_num(metrics["months_of_supply"].latest, 1)
    dom_str = _fmt_num(metrics["median_dom"].latest, 0)
    rate_str = _fmt_num(rate_cmp.latest, 2, suffix="%")

    subject = (
        f"{decision.overall_emoji} [{decision.overall_label}] "
        f"{config.TARGET_REGION} 房市周报 ({period_label}) | "
        f"MOI {moi_str}月 · DOM {dom_str}天 · 利率 {rate_str}"
    )

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    period_range = housing_summary["period_begin"]
    if housing_summary["period_end"]:
        period_range = f"{period_range} ~ {housing_summary['period_end']}"

    lines: list[str] = [
        "============================================================",
        "  独栋屋市场监控周报",
        "============================================================",
        f"监控区域: {config.TARGET_REGION} ({config.TARGET_PROPERTY_TYPE})",
        f"房产数据周期: {period_range}"
        + (
            f" (Redfin 更新于 {housing_summary['source_last_updated']})"
            if housing_summary["source_last_updated"]
            else ""
        ),
        f"房贷利率日期: {mortgage_summary['date']} (FRED MORTGAGE30US)",
        f"简报生成时间: {generated_at}",
        "",
        "【一、综合决策状态】",
        f"状态: {decision.overall_emoji} {decision.overall_label}",
        f"建议: {decision.overall_summary}",
    ]

    if decision.alerts:
        lines.append("")
        lines.append("已触发预警信号:")
        for item in decision.alerts:
            lines.append(f"  - {item.emoji} {item.label}: {item.detail}")
            lines.append(f"    含义: {item.guidance}")
    else:
        lines.append(
            f"当前阈值参考: MOI < {thresholds.months_of_supply_below:.1f}月 | "
            f"DOM < {thresholds.median_dom_below:.0f}天 | "
            f"30Y 利率 < {thresholds.mortgage_30y_below:.1f}% | "
            f"盈亏平衡 < {thresholds.break_even_years_below:.1f}年 | "
            f"吸收速度 > {thresholds.pending_to_active_above:.0f}% (均未触发)"
        )

    moi = metrics["months_of_supply"]
    pending = metrics["pending_sales"]
    dom = metrics["median_dom"]
    inventory = metrics["inventory"]
    active = metrics["active_listings"]
    price = metrics["median_sale_price"]
    sold = metrics["homes_sold"]
    p2a = metrics.get("pending_to_active_ratio") or MetricComparison(None, None, None)
    be = metrics.get("break_even_years") or MetricComparison(None, None, None)
    be_detail = housing_summary.get("break_even_detail") or {}

    if _is_valid(be.latest):
        be_headline = f"{be.latest:.1f} 年"
        be_sentence = (
            f"按本周利率 ({_fmt_num(rate_cmp.latest, 2, suffix='%')}) 和中位房价 "
            f"({_fmt_num(price.latest, 0, prefix='$')})，买房需要住满 {be.latest:.1f} 年才比租房划算"
        )
    else:
        be_headline = "> 30 年" if be_detail else "N/A"
        be_sentence = (
            f"按本周利率 ({_fmt_num(rate_cmp.latest, 2, suffix='%')}) 和中位房价 "
            f"({_fmt_num(price.latest, 0, prefix='$')})，30 年内买房难以跑赢租房"
            if be_detail
            else "数据不足，暂无法计算"
        )
    be_cost_line = ""
    if _is_valid(be_detail.get("monthly_own_cost")) and _is_valid(be_detail.get("monthly_rent")):
        be_cost_line = (
            f" | 月均估算: 持有 {_fmt_num(be_detail.get('monthly_own_cost'), 0, prefix='$')}/月 "
            f"vs 租房 {_fmt_num(be_detail.get('monthly_rent'), 0, prefix='$')}/月"
        )

    lines.extend(
        [
            "",
            "【二、核心监控指标】",
            f"1. 待售库存月数 (MOI): {_fmt_num(moi.latest, 1, suffix=' 个月')}",
            f"   环比上月 (MoM): {_fmt_delta(moi.mom_diff, moi.mom_pct, decimals=1, unit=' 月')} | "
            f"同比去年 (YoY): {_fmt_delta(moi.yoy_diff, moi.yoy_pct, decimals=1, unit=' 月')}",
            "",
            f"2. 待成交合同 (Pending Sales): {_fmt_num(pending.latest, 0, suffix=' 套')}",
            f"   环比上月 (MoM): {_fmt_delta(pending.mom_diff, pending.mom_pct, decimals=0, unit=' 套')} | "
            f"同比去年 (YoY): {_fmt_delta(pending.yoy_diff, pending.yoy_pct, decimals=0, unit=' 套')}",
            "",
            f"3. 库存周转天数 (Median DOM): {_fmt_num(dom.latest, 0, suffix=' 天')}",
            f"   环比上月 (MoM): {_fmt_delta(dom.mom_diff, dom.mom_pct, decimals=0, unit=' 天')} | "
            f"同比去年 (YoY): {_fmt_delta(dom.yoy_diff, dom.yoy_pct, decimals=0, unit=' 天')}",
            "",
            f"4. 美国 30 年固定房贷利率 (MORTGAGE30US): {_fmt_num(rate_cmp.latest, 2, suffix='%')}",
            f"   环比上周 (WoW vs {mortgage_summary['prev_date'] or 'N/A'}): "
            f"{_fmt_delta(rate_cmp.mom_diff, None, decimals=2, unit=' pct', show_pct=False)} | "
            f"同比去年 (YoY vs {mortgage_summary['yoy_date'] or 'N/A'}): "
            f"{_fmt_delta(rate_cmp.yoy_diff, None, decimals=2, unit=' pct', show_pct=False)}",
            "",
            f"5. 动态盈亏平衡年限 (Break-Even Years): {be_headline}",
            f"   结论: {be_sentence}",
            f"   环比上月 (MoM): {_fmt_delta(be.mom_diff, None, decimals=1, unit=' 年', show_pct=False)} | "
            f"同比去年 (YoY): {_fmt_delta(be.yoy_diff, None, decimals=1, unit=' 年', show_pct=False)}{be_cost_line}",
            "",
            f"6. 市场吸收速度 (Pending-to-Active Ratio): {_fmt_num(p2a.latest, 1, suffix='%')}",
            f"   环比上月 (MoM): {_fmt_delta(p2a.mom_diff, None, decimals=1, unit=' pct', show_pct=False)} | "
            f"同比去年 (YoY): {_fmt_delta(p2a.yoy_diff, None, decimals=1, unit=' pct', show_pct=False)}",
            "",
            "【三、辅助参考指标】",
            f"- 月末在售库存 (Inventory): {_fmt_num(inventory.latest, 0, suffix=' 套')} "
            f"(MoM: {_fmt_delta(inventory.mom_diff, inventory.mom_pct, decimals=0)} | "
            f"YoY: {_fmt_delta(inventory.yoy_diff, inventory.yoy_pct, decimals=0)})",
            f"- 活跃挂牌总量 (Active Listings): {_fmt_num(active.latest, 0, suffix=' 套')} "
            f"(MoM: {_fmt_delta(active.mom_diff, active.mom_pct, decimals=0)} | "
            f"YoY: {_fmt_delta(active.yoy_diff, active.yoy_pct, decimals=0)})",
            f"- 中位成交价 (Median Sale Price): {_fmt_num(price.latest, 0, prefix='$')} "
            f"(MoM: {_fmt_delta(price.mom_diff, price.mom_pct, decimals=0, prefix='$')} | "
            f"YoY: {_fmt_delta(price.yoy_diff, price.yoy_pct, decimals=0, prefix='$')})",
            f"- 月度成交量 (Homes Sold): {_fmt_num(sold.latest, 0, suffix=' 套')} "
            f"(MoM: {_fmt_delta(sold.mom_diff, sold.mom_pct, decimals=0)} | "
            f"YoY: {_fmt_delta(sold.yoy_diff, sold.yoy_pct, decimals=0)})",
            "",
            "【四、近 6 个月核心走势快照】",
            f"{'月份':<9} {'MOI(月)':>8} {'Pending':>9} {'DOM(天)':>8} {'库存':>8} {'中位价':>11}",
            "-" * 60,
        ]
    )

    recent = housing_df.sort_values("period_begin").tail(6)
    for _, row in recent.iterrows():
        month_str = row["period_begin"].strftime("%Y-%m")
        lines.append(
            f"{month_str:<9} "
            f"{_fmt_num(_to_float(row.get('months_of_supply')), 1):>8} "
            f"{_fmt_num(_to_float(row.get('pending_sales')), 0):>9} "
            f"{_fmt_num(_to_float(row.get('median_dom')), 0):>8} "
            f"{_fmt_num(_to_float(row.get('inventory')), 0):>8} "
            f"{_fmt_num(_to_float(row.get('median_sale_price')), 0, prefix='$'):>11}"
        )

    if zip_summaries:
        ordered_present = [zc for zc in config.TARGET_ZIPS if zc in zip_summaries]
        sample_summary = zip_summaries[ordered_present[0]]
        zip_period_str = sample_summary["period_begin"]
        if sample_summary.get("period_end"):
            zip_period_str = f"{zip_period_str} ~ {sample_summary['period_end']}"

        lines.extend(
            [
                "",
                "【五、核心 10 分学区 ZIP 横向对比】",
                f"注: Redfin ZIP 数据为 3 个月滚动窗口 (最新周期: {zip_period_str})",
                f"{'ZIP':<6} {'状态':<3} {'MOI':>5} {'DOM':>4} {'吸收率':>6} {'盈亏年':>6} {'中位价':>10} {'价格YoY':>8}  片区",
                "-" * 82,
            ]
        )

        local_alerts: list[str] = []
        for zc in ordered_present:
            zs = zip_summaries[zc]
            zm = zs["metrics"]
            zd = zip_decisions.get(zc) if zip_decisions else None
            label = config.TARGET_ZIPS.get(zc, "")
            emoji = zd.overall_emoji if zd else "•"
            yoy_pct = zm["median_sale_price"].yoy_pct
            yoy_str = f"{yoy_pct:+.1f}%" if _is_valid(yoy_pct) else "N/A"
            p2a_cmp = zm.get("pending_to_active_ratio")
            p2a_str = f"{p2a_cmp.latest:.1f}%" if p2a_cmp and _is_valid(p2a_cmp.latest) else "N/A"
            be_cmp = zm.get("break_even_years")
            be_str = f"{be_cmp.latest:.1f}" if be_cmp and _is_valid(be_cmp.latest) else ">30"
            lines.append(
                f"{zc:<6} {emoji:<3} "
                f"{_fmt_num(zm['months_of_supply'].latest, 1):>5} "
                f"{_fmt_num(zm['median_dom'].latest, 0):>4} "
                f"{p2a_str:>6} "
                f"{be_str:>6} "
                f"{_fmt_num(zm['median_sale_price'].latest, 0, prefix='$'):>10} "
                f"{yoy_str:>8}  {label}"
            )
            if zd:
                for alert in zd.alerts:
                    if alert.code in {
                        "MOI_TIGHTENING",
                        "DOM_ACCELERATING",
                        "BREAK_EVEN_READY",
                        "ABSORPTION_SURGE",
                    }:
                        local_alerts.append(
                            f"  - {alert.emoji} {zc} ({label}): {alert.detail}"
                        )

        if local_alerts:
            lines.append("")
            lines.append("学区预警提示:")
            lines.extend(local_alerts)

    if isinstance(listings_payload, dict):
        criteria = listings_payload.get("criteria") or {}
        summary = listings_payload.get("summary") or {}
        items = listings_payload.get("listings") or []
        spec_parts = [
            f"{criteria.get('beds_min', config.LISTING_FILTER.beds_min)}+ Beds",
            f"{criteria.get('sqft_min', config.LISTING_FILTER.sqft_min):,}+ Sqft",
            f"${criteria.get('price_min', config.LISTING_FILTER.price_min):,} - "
            f"${criteria.get('price_max', config.LISTING_FILTER.price_max):,}",
        ]
        if criteria.get("year_built_min"):
            spec_parts.append(f"Year >= {criteria['year_built_min']}")

        lines.extend(
            [
                "",
                "【六、精选学区新盘与降价房源】",
                f"筛选条件: {' | '.join(spec_parts)}",
                f"当前统计: 匹配 {summary.get('total_matching', len(items))} 套 · "
                f"新盘 {summary.get('new_count', 0)} 套 · "
                f"降价 {summary.get('price_drop_count', 0)} 套",
            ]
        )
        if not items:
            lines.append("本周目标学区暂无符合筛选条件的在售房源。")
        else:
            max_show = config.LISTING_FILTER.max_listings_in_report
            for item in items[:max_show]:
                if item.get("is_price_drop") and item.get("price_drop_amount"):
                    tag = f"[降价 -${item['price_drop_amount']:,}]"
                elif item.get("is_new"):
                    tag = "[新盘]"
                else:
                    tag = "[在售]"
                yr_str = f" / {item['year_built']}年" if item.get("year_built") else ""
                baths_str = f"{item['baths']}ba" if item.get("baths") is not None else "N/A ba"
                dom_str = (
                    f"{item['days_on_mls']}天" if item.get("days_on_mls") is not None else "N/A"
                )
                lines.append(
                    f"  - {tag} {item.get('zip_code')} {item.get('address')} | "
                    f"${item.get('list_price', 0):,} | "
                    f"{item.get('beds')}bd/{baths_str}/{item.get('sqft', 0):,}sf{yr_str} | "
                    f"DOM {dom_str}"
                )
                if item.get("property_url"):
                    lines.append(f"    链接: {item['property_url']}")

    resolved_dashboard_url = (
        dashboard_url if dashboard_url is not None else config.get_dashboard_url()
    )
    if resolved_dashboard_url:
        lines.extend(["", f"在线趋势看板 (GitHub Pages): {resolved_dashboard_url}"])

    lines.extend(
        [
            "",
            "------------------------------------------------------------",
            "数据源: Redfin Data Center (S3 Public Data) & FRED (MORTGAGE30US)",
        ]
    )

    return subject, "\n".join(lines)


def send_email(subject: str, body: str, *, dry_run: bool = False) -> None:
    """Send plain-text briefing via Gmail SMTP, or print to stdout in DRY_RUN mode."""
    if dry_run:
        logger.info("DRY_RUN=true — skipping SMTP delivery. Printing report:")
        print("\n" + "=" * 60)
        print(f"SUBJECT: {subject}")
        print("=" * 60)
        print(body)
        return

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    to_email = os.getenv("TO_EMAIL", "").strip()

    missing = [
        name
        for name, val in (
            ("SMTP_USER", smtp_user),
            ("SMTP_PASS", smtp_pass),
            ("TO_EMAIL", to_email),
        )
        if not val
    ]
    if missing:
        raise EnvironmentError(
            f"Missing required SMTP environment variables: {', '.join(missing)}. "
            "Set DRY_RUN=true to preview the report locally without sending email."
        )

    recipients = [addr.strip() for addr in to_email.split(",") if addr.strip()]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    logger.info(
        "Sending weekly report via %s:%d to %s",
        config.SMTP_HOST,
        config.SMTP_PORT,
        ", ".join(recipients),
    )

    if config.SMTP_PORT == 465:
        with smtplib.SMTP_SSL(
            config.SMTP_HOST,
            config.SMTP_PORT,
            timeout=config.SMTP_TIMEOUT_SECONDS,
        ) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(
            config.SMTP_HOST,
            config.SMTP_PORT,
            timeout=config.SMTP_TIMEOUT_SECONDS,
        ) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)

    logger.info("Weekly report email sent successfully.")


def main() -> int:
    """Entry point for the Williamson County Housing Market Monitor."""
    dry_run = _parse_bool_env("DRY_RUN", default=False)
    skip_zips = _parse_bool_env("SKIP_ZIPS", default=False)
    skip_listings = _parse_bool_env("SKIP_LISTINGS", default=False)
    session = create_http_session()
    try:
        housing_df = fetch_williamson_data(session=session)
        mortgage_df = fetch_mortgage_rate(session=session)

        housing_summary = compute_housing_metrics(housing_df, mortgage_df=mortgage_df)
        mortgage_summary = compute_mortgage_metrics(mortgage_df)
        decision = evaluate_alerts(housing_summary, mortgage_summary)

        zip_dfs: Optional[dict[str, pd.DataFrame]] = None
        zip_summaries: Optional[dict[str, dict[str, Any]]] = None
        zip_decisions: Optional[dict[str, DecisionResult]] = None

        if skip_zips:
            logger.info("SKIP_ZIPS=true — skipping Redfin ZIP-level download.")
        else:
            try:
                zip_dfs = fetch_zip_data(session=session)
                zip_summaries = {}
                zip_decisions = {}
                for zc, z_df in zip_dfs.items():
                    z_summary = compute_housing_metrics(z_df, mortgage_df=mortgage_df)
                    zip_summaries[zc] = z_summary
                    zip_decisions[zc] = evaluate_alerts(z_summary, mortgage_summary)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ZIP-level fetch failed; continuing with county data only: %s",
                    exc,
                )
                zip_dfs = None
                zip_summaries = None
                zip_decisions = None

        save_history_json(
            housing_df=housing_df,
            mortgage_df=mortgage_df,
            housing_summary=housing_summary,
            mortgage_summary=mortgage_summary,
            decision=decision,
            zip_dfs=zip_dfs,
            zip_summaries=zip_summaries,
            zip_decisions=zip_decisions,
        )

        listings_payload: Optional[dict[str, Any]] = None
        if skip_listings:
            logger.info("SKIP_LISTINGS=true — skipping Phase 4 micro-listing scrape.")
        elif listings_mod.is_homeharvest_available():
            try:
                listings_payload = listings_mod.collect_and_save_listings()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "HomeHarvest listing scrape failed; continuing without micro listings: %s",
                    exc,
                )
                listings_payload = None
        else:
            logger.info(
                "homeharvest not installed (requires Python >= 3.11); skipping Phase 4 micro-listing scrape."
            )

        dashboard_url = config.get_dashboard_url()
        subject, body = build_report(
            housing_summary=housing_summary,
            mortgage_summary=mortgage_summary,
            decision=decision,
            housing_df=housing_df,
            dashboard_url=dashboard_url,
            zip_summaries=zip_summaries,
            zip_decisions=zip_decisions,
            listings_payload=listings_payload,
        )

        if dry_run:
            send_email(subject, body, dry_run=True)
            notifiers.dispatch_webhooks(
                subject,
                housing_summary,
                mortgage_summary,
                decision,
                zip_summaries=zip_summaries,
                zip_decisions=zip_decisions,
                listings_payload=listings_payload,
                dashboard_url=dashboard_url,
                dry_run=True,
                session=session,
            )
            return 0

        smtp_vals = (
            os.getenv("SMTP_USER", "").strip(),
            os.getenv("SMTP_PASS", "").strip(),
            os.getenv("TO_EMAIL", "").strip(),
        )
        smtp_all_set = all(smtp_vals)
        smtp_any_set = any(smtp_vals)
        webhook_channels = notifiers.get_configured_webhook_channels()

        if smtp_any_set and not smtp_all_set:
            raise EnvironmentError(
                "Incomplete SMTP configuration: set SMTP_USER, SMTP_PASS, and TO_EMAIL."
            )
        if not smtp_all_set and not webhook_channels:
            raise EnvironmentError(
                "No notification channels configured. Set Gmail SMTP secrets "
                "(SMTP_USER, SMTP_PASS, TO_EMAIL) and/or webhook secrets "
                "(DISCORD_WEBHOOK_URL, SLACK_WEBHOOK_URL, TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID), "
                "or set DRY_RUN=true to preview locally."
            )

        if smtp_all_set:
            send_email(subject, body, dry_run=False)
        if webhook_channels:
            notifiers.dispatch_webhooks(
                subject,
                housing_summary,
                mortgage_summary,
                decision,
                zip_summaries=zip_summaries,
                zip_decisions=zip_decisions,
                listings_payload=listings_payload,
                dashboard_url=dashboard_url,
                dry_run=False,
                session=session,
            )
        return 0
    except Exception:  # noqa: BLE001
        logger.exception("Housing market monitor run failed.")
        return 1
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
