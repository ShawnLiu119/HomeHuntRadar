"""On-demand nationwide housing market query engine backed by SQLite caching."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Optional

import pandas as pd
import requests

import cache as cache_mod
import config
import geo_resolver
import listings as listings_mod
import monitor

logger = logging.getLogger(__name__)


def _housing_rows_from_df(
    df: pd.DataFrame, mortgage_df: Optional[pd.DataFrame] = None
) -> list[dict[str, Any]]:
    return monitor._merge_housing_history(df, [], mortgage_df=mortgage_df)


def _mortgage_rows_from_df(df: pd.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for _, row in df.sort_values("date").iterrows():
        rate_val = monitor._round_opt(monitor._to_float(row.get("rate")), 2)
        if rate_val is not None:
            rows.append({"date": row["date"].strftime("%Y-%m-%d"), "rate": rate_val})
    return rows


def _df_from_housing_rows(rows: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["period_begin"] = pd.to_datetime(df["period_begin"], errors="coerce")
    if "period_end" in df.columns:
        df["period_end"] = pd.to_datetime(df["period_end"], errors="coerce")
    else:
        df["period_end"] = pd.NaT
    for col in monitor.NUMERIC_HOUSING_COLUMNS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            df[col] = math.nan
    return df.dropna(subset=["period_begin"]).sort_values("period_begin").reset_index(drop=True)


def _df_from_mortgage_rows(rows: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["rate"] = pd.to_numeric(df["rate"], errors="coerce")
    return df.dropna(subset=["date", "rate"]).sort_values("date").reset_index(drop=True)


def _weighted_avg(values: pd.Series, weights: pd.Series) -> float:
    valid_mask = values.notna()
    if not valid_mask.any():
        return math.nan
    vals = values[valid_mask]
    w = weights[valid_mask].fillna(0.0)
    w_sum = float(w.sum())
    if w_sum > 0:
        return float((vals * w).sum() / w_sum)
    return float(vals.mean())


def aggregate_zip_dataframes(zip_dfs: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Aggregate multiple ZIP DataFrames into a single district-level time series."""
    if not zip_dfs:
        raise ValueError("Cannot aggregate empty ZIP DataFrame mapping.")

    frames = []
    for zc, z_df in zip_dfs.items():
        if z_df is None or z_df.empty:
            continue
        copy = z_df.copy()
        copy["_zip"] = zc
        frames.append(copy)

    if not frames:
        raise ValueError("No non-empty ZIP DataFrames available to aggregate.")

    combined = pd.concat(frames, ignore_index=True)
    combined["period_begin"] = pd.to_datetime(combined["period_begin"], errors="coerce")
    if "period_end" in combined.columns:
        combined["period_end"] = pd.to_datetime(combined["period_end"], errors="coerce")
    combined = combined.dropna(subset=["period_begin"])

    for col in monitor.NUMERIC_HOUSING_COLUMNS:
        if col in combined.columns:
            combined[col] = pd.to_numeric(combined[col], errors="coerce")
        else:
            combined[col] = math.nan

    records: list[dict[str, Any]] = []
    for pb, group in combined.groupby("period_begin", sort=True):
        pe = (
            group["period_end"].dropna().max()
            if "period_end" in group.columns and group["period_end"].notna().any()
            else pd.NaT
        )
        lu = (
            str(group["last_updated"].dropna().iloc[-1])
            if "last_updated" in group.columns and group["last_updated"].notna().any()
            else None
        )
        weights = group["homes_sold"].where(
            group["homes_sold"].fillna(0) > 0,
            group["active_listings"],
        )
        rec: dict[str, Any] = {
            "period_begin": pb,
            "period_end": pe,
            "last_updated": lu,
            "months_of_supply": _weighted_avg(group["months_of_supply"], weights),
            "median_dom": _weighted_avg(group["median_dom"], weights),
            "median_sale_price": _weighted_avg(group["median_sale_price"], weights),
            "pending_sales": float(group["pending_sales"].sum(min_count=1)),
            "inventory": float(group["inventory"].sum(min_count=1)),
            "active_listings": float(group["active_listings"].sum(min_count=1)),
            "homes_sold": float(group["homes_sold"].sum(min_count=1)),
        }
        records.append(rec)

    return pd.DataFrame(records).sort_values("period_begin").reset_index(drop=True)


