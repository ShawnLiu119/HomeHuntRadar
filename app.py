"""FastAPI web application for interactive nationwide housing market search.

Run locally with:
    python app.py
or:
    uvicorn app:app --reload
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import cache as cache_mod
import config
import geo_resolver
import listings as listings_mod
import market_service
import monitor

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

DOCS_DIR = Path(__file__).resolve().parent / "docs"

app = FastAPI(title="US Housing Market Monitor", version="1.0.0")
_cache = cache_mod.MarketCache(config.CACHE_DB_PATH)
_cache.seed_from_history_json(config.HISTORY_JSON_PATH)


class ThresholdsUpdate(BaseModel):
    months_of_supply_below: float = Field(..., gt=0, le=36)
    median_dom_below: float = Field(..., gt=0, le=365)
    mortgage_30y_below: float = Field(..., gt=0, le=20)
    break_even_years_below: float = Field(5.0, gt=0, le=30)
    pending_to_active_above: float = Field(30.0, gt=0, le=100)


def _get_active_thresholds() -> config.AlertThresholds:
    defaults = config.get_thresholds()
    saved = _cache.get("settings", "thresholds", ttl_seconds=None)
    if isinstance(saved, dict):
        try:
            return config.AlertThresholds(
                months_of_supply_below=float(saved["months_of_supply_below"]),
                median_dom_below=float(saved["median_dom_below"]),
                mortgage_30y_below=float(saved["mortgage_30y_below"]),
                break_even_years_below=float(
                    saved.get("break_even_years_below", defaults.break_even_years_below)
                ),
                pending_to_active_above=float(
                    saved.get("pending_to_active_above", defaults.pending_to_active_above)
                ),
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("Ignoring invalid saved thresholds in cache: %r", saved)
    return defaults


def _thresholds_response(t: config.AlertThresholds) -> dict[str, Any]:
    defaults = config.get_thresholds()
    return {
        "months_of_supply_below": t.months_of_supply_below,
        "median_dom_below": t.median_dom_below,
        "mortgage_30y_below": t.mortgage_30y_below,
        "break_even_years_below": t.break_even_years_below,
        "pending_to_active_above": t.pending_to_active_above,
        "defaults": {
            "months_of_supply_below": defaults.months_of_supply_below,
            "median_dom_below": defaults.median_dom_below,
            "mortgage_30y_below": defaults.mortgage_30y_below,
            "break_even_years_below": defaults.break_even_years_below,
            "pending_to_active_above": defaults.pending_to_active_above,
        },
    }


@app.get("/api/thresholds")
def api_get_thresholds() -> dict[str, Any]:
    return _thresholds_response(_get_active_thresholds())


@app.post("/api/thresholds")
def api_set_thresholds(payload: ThresholdsUpdate) -> dict[str, Any]:
    thresholds = config.AlertThresholds(
        months_of_supply_below=round(payload.months_of_supply_below, 2),
        median_dom_below=round(payload.median_dom_below, 1),
        mortgage_30y_below=round(payload.mortgage_30y_below, 2),
        break_even_years_below=round(payload.break_even_years_below, 1),
        pending_to_active_above=round(payload.pending_to_active_above, 1),
    )
    _cache.set(
        "settings",
        "thresholds",
        {
            "months_of_supply_below": thresholds.months_of_supply_below,
            "median_dom_below": thresholds.median_dom_below,
            "mortgage_30y_below": thresholds.mortgage_30y_below,
            "break_even_years_below": thresholds.break_even_years_below,
            "pending_to_active_above": thresholds.pending_to_active_above,
        },
        label="Alert Thresholds",
    )
    return _thresholds_response(thresholds)


@app.delete("/api/thresholds")
def api_reset_thresholds() -> dict[str, Any]:
    _cache.delete("settings", "thresholds")
    return _thresholds_response(config.get_thresholds())


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "mode": "live",
        "homeharvest_available": listings_mod.is_homeharvest_available(),
        "default_region": config.TARGET_REGION,
    }


@app.get("/api/recent")
def api_recent(limit: int = Query(10, ge=1, le=30)) -> dict[str, Any]:
    return {"items": _cache.list_recent(limit=limit)}


@app.get("/api/suggest")
def api_suggest(q: str = Query("", min_length=0, max_length=120)) -> dict[str, Any]:
    text = (q or "").strip()
    if not text:
        return {"suggestions": []}

    try:
        classified = geo_resolver.classify_query(text)
    except ValueError:
        return {"suggestions": []}

    if classified["kind"] == "zip":
        zc = classified["zip_code"]
        return {
            "suggestions": [
                {
                    "kind": "zip",
                    "query": zc,
                    "label": f"ZIP {zc}",
                    "district_type": "ZIP Code",
                }
            ]
        }

    if classified["kind"] == "county":
        region = classified["region"]
        return {
            "suggestions": [
                {
                    "kind": "county",
                    "query": region,
                    "label": region,
                    "district_type": "County",
                }
            ]
        }

    if len(classified["query"]) < 2:
        return {"suggestions": []}

    try:
        matches = geo_resolver.search_school_districts(
            classified["query"],
            state_hint=classified["state_hint"],
            limit=8,
        )
        return {"suggestions": matches}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Autocomplete failed for %r: %s", text, exc)
        return {"suggestions": []}


@app.get("/api/market")
def api_market(
    q: str = Query(..., min_length=1, max_length=150),
    kind: str = Query("auto"),
    geoid: Optional[str] = Query(None),
    layer_id: Optional[int] = Query(None),
    refresh: bool = Query(False),
    moi_below: Optional[float] = Query(None, gt=0, le=36),
    dom_below: Optional[float] = Query(None, gt=0, le=365),
    rate_below: Optional[float] = Query(None, gt=0, le=20),
    break_even_below: Optional[float] = Query(None, gt=0, le=30),
    absorption_above: Optional[float] = Query(None, gt=0, le=100),
) -> dict[str, Any]:
    base_thresholds = _get_active_thresholds()
    effective_thresholds = config.AlertThresholds(
        months_of_supply_below=(
            moi_below if moi_below is not None else base_thresholds.months_of_supply_below
        ),
        median_dom_below=(
            dom_below if dom_below is not None else base_thresholds.median_dom_below
        ),
        mortgage_30y_below=(
            rate_below if rate_below is not None else base_thresholds.mortgage_30y_below
        ),
        break_even_years_below=(
            break_even_below
            if break_even_below is not None
            else base_thresholds.break_even_years_below
        ),
        pending_to_active_above=(
            absorption_above
            if absorption_above is not None
            else base_thresholds.pending_to_active_above
        ),
    )
    session = monitor.create_http_session()
    try:
        return market_service.query_market(
            q,
            kind=kind,
            geoid=geoid,
            layer_id=layer_id,
            refresh=refresh,
            cache=_cache,
            session=session,
            thresholds=effective_thresholds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Market query failed for q=%r kind=%r", q, kind)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch housing data: {exc}",
        ) from exc
    finally:
        session.close()


@app.get("/api/listings")
def api_listings(
    zips: str = Query(..., min_length=5, max_length=500),
    beds_min: int = Query(3, ge=0, le=20),
    sqft_min: int = Query(2000, ge=0, le=50000),
    price_min: int = Query(480000, ge=0),
    price_max: int = Query(600000, ge=0),
    year_built_min: Optional[int] = Query(None, ge=1800, le=2035),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    zip_list = [z.strip() for z in zips.split(",") if z.strip()]
    if price_min > price_max:
        raise HTTPException(
            status_code=400, detail="price_min cannot be greater than price_max."
        )
    criteria = config.ListingFilter(
        beds_min=beds_min,
        sqft_min=sqft_min,
        price_min=price_min,
        price_max=price_max,
        year_built_min=year_built_min,
    )
    try:
        return market_service.get_live_listings(
            zip_list,
            criteria=criteria,
            cache=_cache,
            refresh=refresh,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Listing search failed for zips=%r", zip_list)
        raise HTTPException(
            status_code=502, detail=f"Failed to fetch live listings: {exc}"
        ) from exc


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(DOCS_DIR / "index.html")


if DOCS_DIR.exists():
    app.mount("/", StaticFiles(directory=str(DOCS_DIR), html=True), name="docs")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
