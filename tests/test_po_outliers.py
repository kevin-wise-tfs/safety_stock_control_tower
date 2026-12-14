from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import refresh
from config import Settings


def po_lines(durations, item="A", branch="US02", source="EDW-Agile"):
    start = pd.Timestamp("2025-01-01")
    return pd.DataFrame({
        "SKU Source": source, "SKU Number": item, "Branch Code": branch,
        "PO Number": [f"PO-{i}" for i in range(len(durations))], "PO Line": "1",
        "order_date": start,
        "receipt_date": start + pd.to_timedelta(durations, unit="D"),
        "Lead Time Days": durations,
    })


def wo_lines(count):
    return pd.DataFrame({
        "SKU Source": ["EDW-Agile"] * count, "SKU Number": ["A"] * count,
        "Branch Code": ["US02"] * count, "WO Number": [str(i) for i in range(count)],
        "WO Start Date": [pd.Timestamp("2025-01-01")] * count,
        "WO End Date": [pd.Timestamp("2025-01-03")] * count,
        "Lead Time Days": [2] * count,
    })


def supply_profile(internal=False):
    return pd.DataFrame({
        "SKU Source": ["EDW-Agile"], "SKU Number": ["A"], "Branch Code": ["US02"],
        "Internal Supplier": [int(internal)], "Alternate Supplier ID": ["US03"],
        "Transit Avg Days": [3.0], "Transit StdDev Days": [1.0],
    })


