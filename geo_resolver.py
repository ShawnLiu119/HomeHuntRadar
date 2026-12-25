"""Nationwide query classifier and U.S. Census TIGERweb school district resolver.

Resolves arbitrary user queries into one of:
  - 5-digit ZIP code
  - County (e.g., "Travis County, TX")
  - School District (e.g., "Round Rock ISD", "Cupertino Union", "Palo Alto USD, CA")

Uses the free, keyless U.S. Census TIGERweb ArcGIS REST API to search school
districts nationwide and spatially intersect their boundary polygons against
2020 Census ZCTA5 (ZIP Code Tabulation Areas).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

import requests

import config

logger = logging.getLogger(__name__)

FIPS_TO_STATE: dict[str, str] = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA",
    "08": "CO", "09": "CT", "10": "DE", "11": "DC", "12": "FL",
    "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN",
    "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME",
    "24": "MD", "25": "MA", "26": "MI", "27": "MN", "28": "MS",
    "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH",
    "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI",
    "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT",
    "50": "VT", "51": "VA", "53": "WA", "54": "WV", "55": "WI",
    "56": "WY", "72": "PR",
}
STATE_TO_FIPS: dict[str, str] = {abbr: fips for fips, abbr in FIPS_TO_STATE.items()}

_ABBREV_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"\bCISD\b", "Consolidated Independent School District"),
    (r"\bUHSD\b", "Union High School District"),
    (r"\bISD\b", "Independent School District"),
    (r"\bUSD\b", "Unified School District"),
    (r"\bHSD\b", "High School District"),
    (r"\bESD\b", "Elementary School District"),
    (r"\bCSD\b", "Central School District"),
    (r"\bSD\b", "School District"),
)

_COUNTY_RE = re.compile(
    r"^(.+?\b(?:county|parish|borough|census area))\s*,?\s*([A-Za-z]{2})$",
    re.IGNORECASE,
)
_ZIP_RE = re.compile(r"^(?:zip(?:\s+code)?\s*:?\s*)?(\d{5})$", re.IGNORECASE)
_TRAILING_STATE_COMMA_RE = re.compile(r"^(.+?),\s*([A-Za-z]{2})$")
_TRAILING_STATE_SPACE_RE = re.compile(r"^(.+?)\s+([A-Za-z]{2})$")


def _title_case_county(name: str) -> str:
    parts = [p.capitalize() for p in name.strip().split()]
    return " ".join(parts)


def classify_query(raw_query: str) -> dict[str, Any]:
    """Classify a free-text search query into zip, county, or school_district."""
    text = (raw_query or "").strip()
    if not text:
        raise ValueError("Search query cannot be empty.")

    zip_match = _ZIP_RE.match(text)
    if zip_match:
        zc = zip_match.group(1)
        return {"kind": "zip", "zip_code": zc, "normalized": zc}

    county_match = _COUNTY_RE.match(text)
    if county_match:
        st = county_match.group(2).upper()
        if st in STATE_TO_FIPS:
            county_name = _title_case_county(county_match.group(1))
            region = f"{county_name}, {st}"
            return {
                "kind": "county",
                "region": region,
                "state": st,
                "normalized": region.lower(),
            }

    state_hint: Optional[str] = None
    base_query = text

    comma_state = _TRAILING_STATE_COMMA_RE.match(text)
    if comma_state and comma_state.group(2).upper() in STATE_TO_FIPS:
        base_query = comma_state.group(1).strip()
        state_hint = comma_state.group(2).upper()
    else:
        space_state = _TRAILING_STATE_SPACE_RE.match(text)
        if space_state:
            candidate_state = space_state.group(2).upper()
            prefix = space_state.group(1).strip()
            # Avoid treating trailing "SD" (school district) as South Dakota unless comma-separated
            if (
                candidate_state in STATE_TO_FIPS
                and candidate_state != "SD"
                and len(prefix) >= 3
            ):
                base_query = prefix
                state_hint = candidate_state

    return {
        "kind": "school_district",
        "query": base_query,
        "state_hint": state_hint,
        "normalized": f"{base_query.lower()}|{state_hint or ''}",
    }


def normalize_school_query(query: str) -> str:
    """Expand common school district abbreviations for Census TIGERweb matching."""
    expanded = (query or "").strip()
    for pattern, replacement in _ABBREV_REPLACEMENTS:
        expanded = re.sub(pattern, replacement, expanded, flags=re.IGNORECASE)
    return expanded


def _build_where_clause(expanded_query: str, state_hint: Optional[str] = None) -> str:
    tokens = re.findall(r"[A-Za-z0-9]+", expanded_query.upper())
    if not tokens:
        raise ValueError("School district query must contain alphanumeric characters.")
    # Deduplicate while preserving order to keep SQL clauses compact
    unique_tokens = list(dict.fromkeys(tokens))
    clauses = [f"UPPER(NAME) LIKE '%{tok}%'" for tok in unique_tokens]
    if state_hint and state_hint.upper() in STATE_TO_FIPS:
        fips = STATE_TO_FIPS[state_hint.upper()]
        clauses.append(f"STATE='{fips}'")
    return " AND ".join(clauses)


def _rank_match(name: str, raw_query: str) -> tuple[int, int, str]:
    n_low = name.lower()
    q_low = raw_query.strip().lower()
    if n_low == q_low:
        return (0, len(name), name)
    if n_low.startswith(q_low):
        return (1, len(name), name)
    q_first = q_low.split()[0] if q_low.split() else q_low
    if n_low.startswith(q_first):
        return (2, len(name), name)
    return (3, len(name), name)


def search_school_districts(
    query: str,
    *,
    state_hint: Optional[str] = None,
    limit: int = 8,
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    """Search U.S. school districts nationwide via Census TIGERweb."""
    expanded = normalize_school_query(query)
    where_clause = _build_where_clause(expanded, state_hint=state_hint)

    own_session = session is None
    sess = session or requests.Session()
    seen: set[str] = set()
    matches: list[dict[str, Any]] = []

    try:
        for layer_id, layer_label in config.TIGERWEB_SCHOOL_LAYERS:
            url = f"{config.TIGERWEB_SCHOOL_BASE}/{layer_id}/query"
            params = {
                "where": where_clause,
                "outFields": "NAME,BASENAME,STATE,GEOID",
                "returnGeometry": "false",
                "resultRecordCount": str(limit),
                "f": "json",
            }
            try:
                resp = sess.get(url, params=params, timeout=15)
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "TIGERweb school search failed on layer %s (%s): %s",
                    layer_id,
                    layer_label,
                    exc,
                )
                continue

            for feat in data.get("features") or []:
                attrs = feat.get("attributes") or {}
                geoid = str(attrs.get("GEOID") or "").strip()
                name = str(attrs.get("NAME") or attrs.get("BASENAME") or "").strip()
                if not geoid or not name:
                    continue
                if geoid in seen:
                    continue
                seen.add(geoid)

                state_fips = str(attrs.get("STATE") or "").strip().zfill(2)
                state_abbr = FIPS_TO_STATE.get(state_fips, state_fips)
                matches.append(
                    {
                        "kind": "school_district",
                        "geoid": geoid,
                        "layer_id": layer_id,
                        "district_type": layer_label,
                        "name": name,
                        "state": state_abbr,
                        "label": f"{name} ({state_abbr})" if state_abbr else name,
                    }
                )
    finally:
        if own_session:
            sess.close()

    matches.sort(key=lambda item: _rank_match(item["name"], query))
    return matches[:limit]


def resolve_school_district_zips(
    geoid: str,
    layer_id: int = 0,
    *,
    session: Optional[requests.Session] = None,
) -> dict[str, Any]:
    """Resolve a school district GEOID to its intersecting 5-digit ZCTA5 ZIP codes."""
    clean_geoid = str(geoid or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]+", clean_geoid):
        raise ValueError(f"Invalid school district GEOID: {geoid!r}")

    valid_layers = {lid for lid, _ in config.TIGERWEB_SCHOOL_LAYERS}
    if layer_id not in valid_layers:
        raise ValueError(f"Invalid TIGERweb school layer_id: {layer_id}")

    own_session = session is None
    sess = session or requests.Session()
    try:
        school_url = f"{config.TIGERWEB_SCHOOL_BASE}/{layer_id}/query"
        resp = sess.get(
            school_url,
            params={
                "where": f"GEOID='{clean_geoid}'",
                "outFields": "NAME,BASENAME,STATE,GEOID",
                "returnGeometry": "true",
                "geometryPrecision": "4",
                "maxAllowableOffset": "0.005",
                "outSR": "4326",
                "f": "json",
            },
            timeout=25,
        )
        resp.raise_for_status()
        data = resp.json()
        features = data.get("features") or []
        if not features:
            raise LookupError(f"School district not found for GEOID '{clean_geoid}'.")

        feat = features[0]
        attrs = feat.get("attributes") or {}
        geom = feat.get("geometry")
        if not geom:
            raise LookupError(
                f"School district boundary geometry unavailable for GEOID '{clean_geoid}'."
            )

        name = str(attrs.get("NAME") or attrs.get("BASENAME") or clean_geoid).strip()
        state_fips = str(attrs.get("STATE") or "").strip().zfill(2)
        state_abbr = FIPS_TO_STATE.get(state_fips, state_fips)

        # POST polygon geometry so large rural/suburban districts never exceed URL limits
        zcta_resp = sess.post(
            config.TIGERWEB_ZCTA_QUERY_URL,
            data={
                "geometry": json.dumps(geom),
                "geometryType": "esriGeometryPolygon",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
                "outFields": "ZCTA5,BASENAME",
                "returnGeometry": "false",
                "f": "json",
            },
            timeout=30,
        )
        zcta_resp.raise_for_status()
        zcta_data = zcta_resp.json()
        if "error" in zcta_data:
            raise RuntimeError(f"TIGERweb ZCTA query error: {zcta_data['error']}")

        zips_set: set[str] = set()
        for zf in zcta_data.get("features") or []:
            z_attrs = zf.get("attributes") or {}
            raw_zip = str(z_attrs.get("ZCTA5") or z_attrs.get("BASENAME") or "").strip()
            if re.fullmatch(r"\d{1,5}", raw_zip):
                zips_set.add(raw_zip.zfill(5))

        if not zips_set:
            raise LookupError(
                f"No ZIP codes (ZCTA5) found intersecting '{name}'."
            )

        return {
            "geoid": clean_geoid,
            "layer_id": layer_id,
            "name": name,
            "state": state_abbr,
            "label": f"{name} ({state_abbr})" if state_abbr else name,
            "zips": sorted(zips_set),
        }
    finally:
        if own_session:
            sess.close()
