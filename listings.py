"""Micro-level listing tracker (Phase 4) powered by HomeHarvest.

Tracks active Single Family Residential listings in target school-district ZIPs
matching configurable spec filters (beds, sqft, price range, optional year built),
detects newly listed and price-reduced homes using a persisted price_tracker map,
and exports sanitized JSON to docs/data/listings.json.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

import config

logger = logging.getLogger(__name__)

_EXCLUDED_PROPERTY_KEYWORDS = (
    "condo",
    "co-op",
    "coop",
    "townhouse",
    "townhome",
    "multi",
    "duplex",
    "triplex",
    "quad",
    "land",
    "lot",
    "mobile",
    "manufactured",
    "apartment",
)


def is_homeharvest_available() -> bool:
    """Return True if homeharvest.scrape_property can be imported."""
    try:
        from homeharvest import scrape_property  # noqa: F401
    except ImportError:
        return False
    return True


def _to_float(val: Any) -> Optional[float]:
    if val is None or pd.isna(val):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(num) or math.isinf(num) else num


def _to_int(val: Any) -> Optional[int]:
    num = _to_float(val)
    return int(round(num)) if num is not None else None


def _to_clean_str(val: Any) -> str:
    if val is None or pd.isna(val):
        return ""
    return str(val).strip()


def _normalize_zip(val: Any) -> str:
    raw = _to_clean_str(val)
    if not raw:
        return ""
    raw = re.sub(r"(?i)^zip\s*code:\s*", "", raw)
    raw = re.sub(r"\.0$", "", raw)
    if re.fullmatch(r"\d{1,5}", raw):
        return raw.zfill(5)
    m = re.search(r"\b(\d{5})\b", raw)
    return m.group(1) if m else raw


def _normalize_date_str(val: Any) -> Optional[str]:
    if val is None or pd.isna(val):
        return None
    parsed = pd.to_datetime(val, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.strftime("%Y-%m-%d")


def _first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row:
            val = row[key]
            if val is not None and not pd.isna(val) and str(val).strip() != "":
                return val
    return None


def _is_single_family_label(raw_label: str) -> bool:
    if not raw_label:
        return True
    low = raw_label.lower()
    return not any(tok in low for tok in _EXCLUDED_PROPERTY_KEYWORDS)


def _build_scrape_kwargs(
    scrape_fn: Callable[..., Any],
    zip_code: str,
    criteria: config.ListingFilter,
) -> dict[str, Any]:
    """Pass only parameters supported by the installed version of homeharvest."""
    try:
        params = inspect.signature(scrape_fn).parameters
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        params = {}
        has_var_kw = False

    candidates: dict[str, Any] = {
        "location": zip_code,
        "listing_type": "for_sale",
        "property_type": list(criteria.property_types),
        "price_min": criteria.price_min,
        "price_max": criteria.price_max,
        "sqft_min": criteria.sqft_min,
        "beds_min": criteria.beds_min,
    }
    if criteria.year_built_min is not None:
        candidates["year_built_min"] = criteria.year_built_min

    if has_var_kw or not params:
        return candidates
    return {k: v for k, v in candidates.items() if k in params}


def fetch_raw_listings_for_zips(
    target_zips: dict[str, str] = config.TARGET_ZIPS,
    criteria: config.ListingFilter = config.LISTING_FILTER,
    *,
    scrape_fn: Optional[Callable[..., Any]] = None,
) -> pd.DataFrame:
    """Scrape active for-sale listings across target ZIP codes using HomeHarvest."""
    is_live = scrape_fn is None
    if scrape_fn is None:
        try:
            from homeharvest import scrape_property
        except ImportError as exc:
            raise RuntimeError(
                "homeharvest is not installed (requires Python >= 3.11)."
            ) from exc
        scrape_fn = scrape_property

    frames: list[pd.DataFrame] = []
    zip_list = list(target_zips.keys())

    for idx, zip_code in enumerate(zip_list):
        if is_live and idx > 0 and config.LISTING_ZIP_DELAY_SECONDS > 0:
            time.sleep(config.LISTING_ZIP_DELAY_SECONDS)

        kwargs = _build_scrape_kwargs(scrape_fn, zip_code, criteria)
        try:
            logger.info("Scraping active listings for ZIP %s ...", zip_code)
            df = scrape_fn(**kwargs)
            if isinstance(df, pd.DataFrame) and not df.empty:
                tagged = df.copy()
                tagged["_target_zip"] = zip_code
                frames.append(tagged)
                logger.info("ZIP %s returned %d raw listings.", zip_code, len(tagged))
            else:
                logger.info("ZIP %s returned 0 listings.", zip_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to scrape listings for ZIP %s: %s", zip_code, exc)

    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def normalize_and_filter_listings(
    raw_df: pd.DataFrame,
    *,
    criteria: config.ListingFilter = config.LISTING_FILTER,
    target_zips: dict[str, str] = config.TARGET_ZIPS,
) -> list[dict[str, Any]]:
    """Normalize HomeHarvest rows and apply strict spec filters."""
    if raw_df is None or raw_df.empty:
        return []

    df = raw_df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    if df.columns.duplicated().any():
        df = df.loc[:, ~df.columns.duplicated()]

    allowed_zips = {_normalize_zip(z) for z in target_zips.keys()} if target_zips else set()
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for row in df.to_dict(orient="records"):
        style_raw = _to_clean_str(
            _first_present(row, ("style", "property_type", "home_type"))
        )
        if not _is_single_family_label(style_raw):
            continue

        zip_code = _normalize_zip(_first_present(row, ("zip_code", "_target_zip")))
        if allowed_zips and zip_code not in allowed_zips:
            continue

        list_price = _to_int(_first_present(row, ("list_price", "price")))
        beds = _to_float(_first_present(row, ("beds", "bedrooms")))
        sqft = _to_int(_first_present(row, ("sqft", "living_area", "building_sqft")))
        year_built = _to_int(_first_present(row, ("year_built",)))

        if list_price is None or not (criteria.price_min <= list_price <= criteria.price_max):
            continue
        if beds is None or beds < criteria.beds_min:
            continue
        if sqft is None or sqft < criteria.sqft_min:
            continue
        if criteria.year_built_min is not None:
            if year_built is None or year_built < criteria.year_built_min:
                continue

        baths = _to_float(_first_present(row, ("baths", "bathrooms")))
        if baths is None:
            full_baths = _to_float(row.get("full_baths"))
            half_baths = _to_float(row.get("half_baths"))
            if full_baths is not None or half_baths is not None:
                baths = (full_baths or 0.0) + 0.5 * (half_baths or 0.0)

        address = _to_clean_str(
            _first_present(
                row,
                ("full_street_address", "street", "formatted_address", "address"),
            )
        )
        city = _to_clean_str(row.get("city"))
        property_url = _to_clean_str(_first_present(row, ("property_url", "url")))
        mls_id = _to_clean_str(
            _first_present(row, ("mls_id", "mls #", "mls_number", "property_id"))
        )
        listing_id = (
            mls_id
            or property_url
            or f"{zip_code}:{address.lower()}"
        )
        if not listing_id or listing_id in seen_ids:
            continue
        seen_ids.add(listing_id)

        original_price = _to_int(_first_present(row, ("original_list_price",)))
        days_on_mls = _to_int(_first_present(row, ("days_on_mls", "dom")))
        list_date = _normalize_date_str(row.get("list_date"))
        price_per_sqft = _to_int(_first_present(row, ("price_per_sqft",)))
        if price_per_sqft is None and sqft > 0:
            price_per_sqft = int(round(list_price / sqft))

        beds_out: int | float = int(beds) if beds.is_integer() else round(beds, 1)
        baths_out: Optional[int | float] = None
        if baths is not None:
            baths_out = int(baths) if baths.is_integer() else round(baths, 1)

        normalized.append(
            {
                "listing_id": listing_id,
                "zip_code": zip_code,
                "neighborhood": target_zips.get(zip_code, ""),
                "address": address or "N/A",
                "city": city,
                "list_price": list_price,
                "original_list_price": original_price,
                "price_per_sqft": price_per_sqft,
                "beds": beds_out,
                "baths": baths_out,
                "sqft": sqft,
                "year_built": year_built,
                "days_on_mls": days_on_mls,
                "list_date": list_date,
                "property_url": property_url or None,
            }
        )

    return normalized


def detect_new_and_price_drops(
    listings: list[dict[str, Any]],
    *,
    existing_data: Optional[dict[str, Any]] = None,
    criteria: config.ListingFilter = config.LISTING_FILTER,
    today: Optional[date] = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Annotate listings with is_new / price-drop fields and return updated price_tracker."""
    ref_today = today or datetime.now(timezone.utc).date()
    today_str = ref_today.strftime("%Y-%m-%d")

    prev_tracker: dict[str, dict[str, Any]] = {}
    if isinstance(existing_data, dict) and isinstance(
        existing_data.get("price_tracker"), dict
    ):
        for lid, entry in existing_data["price_tracker"].items():
            if isinstance(entry, dict) and _to_int(entry.get("last_price")) is not None:
                prev_tracker[str(lid)] = {
                    "first_seen": str(entry.get("first_seen") or today_str),
                    "initial_price": _to_int(entry.get("initial_price"))
                    or _to_int(entry.get("last_price")),
                    "last_price": _to_int(entry.get("last_price")),
                    "last_seen": str(entry.get("last_seen") or today_str),
                }

    has_prior_snapshot = bool(prev_tracker)
    next_tracker: dict[str, dict[str, Any]] = {}
    enriched: list[dict[str, Any]] = []

    for item in listings:
        lid = item["listing_id"]
        cur_price = item["list_price"]
        dom = item.get("days_on_mls")
        list_date_str = item.get("list_date")
        orig_price = item.get("original_list_price")

        recent_by_dom = dom is not None and dom <= criteria.new_listing_days
        recent_by_date = False
        if list_date_str:
            try:
                ld = datetime.strptime(list_date_str, "%Y-%m-%d").date()
                recent_by_date = (ref_today - ld).days <= criteria.new_listing_days
            except ValueError:
                recent_by_date = False

        unseen_since_last = has_prior_snapshot and (lid not in prev_tracker)
        is_new = bool(recent_by_dom or recent_by_date or unseen_since_last)

        is_price_drop = False
        previous_price: Optional[int] = None
        price_drop_amount: Optional[int] = None
        price_drop_pct: Optional[float] = None

        prev_entry = prev_tracker.get(lid)
        if prev_entry and prev_entry["last_price"] and prev_entry["last_price"] > cur_price:
            previous_price = prev_entry["last_price"]
            price_drop_amount = previous_price - cur_price
            price_drop_pct = round((price_drop_amount / previous_price) * 100.0, 1)
            is_price_drop = True
        elif orig_price is not None and orig_price > cur_price:
            previous_price = orig_price
            price_drop_amount = orig_price - cur_price
            price_drop_pct = round((price_drop_amount / orig_price) * 100.0, 1)
            is_price_drop = True

        if prev_entry:
            next_tracker[lid] = {
                "first_seen": prev_entry["first_seen"],
                "initial_price": prev_entry["initial_price"],
                "last_price": cur_price,
                "last_seen": today_str,
            }
        else:
            next_tracker[lid] = {
                "first_seen": today_str,
                "initial_price": orig_price if orig_price is not None else cur_price,
                "last_price": cur_price,
                "last_seen": today_str,
            }

        enriched.append(
            {
                **item,
                "is_new": is_new,
                "is_price_drop": is_price_drop,
                "previous_price": previous_price,
                "price_drop_amount": price_drop_amount,
                "price_drop_pct": price_drop_pct,
            }
        )

    enriched.sort(
        key=lambda x: (
            not x["is_price_drop"],
            not x["is_new"],
            x["days_on_mls"] if x["days_on_mls"] is not None else 9999,
            x["list_price"],
        )
    )
    return enriched, next_tracker