def _build_dashboard_response(
    *,
    region_label: str,
    housing_df: pd.DataFrame,
    mortgage_df: pd.DataFrame,
    zip_dfs: Optional[dict[str, pd.DataFrame]] = None,
    zip_labels: Optional[dict[str, str]] = None,
    query_meta: dict[str, Any],
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> dict[str, Any]:
    housing_summary = monitor.compute_housing_metrics(housing_df, mortgage_df=mortgage_df)
    mortgage_summary = monitor.compute_mortgage_metrics(mortgage_df)
    decision = monitor.evaluate_alerts(housing_summary, mortgage_summary, thresholds)

    zip_codes_payload: dict[str, Any] = {}
    if zip_dfs:
        for zc in sorted(zip_dfs.keys()):
            z_df = zip_dfs[zc]
            if z_df.empty:
                continue
            z_summary = monitor.compute_housing_metrics(z_df, mortgage_df=mortgage_df)
            z_metrics = z_summary["metrics"]
            z_decision = monitor.evaluate_alerts(z_summary, mortgage_summary, thresholds)
            z_label = (zip_labels or {}).get(zc, f"ZIP {zc}")
            zip_codes_payload[zc] = {
                "code": zc,
                "label": z_label,
                "name": f"{zc} ({z_label})" if z_label != f"ZIP {zc}" else f"ZIP {zc}",
                "status": monitor._decision_to_dict(z_decision),
                "latest": {
                    "housing_period": z_summary["period_begin"],
                    "housing_period_end": z_summary.get("period_end"),
                    "housing_source_updated": z_summary.get("source_last_updated"),
                    "kpis": {
                        "months_of_supply": monitor._kpi_dict(
                            z_metrics["months_of_supply"],
                            value_decimals=1,
                            diff_decimals=1,
                        ),
                        "pending_sales": monitor._kpi_dict(z_metrics["pending_sales"]),
                        "median_dom": monitor._kpi_dict(z_metrics["median_dom"]),
                        "inventory": monitor._kpi_dict(z_metrics["inventory"]),
                        "active_listings": monitor._kpi_dict(z_metrics["active_listings"]),
                        "median_sale_price": monitor._kpi_dict(
                            z_metrics["median_sale_price"]
                        ),
                        "homes_sold": monitor._kpi_dict(z_metrics["homes_sold"]),
                        "pending_to_active_ratio": monitor._build_absorption_kpi_dict(
                            z_summary
                        ),
                        "break_even_years": monitor._build_break_even_kpi_dict(z_summary),
                    },
                },
                "housing_history": _housing_rows_from_df(z_df, mortgage_df=mortgage_df),
            }

    metrics = housing_summary["metrics"]
    rate_cmp = mortgage_summary["rate"]

    return {
        "schema_version": 2,
        "region": region_label,
        "property_type": config.TARGET_PROPERTY_TYPE,
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "thresholds": {
            "months_of_supply_below": float(thresholds.months_of_supply_below),
            "median_dom_below": float(thresholds.median_dom_below),
            "mortgage_30y_below": float(thresholds.mortgage_30y_below),
            "break_even_years_below": float(thresholds.break_even_years_below),
            "pending_to_active_above": float(thresholds.pending_to_active_above),
        },
        "status": monitor._decision_to_dict(decision),
        "latest": {
            "housing_period": housing_summary["period_begin"],
            "housing_period_end": housing_summary.get("period_end"),
            "housing_source_updated": housing_summary.get("source_last_updated"),
            "mortgage_date": mortgage_summary["date"],
            "kpis": {
                "months_of_supply": monitor._kpi_dict(
                    metrics["months_of_supply"], value_decimals=1, diff_decimals=1
                ),
                "pending_sales": monitor._kpi_dict(metrics["pending_sales"]),
                "median_dom": monitor._kpi_dict(metrics["median_dom"]),
                "mortgage_30y": {
                    "value": monitor._round_opt(rate_cmp.latest, 2),
                    "wow_diff": monitor._round_opt(rate_cmp.mom_diff, 2),
                    "yoy_diff": monitor._round_opt(rate_cmp.yoy_diff, 2),
                    "prev_date": mortgage_summary.get("prev_date"),
                    "yoy_date": mortgage_summary.get("yoy_date"),
                },
                "inventory": monitor._kpi_dict(metrics["inventory"]),
                "active_listings": monitor._kpi_dict(metrics["active_listings"]),
                "median_sale_price": monitor._kpi_dict(metrics["median_sale_price"]),
                "homes_sold": monitor._kpi_dict(metrics["homes_sold"]),
                "pending_to_active_ratio": monitor._build_absorption_kpi_dict(
                    housing_summary
                ),
                "break_even_years": monitor._build_break_even_kpi_dict(housing_summary),
            },
        },
        "housing_history": _housing_rows_from_df(housing_df, mortgage_df=mortgage_df),
        "mortgage_history": _mortgage_rows_from_df(mortgage_df),
        "zip_codes": zip_codes_payload,
        "query_meta": query_meta,
    }


def get_mortgage_df(
    cache: cache_mod.MarketCache,
    session: Optional[requests.Session] = None,
    *,
    refresh: bool = False,
) -> pd.DataFrame:
    if not refresh:
        cached = cache.get("fred", "MORTGAGE30US", config.CACHE_TTL_FRED_SECONDS)
        if isinstance(cached, list) and cached:
            return _df_from_mortgage_rows(cached)

    df = monitor.fetch_mortgage_rate(session=session)
    cache.set("fred", "MORTGAGE30US", _mortgage_rows_from_df(df), label="FRED MORTGAGE30US")
    return df


def get_county_dashboard(
    county_name: str,
    *,
    cache: cache_mod.MarketCache,
    session: Optional[requests.Session] = None,
    refresh: bool = False,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> dict[str, Any]:
    clean_name = county_name.strip()
    cache_key = clean_name.lower()
    was_cached = False
    housing_df: Optional[pd.DataFrame] = None

    if not refresh:
        cached = cache.get("county", cache_key, config.CACHE_TTL_REDFIN_SECONDS)
        if isinstance(cached, list) and cached:
            housing_df = _df_from_housing_rows(cached)
            was_cached = True

    if housing_df is None:
        try:
            housing_df = monitor.fetch_williamson_data(region=clean_name, session=session)
        except RuntimeError as exc:
            if "No Redfin rows found" in str(exc):
                raise LookupError(f"County '{clean_name}' not found in Redfin data.") from exc
            raise
        cache.set(
            "county",
            cache_key,
            _housing_rows_from_df(housing_df),
            label=clean_name,
        )

    mortgage_df = get_mortgage_df(cache, session=session, refresh=refresh)
    return _build_dashboard_response(
        region_label=clean_name,
        housing_df=housing_df,
        mortgage_df=mortgage_df,
        thresholds=thresholds,
        query_meta={
            "kind": "county",
            "query": clean_name,
            "label": clean_name,
            "cached": was_cached,
            "window_note": "单月数据 (County 宏观)",
        },
    )


def get_zip_dashboard(
    zip_code: str,
    *,
    cache: cache_mod.MarketCache,
    session: Optional[requests.Session] = None,
    refresh: bool = False,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> dict[str, Any]:
    zc = str(zip_code).strip().zfill(5)
    was_cached = False
    housing_df: Optional[pd.DataFrame] = None

    if not refresh:
        cached = cache.get("zip", zc, config.CACHE_TTL_REDFIN_SECONDS)
        if isinstance(cached, list) and cached:
            housing_df = _df_from_housing_rows(cached)
            was_cached = True

    if housing_df is None:
        try:
            fetched = monitor.fetch_zip_data(
                target_zips={zc: f"ZIP {zc}"},
                session=session,
            )
        except RuntimeError as exc:
            if "No Redfin rows found" in str(exc):
                raise LookupError(f"ZIP code '{zc}' not found in Redfin data.") from exc
            raise
        if zc not in fetched or fetched[zc].empty:
            raise LookupError(f"ZIP code '{zc}' not found in Redfin data.")
        housing_df = fetched[zc]
        cache.set("zip", zc, _housing_rows_from_df(housing_df), label=f"ZIP {zc}")

    mortgage_df = get_mortgage_df(cache, session=session, refresh=refresh)
    return _build_dashboard_response(
        region_label=f"ZIP {zc}",
        housing_df=housing_df,
        mortgage_df=mortgage_df,
        zip_dfs={zc: housing_df},
        zip_labels={zc: config.TARGET_ZIPS.get(zc, f"ZIP {zc}")},
        thresholds=thresholds,
        query_meta={
            "kind": "zip",
            "query": zc,
            "label": f"ZIP {zc}",
            "zips": [zc],
            "cached": was_cached,
            "window_note": "3 个月滚动窗口 (ZIP 细粒度)",
        },
    )


def get_school_district_dashboard(
    query: str,
    *,
    geoid: Optional[str] = None,
    layer_id: Optional[int] = None,
    state_hint: Optional[str] = None,
    cache: cache_mod.MarketCache,
    session: Optional[requests.Session] = None,
    refresh: bool = False,
    thresholds: config.AlertThresholds = config.THRESHOLDS,
) -> dict[str, Any]:
    target_geoid = geoid
    target_layer = layer_id if layer_id is not None else 0

    if not target_geoid:
        matches = geo_resolver.search_school_districts(
            query, state_hint=state_hint, limit=5, session=session
        )
        if not matches:
            raise LookupError(f"No U.S. school district matched '{query}'.")
        top = matches[0]
        target_geoid = top["geoid"]
        target_layer = top["layer_id"]

    geo_key = f"{target_layer}:{target_geoid}"
    district_info = (
        None if refresh else cache.get("geo_district", geo_key, config.CACHE_TTL_GEO_SECONDS)
    )
    if not isinstance(district_info, dict) or not district_info.get("zips"):
        district_info = geo_resolver.resolve_school_district_zips(
            target_geoid, layer_id=target_layer, session=session
        )
        cache.set(
            "geo_district",
            geo_key,
            district_info,
            label=district_info["label"],
        )

    district_zips: list[str] = list(district_info["zips"])
    district_label: str = district_info["label"]

    zip_dfs: dict[str, pd.DataFrame] = {}
    missing_zips: list[str] = []
    for zc in district_zips:
        if not refresh:
            cached = cache.get("zip", zc, config.CACHE_TTL_REDFIN_SECONDS)
            if isinstance(cached, list) and cached:
                zip_dfs[zc] = _df_from_housing_rows(cached)
                continue
        missing_zips.append(zc)

    all_cached = len(missing_zips) == 0
    if missing_zips:
        try:
            fetched = monitor.fetch_zip_data(
                target_zips={z: district_label for z in missing_zips},
                session=session,
            )
            for zc, z_df in fetched.items():
                if not z_df.empty:
                    zip_dfs[zc] = z_df
                    z_label = config.TARGET_ZIPS.get(zc, f"ZIP {zc}")
                    cache.set("zip", zc, _housing_rows_from_df(z_df), label=z_label)
        except RuntimeError as exc:
            if not zip_dfs:
                raise LookupError(
                    f"No Redfin housing data found for ZIPs in '{district_label}'."
                ) from exc
            logger.warning("Partial ZIP fetch failure for %s: %s", district_label, exc)

    if not zip_dfs:
        raise LookupError(
            f"No Redfin Single Family data available for '{district_label}' "
            f"(ZIPs checked: {', '.join(district_zips)})."
        )

    agg_df = aggregate_zip_dataframes(zip_dfs)
    mortgage_df = get_mortgage_df(cache, session=session, refresh=refresh)

    available_zips = sorted(zip_dfs.keys())
    unavailable_zips = [z for z in district_zips if z not in zip_dfs]
    zip_labels = {
        zc: config.TARGET_ZIPS.get(zc, f"ZIP {zc}") for zc in available_zips
    }

    # Record in recent searches cache
    cache.set(
        "school_district",
        geo_key,
        {
            "geoid": target_geoid,
            "layer_id": target_layer,
            "label": district_label,
            "zips": district_zips,
        },
        label=district_label,
    )

    return _build_dashboard_response(
        region_label=district_label,
        housing_df=agg_df,
        mortgage_df=mortgage_df,
        zip_dfs=zip_dfs,
        zip_labels=zip_labels,
        thresholds=thresholds,
        query_meta={
            "kind": "school_district",
            "query": district_label,
            "label": district_label,
            "geoid": target_geoid,
            "layer_id": target_layer,
            "zips": available_zips,
            "missing_zips": unavailable_zips,
            "cached": all_cached,
            "window_note": f"学区聚合 ({len(available_zips)} 个 ZIP · 3 个月滚动窗口)",
        },
    )


def query_market(
    raw_query: str,
    *,
    kind: str = "auto",
    geoid: Optional[str] = None,
    layer_id: Optional[int] = None,
    refresh: bool = False,
    cache: cache_mod.MarketCache,
    session: Optional[requests.Session] = None,
    thresholds: Optional[config.AlertThresholds] = None,
) -> dict[str, Any]:
    """Unified entry point to query any ZIP, county, or school district."""
    effective_thresholds = (
        thresholds if thresholds is not None else config.get_thresholds()
    )
    clean_kind = (kind or "auto").strip().lower()
    if clean_kind == "auto":
        if geoid:
            clean_kind = "school_district"
            state_hint = None
            target = raw_query
        else:
            classified = geo_resolver.classify_query(raw_query)
            clean_kind = classified["kind"]
            if clean_kind == "zip":
                target = classified["zip_code"]
                state_hint = None
            elif clean_kind == "county":
                target = classified["region"]
                state_hint = classified["state"]
            else:
                target = classified["query"]
                state_hint = classified["state_hint"]
    else:
        target = (raw_query or "").strip()
        state_hint = None

    if clean_kind == "zip":
        return get_zip_dashboard(
            target,
            cache=cache,
            session=session,
            refresh=refresh,
            thresholds=effective_thresholds,
        )
    if clean_kind == "county":
        return get_county_dashboard(
            target,
            cache=cache,
            session=session,
            refresh=refresh,
            thresholds=effective_thresholds,
        )
    if clean_kind == "school_district":
        return get_school_district_dashboard(
            target,
            geoid=geoid,
            layer_id=layer_id,
            state_hint=state_hint,
            cache=cache,
            session=session,
            refresh=refresh,
            thresholds=effective_thresholds,
        )
    raise ValueError(f"Unsupported query kind: {kind!r}")


def get_live_listings(
    zip_codes: list[str],
    *,
    criteria: config.ListingFilter,
    cache: cache_mod.MarketCache,
    refresh: bool = False,
    scrape_fn: Any = None,
) -> dict[str, Any]:
    """Fetch and cache spec-filtered active listings for one or more ZIP codes."""
    clean_zips = sorted({str(z).strip().zfill(5) for z in zip_codes if str(z).strip()})
    if not clean_zips:
        raise ValueError("At least one valid ZIP code is required for listing search.")

    if scrape_fn is None and not listings_mod.is_homeharvest_available():
        return {
            "available": False,
            "message": "Live listing search requires HomeHarvest (Python >= 3.11).",
            "criteria": {
                "property_types": list(criteria.property_types),
                "beds_min": criteria.beds_min,
                "sqft_min": criteria.sqft_min,
                "price_min": criteria.price_min,
                "price_max": criteria.price_max,
                "year_built_min": criteria.year_built_min,
                "new_listing_days": criteria.new_listing_days,
                "zips": clean_zips,
            },
            "summary": {"total_matching": 0, "new_count": 0, "price_drop_count": 0},
            "listings": [],
        }

    key_obj = {
        "zips": clean_zips,
        "beds_min": criteria.beds_min,
        "sqft_min": criteria.sqft_min,
        "price_min": criteria.price_min,
        "price_max": criteria.price_max,
        "year_built_min": criteria.year_built_min,
    }
    cache_key = hashlib.sha256(json.dumps(key_obj, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    if not refresh:
        cached = cache.get("listings", cache_key, config.CACHE_TTL_LISTINGS_SECONDS)
        if isinstance(cached, dict):
            return {**cached, "available": True, "cached": True}

    target_zip_map = {z: config.TARGET_ZIPS.get(z, "") for z in clean_zips}
    raw_df = listings_mod.fetch_raw_listings_for_zips(
        target_zips=target_zip_map,
        criteria=criteria,
        scrape_fn=scrape_fn,
    )
    filtered = listings_mod.normalize_and_filter_listings(
        raw_df, criteria=criteria, target_zips=target_zip_map
    )
    enriched, tracker = listings_mod.detect_new_and_price_drops(
        filtered, criteria=criteria
    )
    payload = listings_mod.build_listings_payload(enriched, tracker, criteria=criteria)
    payload["criteria"]["zips"] = clean_zips
    payload["available"] = True
    payload["cached"] = False
    cache.set("listings", cache_key, payload, label=",".join(clean_zips[:3]))
    return payload
