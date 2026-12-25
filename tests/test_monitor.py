"""Offline unit tests for monitor.py (Phase 1 MVP)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
import monitor


SAMPLE_REDFIN_CSV = """LAST UPDATED,PERIOD BEGIN,PERIOD END,REGION NAME,PROPERTY TYPE,IS SEASONALLY ADJUSTED,MONTHS OF SUPPLY,PENDING SALES,MEDIAN DAYS ON MARKET (DAYS),INVENTORY,ACTIVE LISTINGS,MEDIAN SALE PRICE NSA ($),HOMES SOLD,UNUSED_COL
2026-12-03,2025-11-01,2025-11-30,"Williamson County, TX",Single Family Residential,False,5.0,700,80,3500,4200,400000,600,x
2026-12-03,2026-10-01,2026-10-31,"Williamson County, TX",Single Family Residential,False,5.7,781,88,4150,5205,386500,750,x
2026-12-03,2026-11-01,2026-11-30,"Williamson County, TX",Single Family Residential,False,6.8,765,94,3981,4937,373791,585,x
2026-12-03,2026-11-01,2026-11-30,"Williamson County, TX",Single Family Residential,True,4.1,999,40,2000,2500,450000,900,x
2026-12-03,2026-11-01,2026-11-30,"Williamson County, TX",Condo/Co-op,False,3.0,50,30,100,120,250000,40,x
2026-12-03,2026-11-01,2026-11-30,"Travis County, TX",Single Family Residential,False,4.0,1000,50,5000,6000,500000,900,x
"""

SAMPLE_FRED_CSV = """observation_date,MORTGAGE30US
2024-01-04,6.62
2025-12-24,6.85
2026-12-10,.
2026-12-17,7.15
2026-12-24,7.21
"""


class TestMonitorPhase1(unittest.TestCase):
    def test_parse_redfin_stream_filters_region_property_and_sa(self) -> None:
        df = monitor.parse_redfin_stream(
            io.StringIO(SAMPLE_REDFIN_CSV),
            chunksize=2,
        )
        self.assertEqual(len(df), 3)
        self.assertEqual(df.iloc[-1]["period_begin"].strftime("%Y-%m-%d"), "2026-11-01")
        self.assertAlmostEqual(df.iloc[-1]["months_of_supply"], 6.8)
        self.assertAlmostEqual(df.iloc[-1]["median_dom"], 94.0)

    def test_parse_fred_csv_drops_dots_and_applies_window(self) -> None:
        df = monitor.parse_fred_csv(SAMPLE_FRED_CSV, history_months=24)
        # 2024-01-04 is outside 24 months from 2026-12-24, '.' row is dropped
        self.assertEqual(len(df), 3)
        self.assertAlmostEqual(df.iloc[-1]["rate"], 7.21)
        self.assertAlmostEqual(df.iloc[-2]["rate"], 7.15)

    def test_compute_metrics_and_green_decision(self) -> None:
        housing_df = monitor.parse_redfin_stream(io.StringIO(SAMPLE_REDFIN_CSV))
        mortgage_df = monitor.parse_fred_csv(SAMPLE_FRED_CSV)

        housing_summary = monitor.compute_housing_metrics(housing_df)
        mortgage_summary = monitor.compute_mortgage_metrics(mortgage_df)

        moi = housing_summary["metrics"]["months_of_supply"]
        self.assertAlmostEqual(moi.latest, 6.8)
        self.assertAlmostEqual(moi.mom_diff, 1.1)
        self.assertAlmostEqual(moi.yoy_diff, 1.8)

        rate = mortgage_summary["rate"]
        self.assertAlmostEqual(rate.latest, 7.21)
        self.assertAlmostEqual(rate.mom_diff, 0.06)
        self.assertAlmostEqual(rate.yoy_diff, 0.36)

        decision = monitor.evaluate_alerts(housing_summary, mortgage_summary)
        self.assertEqual(decision.overall_level, "green")
        self.assertEqual(len(decision.alerts), 0)

        subject, body = monitor.build_report(
            housing_summary, mortgage_summary, decision, housing_df
        )
        self.assertIn("🟢", subject)
        self.assertIn("Williamson County, TX", body)
        self.assertIn("6.8 个月", body)
        self.assertIn("7.21%", body)

    def test_decision_engine_triggers_red_and_yellow(self) -> None:
        housing_summary = {
            "period_begin": "2026-11-01",
            "period_end": "2026-11-30",
            "prev_period": "2026-10-01",
            "yoy_period": "2025-11-01",
            "source_last_updated": "2026-12-03",
            "metrics": {
                "months_of_supply": monitor.MetricComparison(4.2, 4.6, 5.1),
                "pending_sales": monitor.MetricComparison(950, 880, 800),
                "median_dom": monitor.MetricComparison(48, 56, 65),
                "inventory": monitor.MetricComparison(3100, 3300, 3800),
                "active_listings": monitor.MetricComparison(4000, 4200, 4600),
                "median_sale_price": monitor.MetricComparison(410000, 405000, 400000),
                "homes_sold": monitor.MetricComparison(720, 700, 680),
            },
        }
        mortgage_summary = {
            "date": "2026-12-24",
            "prev_date": "2026-12-17",
            "yoy_date": "2025-12-24",
            "rate": monitor.MetricComparison(5.85, 6.05, 6.85),
        }

        decision = monitor.evaluate_alerts(housing_summary, mortgage_summary)
        self.assertEqual(decision.overall_level, "red")
        codes = {a.code for a in decision.alerts}
        self.assertEqual(codes, {"MOI_TIGHTENING", "DOM_ACCELERATING", "RATE_INFLECTION"})

    def test_decision_engine_yellow_only(self) -> None:
        housing_summary = {
            "metrics": {
                "months_of_supply": monitor.MetricComparison(5.2, 5.1, 5.0),
                "median_dom": monitor.MetricComparison(52, 58, 60),
            }
        }
        mortgage_summary = {
            "rate": monitor.MetricComparison(6.50, 6.60, 6.90),
        }
        decision = monitor.evaluate_alerts(
            housing_summary, mortgage_summary, config.THRESHOLDS
        )
        self.assertEqual(decision.overall_level, "yellow")
        self.assertEqual([a.code for a in decision.alerts], ["DOM_ACCELERATING"])


class TestMonitorPhase2(unittest.TestCase):
    def _sample_inputs(self):
        housing_df = monitor.parse_redfin_stream(io.StringIO(SAMPLE_REDFIN_CSV))
        mortgage_df = monitor.parse_fred_csv(SAMPLE_FRED_CSV)
        housing_summary = monitor.compute_housing_metrics(housing_df)
        mortgage_summary = monitor.compute_mortgage_metrics(mortgage_df)
        decision = monitor.evaluate_alerts(housing_summary, mortgage_summary)
        return housing_df, mortgage_df, housing_summary, mortgage_summary, decision

    def test_save_history_json_cold_start_and_idempotency(self) -> None:
        h_df, m_df, h_sum, m_sum, dec = self._sample_inputs()
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "data" / "history.json"
            changed_first = monitor.save_history_json(
                h_df, m_df, h_sum, m_sum, dec, output_path=out_path
            )
            self.assertTrue(changed_first)
            self.assertTrue(out_path.exists())

            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn("NaN", raw_text)
            payload = json.loads(raw_text)

            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["region"], config.TARGET_REGION)
            self.assertEqual(payload["status"]["level"], "green")
            self.assertEqual(len(payload["housing_history"]), 3)
            self.assertEqual(len(payload["mortgage_history"]), 3)
            self.assertEqual(payload["zip_codes"], {})
            self.assertAlmostEqual(
                payload["latest"]["kpis"]["months_of_supply"]["value"], 6.8
            )
            self.assertAlmostEqual(
                payload["latest"]["kpis"]["mortgage_30y"]["value"], 7.21
            )

            first_ts = payload["last_updated"]
            changed_second = monitor.save_history_json(
                h_df, m_df, h_sum, m_sum, dec, output_path=out_path
            )
            self.assertFalse(changed_second)
            payload_after = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(payload_after["last_updated"], first_ts)

    def test_save_history_json_incremental_merge(self) -> None:
        h_df, m_df, h_sum, m_sum, dec = self._sample_inputs()
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "history.json"
            existing = {
                "schema_version": 1,
                "last_updated": "2026-11-01T00:00:00Z",
                "housing_history": [
                    {
                        "period_begin": "2024-01-01",
                        "period_end": "2024-01-31",
                        "months_of_supply": 3.8,
                        "pending_sales": 610,
                        "median_dom": 60,
                        "inventory": 2900,
                        "active_listings": 3400,
                        "median_sale_price": 405000,
                        "homes_sold": 510,
                    },
                    {
                        "period_begin": "2026-10-01",
                        "period_end": "2026-10-31",
                        "months_of_supply": 9.9,  # stale value to be overwritten
                        "pending_sales": 1,
                        "median_dom": 1,
                        "inventory": 1,
                        "active_listings": 1,
                        "median_sale_price": 1,
                        "homes_sold": 1,
                    },
                ],
                "mortgage_history": [
                    {"date": "2024-01-04", "rate": 6.62},
                    {"date": "2026-12-17", "rate": 9.99},  # stale value to be overwritten
                ],
            }
            out_path.write_text(json.dumps(existing), encoding="utf-8")

            changed = monitor.save_history_json(
                h_df, m_df, h_sum, m_sum, dec, output_path=out_path
            )
            self.assertTrue(changed)

            merged = json.loads(out_path.read_text(encoding="utf-8"))
            h_dates = [r["period_begin"] for r in merged["housing_history"]]
            self.assertEqual(
                h_dates, ["2024-01-01", "2025-11-01", "2026-10-01", "2026-11-01"]
            )
            oct_row = next(
                r for r in merged["housing_history"] if r["period_begin"] == "2026-10-01"
            )
            self.assertAlmostEqual(oct_row["months_of_supply"], 5.7)

            m_dates = [r["date"] for r in merged["mortgage_history"]]
            self.assertEqual(
                m_dates, ["2024-01-04", "2025-12-24", "2026-12-17", "2026-12-24"]
            )
            dec17_row = next(
                r for r in merged["mortgage_history"] if r["date"] == "2026-12-17"
            )
            self.assertAlmostEqual(dec17_row["rate"], 7.15)

    def test_get_dashboard_url_and_report_link(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"DASHBOARD_URL": "https://custom.example.com/housing", "GITHUB_REPOSITORY": "alice/repo"},
            clear=False,
        ):
            self.assertEqual(config.get_dashboard_url(), "https://custom.example.com/housing")

        with mock.patch.dict(
            os.environ,
            {"DASHBOARD_URL": "", "GITHUB_REPOSITORY": "alice/RealEstateTracking"},
            clear=False,
        ):
            self.assertEqual(
                config.get_dashboard_url(), "https://alice.github.io/RealEstateTracking/"
            )

        with mock.patch.dict(
            os.environ,
            {"DASHBOARD_URL": "", "GITHUB_REPOSITORY": "alice/alice.github.io"},
            clear=False,
        ):
            self.assertEqual(config.get_dashboard_url(), "https://alice.github.io/")

        h_df, _, h_sum, m_sum, dec = self._sample_inputs()
        _, body = monitor.build_report(
            h_sum,
            m_sum,
            dec,
            h_df,
            dashboard_url="https://alice.github.io/RealEstateTracking/",
        )
        self.assertIn(
            "在线趋势看板 (GitHub Pages): https://alice.github.io/RealEstateTracking/",
            body,
        )


SAMPLE_REDFIN_ZIP_CSV = """LAST UPDATED,PERIOD BEGIN,PERIOD END,REGION NAME,PROPERTY TYPE,IS SEASONALLY ADJUSTED,MONTHS OF SUPPLY,PENDING SALES,MEDIAN DAYS ON MARKET (DAYS),INVENTORY,ACTIVE LISTINGS,MEDIAN SALE PRICE NSA ($),HOMES SOLD
2026-12-03,2025-09-01,2025-11-30,78717,Single Family Residential,False,5.0,40,70,70,140,600000,45
2026-12-03,2026-09-01,2026-11-30,78717,Single Family Residential,False,5.4,38,75,75,153,584753,42
2026-12-03,2026-09-01,2026-11-30,78681.0,Single Family Residential,False,4.3,102,72,157,331,451613,111
2026-12-03,2026-09-01,2026-11-30,"Zip Code: 78613",Single Family Residential,False,3.5,162,74,185,401,458916,161
2026-12-03,2026-09-01,2026-11-30,78641,Single Family Residential,False,6.3,310,91,613,1056,439814,293
2026-12-03,2026-09-01,2026-11-30,78613,Single Family Residential,True,2.0,999,20,100,200,500000,900
2026-12-03,2026-09-01,2026-11-30,78613,Condo/Co-op,False,2.5,50,30,40,80,300000,45
2026-12-03,2026-09-01,2026-11-30,78701,Single Family Residential,False,7.0,20,80,50,90,900000,15
"""


class TestMonitorPhase3(unittest.TestCase):
    def test_parse_redfin_zip_stream_normalizes_and_filters(self) -> None:
        zip_dfs = monitor.parse_redfin_zip_stream(
            io.StringIO(SAMPLE_REDFIN_ZIP_CSV),
            chunksize=3,
        )
        self.assertEqual(list(zip_dfs.keys()), ["78717", "78681", "78613", "78641"])
        self.assertEqual(len(zip_dfs["78717"]), 2)
        self.assertAlmostEqual(zip_dfs["78613"].iloc[-1]["months_of_supply"], 3.5)
        self.assertAlmostEqual(zip_dfs["78681"].iloc[-1]["months_of_supply"], 4.3)
        self.assertAlmostEqual(zip_dfs["78641"].iloc[-1]["pending_sales"], 310.0)

    def test_save_history_json_zip_merge_idempotency_and_preservation(self) -> None:
        h_df = monitor.parse_redfin_stream(io.StringIO(SAMPLE_REDFIN_CSV))
        m_df = monitor.parse_fred_csv(SAMPLE_FRED_CSV)
        h_sum = monitor.compute_housing_metrics(h_df)
        m_sum = monitor.compute_mortgage_metrics(m_df)
        dec = monitor.evaluate_alerts(h_sum, m_sum)

        zip_dfs = monitor.parse_redfin_zip_stream(io.StringIO(SAMPLE_REDFIN_ZIP_CSV))
        zip_summaries = {z: monitor.compute_housing_metrics(df) for z, df in zip_dfs.items()}
        zip_decisions = {z: monitor.evaluate_alerts(s, m_sum) for z, s in zip_summaries.items()}

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "history.json"
            changed = monitor.save_history_json(
                h_df,
                m_df,
                h_sum,
                m_sum,
                dec,
                zip_dfs=zip_dfs,
                zip_summaries=zip_summaries,
                zip_decisions=zip_decisions,
                output_path=out_path,
            )
            self.assertTrue(changed)
            raw = out_path.read_text(encoding="utf-8")
            self.assertNotIn("NaN", raw)
            payload = json.loads(raw)
            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(
                list(payload["zip_codes"].keys()), ["78717", "78681", "78613", "78641"]
            )
            self.assertEqual(payload["zip_codes"]["78613"]["status"]["level"], "red")
            self.assertEqual(payload["zip_codes"]["78717"]["status"]["level"], "green")

            # Idempotent repeat run
            changed_again = monitor.save_history_json(
                h_df,
                m_df,
                h_sum,
                m_sum,
                dec,
                zip_dfs=zip_dfs,
                zip_summaries=zip_summaries,
                zip_decisions=zip_decisions,
                output_path=out_path,
            )
            self.assertFalse(changed_again)

            # Skipping ZIPs preserves existing zip_codes data
            changed_skip = monitor.save_history_json(
                h_df,
                m_df,
                h_sum,
                m_sum,
                dec,
                zip_dfs=None,
                zip_summaries=None,
                zip_decisions=None,
                output_path=out_path,
            )
            self.assertFalse(changed_skip)
            after_skip = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertIn("78613", after_skip["zip_codes"])

            # Incremental ZIP merge retains older history and overwrites stale revised months
            older_entry = json.loads(out_path.read_text(encoding="utf-8"))
            older_entry["zip_codes"]["78717"]["housing_history"].insert(
                0,
                {
                    "period_begin": "2024-06-01",
                    "period_end": "2024-08-31",
                    "months_of_supply": 4.9,
                    "pending_sales": 30,
                    "median_dom": 62,
                    "inventory": 60,
                    "active_listings": 120,
                    "median_sale_price": 590000,
                    "homes_sold": 35,
                },
            )
            older_entry["zip_codes"]["78717"]["housing_history"][-1]["months_of_supply"] = 9.9
            out_path.write_text(json.dumps(older_entry), encoding="utf-8")
            changed_merge = monitor.save_history_json(
                h_df,
                m_df,
                h_sum,
                m_sum,
                dec,
                zip_dfs=zip_dfs,
                zip_summaries=zip_summaries,
                zip_decisions=zip_decisions,
                output_path=out_path,
            )
            self.assertTrue(changed_merge)
            merged = json.loads(out_path.read_text(encoding="utf-8"))
            z78717_rows = merged["zip_codes"]["78717"]["housing_history"]
            self.assertEqual(
                [r["period_begin"] for r in z78717_rows],
                ["2024-06-01", "2025-09-01", "2026-09-01"],
            )
            self.assertAlmostEqual(z78717_rows[-1]["months_of_supply"], 5.4)

    def test_build_report_includes_zip_comparison_and_local_alerts(self) -> None:
        h_df = monitor.parse_redfin_stream(io.StringIO(SAMPLE_REDFIN_CSV))
        m_df = monitor.parse_fred_csv(SAMPLE_FRED_CSV)
        h_sum = monitor.compute_housing_metrics(h_df)
        m_sum = monitor.compute_mortgage_metrics(m_df)
        dec = monitor.evaluate_alerts(h_sum, m_sum)

        zip_dfs = monitor.parse_redfin_zip_stream(io.StringIO(SAMPLE_REDFIN_ZIP_CSV))
        zip_summaries = {z: monitor.compute_housing_metrics(df) for z, df in zip_dfs.items()}
        zip_decisions = {z: monitor.evaluate_alerts(s, m_sum) for z, s in zip_summaries.items()}

        _, body = monitor.build_report(
            h_sum,
            m_sum,
            dec,
            h_df,
            zip_summaries=zip_summaries,
            zip_decisions=zip_decisions,
        )
        self.assertIn("【五、核心 10 分学区 ZIP 横向对比】", body)
        self.assertIn("78613", body)
        self.assertIn("Cedar Park", body)
        self.assertIn("学区预警提示:", body)
        self.assertIn(
            "MOI = 3.5 个月", body.replace("待售库存月数 (MOI)", "MOI")
        )


class TestDerivedMetrics(unittest.TestCase):
    def test_pending_to_active_ratio_and_fallback(self) -> None:
        self.assertAlmostEqual(
            monitor.calculate_pending_to_active_ratio(765, 4937, 3981), 15.5
        )
        # Fallback to inventory when active_listings is missing/zero
        self.assertAlmostEqual(
            monitor.calculate_pending_to_active_ratio(500, None, 2000), 25.0
        )
        self.assertIsNone(monitor.calculate_pending_to_active_ratio(None, 2000, 1500))
        self.assertIsNone(monitor.calculate_pending_to_active_ratio(500, 0, 0))

    def test_break_even_monotonicity_and_none_case(self) -> None:
        high_rate = monitor.calculate_break_even_metrics(
            373791, 7.21, baseline_price=410000
        )
        low_rate = monitor.calculate_break_even_metrics(
            373791, 5.75, baseline_price=410000
        )
        self.assertIsNotNone(high_rate["break_even_years"])
        self.assertIsNotNone(low_rate["break_even_years"])
        self.assertLess(low_rate["break_even_years"], high_rate["break_even_years"])

        # Lower purchase price relative to same baseline rent -> shorter break-even
        cheaper = monitor.calculate_break_even_metrics(
            350000, 6.50, baseline_price=410000
        )
        pricier = monitor.calculate_break_even_metrics(
            420000, 6.50, baseline_price=410000
        )
        self.assertLess(cheaper["break_even_years"], pricier["break_even_years"])

        # Extreme rate -> does not break even within 30 years
        extreme = monitor.calculate_break_even_metrics(
            500000, 12.0, baseline_price=500000
        )
        self.assertIsNone(extreme["break_even_years"])

    def test_alerts_and_report_include_new_metrics(self) -> None:
        housing_df = monitor.parse_redfin_stream(io.StringIO(SAMPLE_REDFIN_CSV))
        mortgage_df = monitor.parse_fred_csv(SAMPLE_FRED_CSV)
        h_sum = monitor.compute_housing_metrics(housing_df, mortgage_df=mortgage_df)
        m_sum = monitor.compute_mortgage_metrics(mortgage_df)

        self.assertIn("pending_to_active_ratio", h_sum["metrics"])
        self.assertIn("break_even_years", h_sum["metrics"])

        # Custom thresholds that trigger both new rules
        custom = config.AlertThresholds(
            months_of_supply_below=4.5,
            median_dom_below=55.0,
            mortgage_30y_below=6.0,
            break_even_years_below=15.0,
            pending_to_active_above=10.0,
        )
        dec = monitor.evaluate_alerts(h_sum, m_sum, thresholds=custom)
        codes = {a.code for a in dec.alerts}
        self.assertIn("BREAK_EVEN_READY", codes)
        self.assertIn("ABSORPTION_SURGE", codes)
        self.assertEqual(dec.overall_level, "red")

        _, body = monitor.build_report(h_sum, m_sum, dec, housing_df, thresholds=custom)
        self.assertIn("动态盈亏平衡年限 (Break-Even Years)", body)
        self.assertIn("买房需要住满", body)
        self.assertIn("市场吸收速度 (Pending-to-Active Ratio)", body)


if __name__ == "__main__":
    unittest.main()