class POOutlierTests(unittest.TestCase):
    def test_buffer_keeps_short_and_boundary_receipts(self):
        raw = po_lines([0] * 4 + [1] * 12 + [2] * 4 + [8, 9, 127])
        checked = refresh.check_po_lead_time_outliers(raw)
        self.assertTrue(checked["PO IQR Checked"].all())
        self.assertTrue(checked["PO IQR Q1 Days"].eq(1).all())
        self.assertTrue(checked["PO IQR Q3 Days"].eq(2).all())
        self.assertTrue(checked["PO IQR Upper Limit Days"].eq(8).all())
        self.assertEqual(checked.loc[checked["PO Lead Time Outlier"], "Lead Time Days"].tolist(), [9, 127])
        self.assertFalse(checked.loc[checked["Lead Time Days"].le(8), "PO Lead Time Outlier"].any())
        pd.testing.assert_frame_equal(checked[raw.columns], raw)
        pd.testing.assert_frame_equal(refresh.check_po_lead_time_outliers(checked), checked)

    def test_groups_are_separate_and_small_samples_are_not_filtered(self):
        raw = pd.concat([
            po_lines([5] * 19 + [127]),
            po_lines([100] * 20, branch="US03"),
            po_lines([5] * 19 + [127], item="B"),
            po_lines([5] * 18 + [127], source="Other"),
        ], ignore_index=True)
        checked = refresh.check_po_lead_time_outliers(raw)
        groups = {key: frame for key, frame in checked.groupby(refresh.LEAD_KEYS)}
        self.assertEqual(groups[("EDW-Agile", "A", "US02")]["PO Lead Time Outlier"].sum(), 1)
        self.assertFalse(groups[("EDW-Agile", "A", "US03")]["PO Lead Time Outlier"].any())
        self.assertEqual(groups[("EDW-Agile", "B", "US02")]["PO Lead Time Outlier"].sum(), 1)
        small = groups[("Other", "A", "US02")]
        self.assertFalse(small["PO IQR Checked"].any())
        self.assertFalse(small["PO Lead Time Outlier"].any())

    def test_wide_distribution_does_not_force_a_percentage_to_be_removed(self):
        checked = refresh.check_po_lead_time_outliers(po_lines([5] * 10 + [200] * 10))
        self.assertFalse(checked["PO Lead Time Outlier"].any())

    def test_parameters_control_the_cutoff(self):
        checked = refresh.check_po_lead_time_outliers(
            po_lines([1] * 10 + [2] * 9 + [8]),
            multiplier=1.5, min_records=20, min_buffer_days=0,
        )
        self.assertTrue(checked["PO IQR Upper Limit Days"].eq(3.5).all())
        self.assertEqual(checked["PO Lead Time Outlier"].sum(), 1)

    def test_empty_detail_retains_auditable_headers(self):
        checked = refresh.check_po_lead_time_outliers(po_lines([]))
        self.assertTrue(checked.empty)
        self.assertIn("PO IQR Upper Limit Days", checked)
        self.assertIn("Outlier Reason", checked)
        self.assertEqual(checked["PO Lead Time Outlier"].dtype, bool)

    def test_invalid_rules_and_invalid_lead_times_are_rejected(self):
        for parameters in ({"multiplier": 0}, {"multiplier": float("nan")}, {"min_records": 0}, {"min_buffer_days": -1}):
            with self.subTest(parameters=parameters), self.assertRaises(ValueError):
                refresh.check_po_lead_time_outliers(po_lines([1]), **parameters)
        for duration in (-1, float("nan"), float("inf")):
            raw = po_lines([1])
            raw["Lead Time Days"] = duration
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                refresh.check_po_lead_time_outliers(raw)

    def test_clean_statistics_do_not_change_purchased_supply_routing(self):
        checked = refresh.check_po_lead_time_outliers(po_lines([10] * 20 + [127]))
        stats, detail = refresh.select_lead_time_stats(wo_lines(20), checked, supply_profile())
        row = stats.iloc[0]
        self.assertEqual(row["Lead Time Source"], "PO")
        self.assertEqual(row["PO Lead Time Raw Sample Size"], 21)
        self.assertEqual(row["PO Lead Time Sample Size"], 20)
        self.assertEqual(row["PO Lead Time Outlier Count"], 1)
        self.assertEqual(row["Lead Time Sample Size"], 20)
        self.assertEqual(row["Avg Lead Time Days"], 10)
        self.assertEqual(row["Lead Time StdDev Days"], 0)
        self.assertEqual(len(detail.loc[detail["Lead Time Source"].eq("PO")]), 21)

    def test_internal_transit_statistics_and_routing_are_preserved(self):
        checked = refresh.check_po_lead_time_outliers(po_lines([10] * 20 + [127]))
        stats, _ = refresh.select_lead_time_stats(wo_lines(20), checked, supply_profile(True))
        row = stats.iloc[0]
        self.assertEqual(row["Lead Time Source"], "Internal Transit")
        self.assertEqual(row["Avg Lead Time Days"], 3)
        self.assertEqual(row["Lead Time StdDev Days"], 1)
        self.assertTrue(pd.isna(row["Lead Time Sample Size"]))

    def test_legacy_unannotated_po_data_keeps_its_original_statistics(self):
        raw = po_lines([10] * 20 + [127])
        stats, _ = refresh.select_lead_time_stats(wo_lines(0), raw, supply_profile())
        row = stats.iloc[0]
        self.assertEqual(row["PO Lead Time Sample Size"], 21)
        self.assertEqual(row["PO Lead Time Outlier Count"], 0)
        self.assertFalse(row["PO Lead Time IQR Checked"])
        self.assertAlmostEqual(row["Avg Lead Time Days"], raw["Lead Time Days"].mean())

    def test_rule_configuration_is_loaded(self):
        with patch.dict(os.environ, {
            "ICT_PO_IQR_MULTIPLIER": "1.5", "ICT_PO_IQR_MIN_RECORDS": "30",
            "ICT_PO_IQR_MIN_BUFFER_DAYS": "10",
        }):
            config = Settings.from_env()
        self.assertEqual(config.po_iqr_multiplier, 1.5)
        self.assertEqual(config.po_iqr_min_records, 30)
        self.assertEqual(config.po_iqr_min_buffer_days, 10)

    def test_pipeline_applies_filter_and_saves_exception_outputs(self):
        inventory = pd.DataFrame({
            "SKU Source": ["EDW-Agile"], "item_nbr": ["A"], "plant_cd": ["US02"],
            "Date": [pd.Timestamp("2026-11-03")], "Internal Supplier": [0],
            "Alternate Supplier ID": [None], "Transit Avg Days": [np.nan],
            "Transit 95p Days": [np.nan], "Transit StdDev Days": [np.nan],
            "Master Safety Stock": [10.0], "Unit Cost": [2.0],
            "qty_available": [5.0], "qty_on_hand": [10.0], "qty_in_transit": [0.0],
        })
        raw_po = po_lines([10] * 20 + [127])

        def fake_read(connection, sql, parameters, label):
            return inventory.copy() if label == "Inventory extract" else pd.DataFrame()

        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                Settings.from_env(), data_dir=Path(directory), platform="Test",
                po_iqr_multiplier=3.0, po_iqr_min_records=20, po_iqr_min_buffer_days=7,
                include_bom=False,
            )
            with patch.object(refresh, "dataload"), \
                 patch.object(refresh, "read_sql", side_effect=fake_read), \
                 patch.object(refresh, "combine_po_lead_time", return_value=raw_po):
                history, raw = refresh.build_dataset(config)
            self.assertEqual(history["Avg Lead Time Days"].iloc[0], 10)
            self.assertEqual(history["PO Lead Time Sample Size"].iloc[0], 20)
            self.assertEqual(len(raw["po_lead_time_detail"]), 21)
            self.assertEqual(len(raw["po_lead_time_exceptions"]), 1)
            refresh.write_outputs(config, history, raw)
            saved = pd.read_csv(config.data_dir / "po_lead_time_exceptions.csv")
            self.assertEqual(saved["Lead Time Days"].tolist(), [127])
            self.assertEqual(saved["PO IQR Upper Limit Days"].iloc[0], 17)
            metadata = json.loads((config.data_dir / "refresh_metadata.json").read_text())
            self.assertEqual(metadata["po_lead_time_outlier_rows"], 1)
            self.assertEqual(metadata["po_lead_time_outlier_rule"]["minimum_records"], 20)
            raw["po_lead_time_exceptions"] = raw["po_lead_time_exceptions"].iloc[:0]
            refresh.write_outputs(config, history, raw)
            self.assertTrue(pd.read_csv(config.data_dir / "po_lead_time_exceptions.csv").empty)


if __name__ == "__main__":
    unittest.main()
