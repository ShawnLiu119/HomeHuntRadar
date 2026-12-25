"""Offline unit tests for Phase 4 (HomeHarvest listing tracker & webhooks)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

import config
import listings
import monitor
import notifiers


def _sample_raw_listings_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "mls_id": "MLS-1001",
                "full_street_address": "101 Oak & Pine Dr",
                "city": "Austin",
                "zip_code": 78717,
                "style": "SINGLE_FAMILY",
                "list_price": 549000,
                "original_list_price": 569000,
                "beds": 4,
                "full_baths": 2,
                "half_baths": 1,
                "sqft": 2450,
                "year_built": 2016,
                "days_on_mls": 18,
                "list_date": "2026-12-06",
                "property_url": "https://example.com/101",
            },
            {
                "mls_id": "MLS-1002",
                "full_street_address": "202 Cedar Ln",
                "city": "Cedar Park",
                "zip_code": "78613.0",
                "style": "Single Family Residential",
                "list_price": 525000,
                "original_list_price": None,
                "beds": 3,
                "full_baths": 2,
                "half_baths": 0,
                "sqft": 2100,
                "year_built": 2009,
                "days_on_mls": 3,
                "list_date": "2026-12-21",
                "property_url": "https://example.com/202",
            },
            # Excluded: condo
            {
                "mls_id": "MLS-CONDO",
                "full_street_address": "303 Condo Way",
                "city": "Austin",
                "zip_code": "78717",
                "style": "CONDO",
                "list_price": 510000,
                "beds": 3,
                "full_baths": 2,
                "sqft": 2100,
                "year_built": 2020,
                "days_on_mls": 2,
            },
            # Excluded: too small
            {
                "mls_id": "MLS-SMALL",
                "full_street_address": "404 Tiny Ct",
                "city": "Round Rock",
                "zip_code": "78681",
                "style": "SINGLE_FAMILY",
                "list_price": 500000,
                "beds": 3,
                "full_baths": 2,
                "sqft": 1800,
                "year_built": 2018,
                "days_on_mls": 2,
            },
            # Excluded: out of price range
            {
                "mls_id": "MLS-HIGH",
                "full_street_address": "505 Mansion Blvd",
                "city": "Austin",
                "zip_code": "78717",
                "style": "SINGLE_FAMILY",
                "list_price": 725000,
                "beds": 5,
                "full_baths": 4,
                "sqft": 3500,
                "year_built": 2022,
                "days_on_mls": 5,
            },
            # Excluded: non-target ZIP
            {
                "mls_id": "MLS-ZIP",
                "full_street_address": "606 Far Rd",
                "city": "Austin",
                "zip_code": "78701",
                "style": "SINGLE_FAMILY",
                "list_price": 550000,
                "beds": 4,
                "full_baths": 3,
                "sqft": 2400,
                "year_built": 2015,
                "days_on_mls": 5,
            },
            # Duplicate of MLS-1001
            {
                "mls_id": "MLS-1001",
                "full_street_address": "101 Oak & Pine Dr",
                "city": "Austin",
                "zip_code": "78717",
                "style": "SINGLE_FAMILY",
                "list_price": 549000,
                "beds": 4,
                "full_baths": 2,
                "half_baths": 1,
                "sqft": 2450,
                "year_built": 2016,
                "days_on_mls": 18,
            },
        ]
    )


def _sample_summaries_and_decision():
    housing_summary = {
        "period_begin": "2026-11-01",
        "period_end": "2026-11-30",
        "prev_period": "2026-10-01",
        "yoy_period": "2025-11-01",
        "source_last_updated": "2026-12-03",
        "metrics": {
            "months_of_supply": monitor.MetricComparison(6.8, 5.7, 5.9),
            "pending_sales": monitor.MetricComparison(765, 781, 790),
            "median_dom": monitor.MetricComparison(94, 88, 92),
            "inventory": monitor.MetricComparison(3981, 4150, 4066),
            "active_listings": monitor.MetricComparison(4937, 5205, 5057),
            "median_sale_price": monitor.MetricComparison(373791, 386500, 415000),
            "homes_sold": monitor.MetricComparison(585, 750, 690),
        },
    }
    mortgage_summary = {
        "date": "2026-12-24",
        "prev_date": "2026-12-17",
        "yoy_date": "2025-12-24",
        "rate": monitor.MetricComparison(7.21, 7.15, 6.18),
    }
    decision = monitor.evaluate_alerts(housing_summary, mortgage_summary)
    return housing_summary, mortgage_summary, decision


class TestListingsPhase4(unittest.TestCase):
    def test_normalize_and_filter_listings_enforces_specs(self) -> None:
        df = _sample_raw_listings_df()
        items = listings.normalize_and_filter_listings(df)
        self.assertEqual([x["listing_id"] for x in items], ["MLS-1001", "MLS-1002"])
        self.assertAlmostEqual(items[0]["baths"], 2.5)
        self.assertEqual(items[0]["price_per_sqft"], round(549000 / 2450))
        self.assertEqual(items[1]["zip_code"], "78613")

        # Year built filter
        strict = config.ListingFilter(year_built_min=2015)
        items_strict = listings.normalize_and_filter_listings(df, criteria=strict)
        self.assertEqual([x["listing_id"] for x in items_strict], ["MLS-1001"])

    def test_detect_new_and_price_drops_cold_start_and_tracker(self) -> None:
        items = listings.normalize_and_filter_listings(_sample_raw_listings_df())
        enriched, tracker = listings.detect_new_and_price_drops(
            items, existing_data=None, today=date(2026, 12, 24)
        )
        # MLS-1001 has original_list_price > list_price -> sorted first as price drop
        self.assertEqual(enriched[0]["listing_id"], "MLS-1001")
        self.assertTrue(enriched[0]["is_price_drop"])
        self.assertEqual(enriched[0]["price_drop_amount"], 20000)
        self.assertFalse(enriched[0]["is_new"])

        # MLS-1002 has DOM 3 -> marked new
        self.assertEqual(enriched[1]["listing_id"], "MLS-1002")
        self.assertTrue(enriched[1]["is_new"])

        # Subsequent week: MLS-1002 drops from 525k to 505k, MLS-1003 appears unseen
        next_items = [
            {
                **items[1],
                "list_price": 505000,
                "original_list_price": None,
                "days_on_mls": 10,
                "list_date": "2026-12-14",
            },
            {
                **items[0],
                "listing_id": "MLS-1003",
                "address": "707 New Blvd",
                "original_list_price": None,
                "days_on_mls": 12,
                "list_date": "2026-12-12",
            },
        ]
        enriched2, tracker2 = listings.detect_new_and_price_drops(
            next_items,
            existing_data={"price_tracker": tracker},
            today=date(2026, 12, 31),
        )
        by_id = {x["listing_id"]: x for x in enriched2}
        self.assertTrue(by_id["MLS-1002"]["is_price_drop"])
        self.assertEqual(by_id["MLS-1002"]["previous_price"], 525000)
        self.assertEqual(by_id["MLS-1002"]["price_drop_amount"], 20000)
        self.assertTrue(by_id["MLS-1003"]["is_new"])
        self.assertEqual(tracker2["MLS-1002"]["initial_price"], 525000)

    def test_collect_and_save_listings_idempotent(self) -> None:
        raw_df = _sample_raw_listings_df()

        def fake_scrape(location, listing_type="for_sale", **kwargs):
            return raw_df[raw_df["zip_code"].astype(str).str.startswith(location)].copy()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "listings.json"
            payload = listings.collect_and_save_listings(
                output_path=out_path,
                scrape_fn=fake_scrape,
                today=date(2026, 12, 24),
            )
            self.assertTrue(out_path.exists())
            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn("NaN", raw_text)
            self.assertEqual(payload["summary"]["total_matching"], 2)
            self.assertEqual(payload["summary"]["new_count"], 1)
            self.assertEqual(payload["summary"]["price_drop_count"], 1)

            # Repeat save with identical data should return False (no churn)
            changed = listings.save_listings_json(
                payload["listings"], payload["price_tracker"], output_path=out_path
            )
            self.assertFalse(changed)


class TestNotifiersPhase4(unittest.TestCase):
    def _listings_payload(self):
        items = listings.normalize_and_filter_listings(_sample_raw_listings_df())
        enriched, tracker = listings.detect_new_and_price_drops(
            items, today=date(2026, 12, 24)
        )
        return listings.build_listings_payload(enriched, tracker)

    def test_payload_builders_and_telegram_escaping(self) -> None:
        h_sum, m_sum, dec = _sample_summaries_and_decision()
        lp = self._listings_payload()
        subject = "🟢 [买方占优] Test <Report> & Alert"
        url = "https://alice.github.io/RealEstateTracking/"

        discord = notifiers.build_discord_payload(
            subject, h_sum, m_sum, dec, listings_payload=lp, dashboard_url=url
        )
        self.assertEqual(discord["embeds"][0]["url"], url)
        self.assertTrue(any("精选新盘" in f["name"] for f in discord["embeds"][0]["fields"]))

        slack = notifiers.build_slack_payload(
            subject, h_sum, m_sum, dec, listings_payload=lp, dashboard_url=url
        )
        self.assertEqual(slack["text"], subject)
        self.assertTrue(len(slack["blocks"]) >= 3)

        tg = notifiers.build_telegram_payload(
            "123456", subject, h_sum, m_sum, dec, listings_payload=lp, dashboard_url=url
        )
        self.assertEqual(tg["chat_id"], "123456")
        self.assertEqual(tg["parse_mode"], "HTML")
        self.assertIn("&lt;Report&gt; &amp; Alert", tg["text"])
        self.assertIn("101 Oak &amp; Pine Dr", tg["text"])

    def test_dispatch_webhooks_dry_run_and_fault_isolation(self) -> None:
        h_sum, m_sum, dec = _sample_summaries_and_decision()
        env = {
            "DISCORD_WEBHOOK_URL": "https://discord.example/hook",
            "SLACK_WEBHOOK_URL": "https://slack.example/hook",
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "999",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            dry_res = notifiers.dispatch_webhooks(
                "Test", h_sum, m_sum, dec, dry_run=True
            )
            self.assertEqual(
                dry_res, {"discord": "dry_run", "slack": "dry_run", "telegram": "dry_run"}
            )

            mock_sess = mock.Mock()
            ok_resp = mock.Mock()
            ok_resp.raise_for_status.return_value = None

            def side_effect(url, json=None, timeout=None):
                if "slack.example" in url:
                    raise RuntimeError("slack down")
                return ok_resp

            mock_sess.post.side_effect = side_effect
            res = notifiers.dispatch_webhooks(
                "Test", h_sum, m_sum, dec, dry_run=False, session=mock_sess
            )
            self.assertEqual(res["discord"], "sent")
            self.assertTrue(res["slack"].startswith("error:"))
            self.assertEqual(res["telegram"], "sent")

    def test_build_report_includes_phase4_listings_section(self) -> None:
        h_sum, m_sum, dec = _sample_summaries_and_decision()
        h_df = pd.DataFrame(
            [
                {
                    "period_begin": pd.Timestamp("2026-11-01"),
                    "months_of_supply": 6.8,
                    "pending_sales": 765,
                    "median_dom": 94,
                    "inventory": 3981,
                    "median_sale_price": 373791,
                }
            ]
        )
        lp = self._listings_payload()
        _, body = monitor.build_report(h_sum, m_sum, dec, h_df, listings_payload=lp)
        self.assertIn("【六、精选学区新盘与降价房源】", body)
        self.assertIn("[降价 -$20,000]", body)
        self.assertIn("[新盘]", body)
        self.assertIn("101 Oak & Pine Dr", body)


if __name__ == "__main__":
    unittest.main()
