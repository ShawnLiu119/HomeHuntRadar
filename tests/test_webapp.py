"""Offline unit tests for nationwide interactive search web app components."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import app as web_app
import cache as cache_mod
import config
import geo_resolver
import market_service


def _sample_zip_df(zip_code: str, moi: float, pending: float, dom: float, price: float, sold: float) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "period_begin": pd.Timestamp("2025-09-01"),
                "period_end": pd.Timestamp("2025-11-30"),
                "last_updated": "2026-12-03",
                "months_of_supply": moi + 0.5,
                "pending_sales": pending,
                "median_dom": dom + 5,
                "inventory": pending * 2,
                "active_listings": pending * 2.5,
                "median_sale_price": price + 10000,
                "homes_sold": sold,
            },
            {
                "period_begin": pd.Timestamp("2026-09-01"),
                "period_end": pd.Timestamp("2026-11-30"),
                "last_updated": "2026-12-03",
                "months_of_supply": moi,
                "pending_sales": pending,
                "median_dom": dom,
                "inventory": pending * 2,
                "active_listings": pending * 2.5,
                "median_sale_price": price,
                "homes_sold": sold,
            },
        ]
    )


def _sample_mortgage_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"date": pd.Timestamp("2025-12-24"), "rate": 6.85},
            {"date": pd.Timestamp("2026-12-17"), "rate": 7.15},
            {"date": pd.Timestamp("2026-12-24"), "rate": 7.21},
        ]
    )


class TestGeoResolver(unittest.TestCase):
    def test_classify_query_variants(self) -> None:
        self.assertEqual(
            geo_resolver.classify_query("78717"),
            {"kind": "zip", "zip_code": "78717", "normalized": "78717"},
        )
        self.assertEqual(
            geo_resolver.classify_query("ZIP 95014"),
            {"kind": "zip", "zip_code": "95014", "normalized": "95014"},
        )
        county = geo_resolver.classify_query("travis county, tx")
        self.assertEqual(county["kind"], "county")
        self.assertEqual(county["region"], "Travis County, TX")

        district = geo_resolver.classify_query("Round Rock ISD")
        self.assertEqual(district["kind"], "school_district")
        self.assertEqual(district["query"], "Round Rock ISD")
        self.assertIsNone(district["state_hint"])

        district_st = geo_resolver.classify_query("Cupertino Union, CA")
        self.assertEqual(district_st["kind"], "school_district")
        self.assertEqual(district_st["query"], "Cupertino Union")
        self.assertEqual(district_st["state_hint"], "CA")

        # Trailing "SD" should NOT be stripped as South Dakota when un-comma'd
        sd_check = geo_resolver.classify_query("Palo Alto SD")
        self.assertEqual(sd_check["query"], "Palo Alto SD")
        self.assertIsNone(sd_check["state_hint"])

    def test_normalize_school_query_abbreviations(self) -> None:
        self.assertEqual(
            geo_resolver.normalize_school_query("Round Rock ISD"),
            "Round Rock Independent School District",
        )
        self.assertEqual(
            geo_resolver.normalize_school_query("Eanes CISD"),
            "Eanes Consolidated Independent School District",
        )
        self.assertEqual(
            geo_resolver.normalize_school_query("Palo Alto USD"),
            "Palo Alto Unified School District",
        )

    def test_search_and_resolve_school_district_mocked(self) -> None:
        mock_sess = mock.Mock()
        search_resp = mock.Mock()
        search_resp.raise_for_status.return_value = None
        search_resp.json.return_value = {
            "features": [
                {
                    "attributes": {
                        "NAME": "Round Rock Independent School District",
                        "BASENAME": "Round Rock Independent School District",
                        "STATE": "48",
                        "GEOID": "4838080",
                    }
                }
            ]
        }
        mock_sess.get.return_value = search_resp
        matches = geo_resolver.search_school_districts("Round Rock ISD", session=mock_sess)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["state"], "TX")
        self.assertEqual(matches[0]["geoid"], "4838080")

        geom_resp = mock.Mock()
        geom_resp.raise_for_status.return_value = None
        geom_resp.json.return_value = {
            "features": [
                {
                    "attributes": {
                        "NAME": "Round Rock Independent School District",
                        "STATE": "48",
                        "GEOID": "4838080",
                    },
                    "geometry": {"rings": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
                }
            ]
        }
        zcta_resp = mock.Mock()
        zcta_resp.raise_for_status.return_value = None
        zcta_resp.json.return_value = {
            "features": [
                {"attributes": {"ZCTA5": "78717"}},
                {"attributes": {"ZCTA5": "78681"}},
                {"attributes": {"ZCTA5": "78717"}},
            ]
        }
        mock_sess.get.return_value = geom_resp
        mock_sess.post.return_value = zcta_resp

        resolved = geo_resolver.resolve_school_district_zips("4838080", layer_id=0, session=mock_sess)
        self.assertEqual(resolved["zips"], ["78681", "78717"])
        self.assertEqual(resolved["label"], "Round Rock Independent School District (TX)")


class TestMarketCache(unittest.TestCase):
    def test_cache_set_get_ttl_recent_and_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cache.sqlite"
            c = cache_mod.MarketCache(db_path)

            c.set("zip", "78717", [{"a": 1}], label="ZIP 78717")
            self.assertEqual(c.get("zip", "78717", ttl_seconds=60), [{"a": 1}])

            c.set("zip", "00001", [{"b": 2}], label="Old", updated_at=time.time() - 120)
            self.assertIsNone(c.get("zip", "00001", ttl_seconds=60))

            recent = c.list_recent(limit=5)
            self.assertEqual(recent[0]["key"], "78717")

            # Seed from a minimal history.json
            history_path = Path(tmpdir) / "history.json"
            history_path.write_text(
                json.dumps(
                    {
                        "region": "Williamson County, TX",
                        "housing_history": [{"period_begin": "2026-11-01", "months_of_supply": 6.8}],
                        "mortgage_history": [{"date": "2026-12-24", "rate": 7.21}],
                        "zip_codes": {
                            "78613": {
                                "name": "78613 (Cedar Park)",
                                "housing_history": [{"period_begin": "2026-09-01", "months_of_supply": 3.5}],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            seeded = c.seed_from_history_json(history_path)
            self.assertEqual(seeded, 3)
            self.assertIsNotNone(c.get("county", "williamson county, tx", ttl_seconds=60))
            self.assertIsNotNone(c.get("zip", "78613", ttl_seconds=60))


class TestMarketServiceAndApp(unittest.TestCase):
    def test_aggregate_zip_dataframes_sums_and_weights(self) -> None:
        df1 = _sample_zip_df("78717", moi=6.0, pending=40, dom=80, price=600000, sold=100)
        df2 = _sample_zip_df("78681", moi=4.0, pending=60, dom=60, price=400000, sold=100)
        agg = market_service.aggregate_zip_dataframes({"78717": df1, "78681": df2})
        latest = agg.iloc[-1]
        self.assertAlmostEqual(latest["pending_sales"], 100.0)
        self.assertAlmostEqual(latest["homes_sold"], 200.0)
        self.assertAlmostEqual(latest["months_of_supply"], 5.0)
        self.assertAlmostEqual(latest["median_dom"], 70.0)
        self.assertAlmostEqual(latest["median_sale_price"], 500000.0)

    def test_school_district_dashboard_caches_and_aggregates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            c = cache_mod.MarketCache(Path(tmpdir) / "cache.sqlite")
            c.set(
                "fred",
                "MORTGAGE30US",
                market_service._mortgage_rows_from_df(_sample_mortgage_df()),
            )

            with mock.patch.object(
                geo_resolver,
                "resolve_school_district_zips",
                return_value={
                    "geoid": "4838080",
                    "layer_id": 0,
                    "name": "Round Rock Independent School District",
                    "state": "TX",
                    "label": "Round Rock Independent School District (TX)",
                    "zips": ["78681", "78717"],
                },
            ), mock.patch.object(
                market_service.monitor,
                "fetch_zip_data",
                return_value={
                    "78681": _sample_zip_df("78681", 4.0, 100, 70, 450000, 100),
                    "78717": _sample_zip_df("78717", 6.0, 50, 80, 600000, 100),
                },
            ) as mock_fetch:
                res1 = market_service.get_school_district_dashboard(
                    "Round Rock ISD",
                    geoid="4838080",
                    layer_id=0,
                    cache=c,
                )
                self.assertFalse(res1["query_meta"]["cached"])
                self.assertEqual(mock_fetch.call_count, 1)
                self.assertEqual(sorted(res1["zip_codes"].keys()), ["78681", "78717"])
                self.assertAlmostEqual(res1["latest"]["kpis"]["pending_sales"]["value"], 150)

                # Second call should be a complete cache hit with 0 fetch calls
                res2 = market_service.get_school_district_dashboard(
                    "Round Rock ISD",
                    geoid="4838080",
                    layer_id=0,
                    cache=c,
                )
                self.assertTrue(res2["query_meta"]["cached"])
                self.assertEqual(mock_fetch.call_count, 1)

    def test_get_live_listings_unavailable_and_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            c = cache_mod.MarketCache(Path(tmpdir) / "cache.sqlite")
            criteria = config.ListingFilter()

            with mock.patch.object(
                market_service.listings_mod, "is_homeharvest_available", return_value=False
            ):
                unavail = market_service.get_live_listings(
                    ["78717"], criteria=criteria, cache=c
                )
                self.assertFalse(unavail["available"])
                self.assertEqual(unavail["listings"], [])

            def fake_scrape(location, **kwargs):
                return pd.DataFrame(
                    [
                        {
                            "mls_id": "M1",
                            "full_street_address": "10 Main St",
                            "zip_code": location,
                            "style": "SINGLE_FAMILY",
                            "list_price": 520000,
                            "beds": 4,
                            "full_baths": 3,
                            "sqft": 2400,
                            "year_built": 2018,
                            "days_on_mls": 2,
                        }
                    ]
                )

            avail = market_service.get_live_listings(
                ["78717"], criteria=criteria, cache=c, scrape_fn=fake_scrape
            )
            self.assertTrue(avail["available"])
            self.assertEqual(avail["summary"]["total_matching"], 1)

    def test_fastapi_endpoints_direct(self) -> None:
        health = web_app.api_health()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["mode"], "live")

        zip_sugg = web_app.api_suggest(q="78717")
        self.assertEqual(zip_sugg["suggestions"][0]["kind"], "zip")

        county_sugg = web_app.api_suggest(q="Travis County, TX")
        self.assertEqual(county_sugg["suggestions"][0]["kind"], "county")

    def test_custom_thresholds_config_api_and_re_evaluation(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "ALERT_MOI_BELOW": "6.0",
                "ALERT_DOM_BELOW": "80",
                "ALERT_RATE_BELOW": "7.5",
            },
            clear=False,
        ):
            t = config.get_thresholds()
            self.assertAlmostEqual(t.months_of_supply_below, 6.0)
            self.assertAlmostEqual(t.median_dom_below, 80.0)
            self.assertAlmostEqual(t.mortgage_30y_below, 7.5)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cache = cache_mod.MarketCache(Path(tmpdir) / "cache.sqlite")
            tmp_cache.set(
                "fred",
                "MORTGAGE30US",
                market_service._mortgage_rows_from_df(_sample_mortgage_df()),
            )
            tmp_cache.set(
                "zip",
                "78717",
                market_service._housing_rows_from_df(
                    _sample_zip_df("78717", moi=5.4, pending=38, dom=75, price=584753, sold=42)
                ),
            )
            res_green = market_service.query_market(
                "78717",
                cache=tmp_cache,
                thresholds=config.AlertThresholds(4.5, 55.0, 6.0, 5.0, 50.0),
            )
            self.assertEqual(res_green["status"]["level"], "green")

            res_yellow_abs = market_service.query_market(
                "78717",
                cache=tmp_cache,
                thresholds=config.AlertThresholds(4.5, 55.0, 6.0, 5.0, 30.0),
            )
            self.assertEqual(res_yellow_abs["status"]["level"], "yellow")

            res_red = market_service.query_market(
                "78717",
                cache=tmp_cache,
                thresholds=config.AlertThresholds(6.0, 55.0, 6.0, 5.0, 30.0),
            )
            self.assertEqual(res_red["status"]["level"], "red")

            # Test FastAPI threshold endpoints against isolated cache
            with mock.patch.object(web_app, "_cache", tmp_cache):
                got_default = web_app.api_get_thresholds()
                self.assertAlmostEqual(got_default["months_of_supply_below"], 4.5)

                saved = web_app.api_set_thresholds(
                    web_app.ThresholdsUpdate(
                        months_of_supply_below=5.8,
                        median_dom_below=70,
                        mortgage_30y_below=6.5,
                        break_even_years_below=4.8,
                        pending_to_active_above=25.0,
                    )
                )
                self.assertAlmostEqual(saved["months_of_supply_below"], 5.8)
                self.assertAlmostEqual(saved["break_even_years_below"], 4.8)
                self.assertAlmostEqual(saved["pending_to_active_above"], 25.0)
                self.assertAlmostEqual(
                    web_app.api_get_thresholds()["median_dom_below"], 70.0
                )

                reset = web_app.api_reset_thresholds()
                self.assertAlmostEqual(reset["months_of_supply_below"], 4.5)
                self.assertAlmostEqual(reset["break_even_years_below"], 5.0)
                self.assertAlmostEqual(reset["pending_to_active_above"], 30.0)

            self.assertIn("pending_to_active_ratio", res_green["latest"]["kpis"])
            self.assertIn("break_even_years", res_green["latest"]["kpis"])
            self.assertIn("pending_to_active_ratio", res_green["housing_history"][-1])


if __name__ == "__main__":
    unittest.main()