def build_listings_payload(
    listings: list[dict[str, Any]],
    price_tracker: dict[str, dict[str, Any]],
    *,
    criteria: config.ListingFilter = config.LISTING_FILTER,
    now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """Build sanitized JSON payload for docs/data/listings.json."""
    timestamp = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema_version": 1,
        "last_updated": timestamp,
        "criteria": {
            "property_types": list(criteria.property_types),
            "beds_min": criteria.beds_min,
            "sqft_min": criteria.sqft_min,
            "price_min": criteria.price_min,
            "price_max": criteria.price_max,
            "year_built_min": criteria.year_built_min,
            "new_listing_days": criteria.new_listing_days,
            "zips": list(config.TARGET_ZIPS.keys()),
        },
        "summary": {
            "total_matching": len(listings),
            "new_count": sum(1 for x in listings if x.get("is_new")),
            "price_drop_count": sum(1 for x in listings if x.get("is_price_drop")),
            "by_zip": {
                zc: sum(1 for x in listings if x.get("zip_code") == zc)
                for zc in config.TARGET_ZIPS
            },
        },
        "listings": listings,
        "price_tracker": price_tracker,
    }


def _strip_volatile(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "last_updated"}


def _load_existing_listings(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read existing %s (%s); rebuilding.", path, exc)
        return None


def save_listings_json(
    listings: list[dict[str, Any]],
    price_tracker: dict[str, dict[str, Any]],
    *,
    output_path: Optional[Path] = None,
    criteria: config.ListingFilter = config.LISTING_FILTER,
) -> bool:
    """Persist listings.json with idempotency check. Returns True if file changed."""
    target_path = Path(output_path) if output_path is not None else config.LISTINGS_JSON_PATH
    existing = _load_existing_listings(target_path)
    payload = build_listings_payload(listings, price_tracker, criteria=criteria)

    if existing is not None and _strip_volatile(payload) == _strip_volatile(existing):
        logger.info("No listing changes detected; keeping existing %s", target_path)
        return False

    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    target_path.write_text(serialized, encoding="utf-8")
    logger.info(
        "Updated %s (%d matching, %d new, %d price drops)",
        target_path,
        payload["summary"]["total_matching"],
        payload["summary"]["new_count"],
        payload["summary"]["price_drop_count"],
    )
    return True


def collect_and_save_listings(
    *,
    output_path: Optional[Path] = None,
    criteria: config.ListingFilter = config.LISTING_FILTER,
    target_zips: dict[str, str] = config.TARGET_ZIPS,
    scrape_fn: Optional[Callable[..., Any]] = None,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Fetch, filter, detect new/price-drop listings, persist JSON, and return payload."""
    target_path = Path(output_path) if output_path is not None else config.LISTINGS_JSON_PATH
    existing = _load_existing_listings(target_path)

    raw_df = fetch_raw_listings_for_zips(
        target_zips=target_zips,
        criteria=criteria,
        scrape_fn=scrape_fn,
    )
    filtered = normalize_and_filter_listings(
        raw_df,
        criteria=criteria,
        target_zips=target_zips,
    )
    enriched, next_tracker = detect_new_and_price_drops(
        filtered,
        existing_data=existing,
        criteria=criteria,
        today=today,
    )
    save_listings_json(
        enriched,
        next_tracker,
        output_path=target_path,
        criteria=criteria,
    )
    return build_listings_payload(enriched, next_tracker, criteria=criteria)
