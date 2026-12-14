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
from streamlit.testing.v1 import AppTest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config import Settings
from safety_stock_eligibility import apply_lead_time_minimum
from safety_stock_reasons import add_safety_stock_reasons
from test_po_outliers import po_lines, supply_profile, wo_lines
import refresh


def example(**changes):
    row = {
        "Lead Time Source": "WO", "Lead Time Sample Size": 10,
        "Avg Lead Time Days": 4.0, "Lead Time StdDev Days": 0.0,
        "Leadtime Level Number": 4.0, "DailyDemand12M": 3.0,
        "DailyDemandStdDev12M": 2.0, "Internal Transit Lead Time Demand": 0.0,
        "Calculated Safety Stock Variability 97": 8.0,
        "Calculated Safety Stock Variability 99": 12.0,
        "Calculated Safety Stock 97": 8.0, "Calculated Safety Stock 99": 12.0,
        "Calculated Safety Stock 97 Value PMAR": 16.0,
        "Calculated Safety Stock 99 Value PMAR": 24.0,
        "Safety Stock": 5.0, "Safety Stock Value PMAR": 10.0,
        "Safety Stock Ratio": 0.625, "Safety Stock Excess Units": -3.0,
        "Excess Safety Stock Value PMAR": -6.0, "Safety Stock Review": True,
        "DOH_Available": 3.0,
    }
    row.update(changes)
    return add_safety_stock_reasons(pd.DataFrame([row], index=[42]))


class LeadTimeMinimumTests(unittest.TestCase):
    def test_nine_blocks_both_levels_and_dependencies_but_preserves_observations(self):
        data = example(**{"Lead Time Sample Size": 9})
        before = data.copy(deep=True)
        result = apply_lead_time_minimum(data)
        pd.testing.assert_frame_equal(data, before)
        self.assertFalse(result.loc[42, "Lead Time SS Eligible"])
        self.assertIn("fewer than 10", result.loc[42, "Lead Time SS Status"])
        self.assertFalse(result.loc[42, "Safety Stock Review"])
        for column in before.columns:
            if column.startswith(("Calculated Safety Stock ", "Safety Stock Increase ", "SS ")) or column in (
                "Safety Stock Ratio", "Safety Stock Excess Units", "Excess Safety Stock Value PMAR",
            ):
                self.assertTrue(pd.isna(result.loc[42, column]), column)
            elif column != "Safety Stock Review":
                pd.testing.assert_series_equal(result[column], before[column])
        explained = add_safety_stock_reasons(result)
        self.assertTrue(pd.isna(explained.loc[42, "Safety Stock Increase Reason 97"]))

    def test_ten_and_above_preserve_both_calculations_in_place(self):
        for source in ("WO", "PO"):
            for count in (10, 30):
                with self.subTest(source=source, count=count):
                    data = example(**{"Lead Time Source": source, "Lead Time Sample Size": count})
                    before = data.copy(deep=True)
                    result = apply_lead_time_minimum(data, copy=False)
                    self.assertIs(result, data)
                    self.assertTrue(result.loc[42, "Lead Time SS Eligible"])
                    pd.testing.assert_frame_equal(result[before.columns], before)

    def test_selected_po_count_is_after_iqr_and_does_not_fall_back_to_wo(self):
        checked = refresh.check_po_lead_time_outliers(po_lines([10] * 9 + [127] * 2), min_records=10)
        stats, _ = refresh.select_lead_time_stats(wo_lines(10), checked, supply_profile())
        self.assertEqual(stats["Lead Time Source"].iloc[0], "PO")
        self.assertEqual(stats["Lead Time Sample Size"].iloc[0], 9)
        result = apply_lead_time_minimum(stats)
        self.assertFalse(result["Lead Time SS Eligible"].iloc[0])
        self.assertEqual(result["WO Lead Time Sample Size"].iloc[0], 10)

    def test_po_and_wo_samples_are_not_combined(self):
        stats, _ = refresh.select_lead_time_stats(wo_lines(6), po_lines([10] * 6), supply_profile())
        result = apply_lead_time_minimum(stats)
        self.assertEqual(result["Lead Time Source"].iloc[0], "WO")
        self.assertFalse(result["Lead Time SS Eligible"].iloc[0])

    def test_unknown_counts_sources_and_invalid_statistics_block_calculations(self):
        for changes in (
            {"Lead Time Sample Size": None}, {"Lead Time Sample Size": 9.5},
            {"Lead Time Sample Size": np.inf}, {"Lead Time Sample Size": -1},
            {"Lead Time Source": None}, {"Lead Time Source": "unknown"},
            {"Avg Lead Time Days": None}, {"Avg Lead Time Days": -1},
            {"Lead Time StdDev Days": np.inf}, {"Lead Time StdDev Days": -1},
        ):
            with self.subTest(changes=changes):
                result = apply_lead_time_minimum(example(**changes))
                self.assertFalse(result.loc[42, "Lead Time SS Eligible"])
                self.assertTrue(pd.isna(result.loc[42, "Calculated Safety Stock 97"]))

    def test_precomputed_transit_does_not_invent_a_po_wo_sample_count(self):
        data = example(**{"Lead Time Source": "Internal Transit", "Lead Time Sample Size": None})
        result = apply_lead_time_minimum(data)
        self.assertTrue(result.loc[42, "Lead Time SS Eligible"])
        self.assertTrue(pd.isna(result.loc[42, "Minimum Lead Time Records"]))
        self.assertTrue(pd.isna(result.loc[42, "Lead Time Sample Size"]))
        self.assertIn("count minimum not applied", result.loc[42, "Lead Time SS Status"])
        self.assertEqual(result.loc[42, "Calculated Safety Stock 97"], 8)
        data["Lead Time StdDev Days"] = np.nan
        self.assertFalse(apply_lead_time_minimum(data).loc[42, "Lead Time SS Eligible"])

    def test_default_and_configured_threshold_are_shared(self):
        with patch.dict(os.environ):
            os.environ.pop("ICT_MIN_LEAD_TIME_RECORDS", None)
            self.assertEqual(Settings.from_env().min_lead_time_records, 10)
            os.environ["ICT_MIN_LEAD_TIME_RECORDS"] = "12"
            minimum = Settings.from_env().min_lead_time_records
            self.assertFalse(apply_lead_time_minimum(example(), minimum).loc[42, "Lead Time SS Eligible"])
            for invalid in ("0", "-1", "1", "9.5"):
                os.environ["ICT_MIN_LEAD_TIME_RECORDS"] = invalid
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    Settings.from_env()

    def test_refresh_publishes_blank_results_for_nine_and_values_for_ten(self):
        inventory = pd.DataFrame({
            "SKU Source": ["EDW-Agile"], "item_nbr": ["A"], "plant_cd": ["US02"],
            "Date": [pd.Timestamp("2026-11-03")], "Internal Supplier": [0],
            "Alternate Supplier ID": [None], "Transit Avg Days": [np.nan],
            "Transit 95p Days": [np.nan], "Transit StdDev Days": [np.nan],
            "Master Safety Stock": [10.0], "Unit Cost": [2.0],
            "qty_available": [5.0], "qty_on_hand": [10.0], "qty_in_transit": [0.0],
        })

        def fake_read(connection, sql, parameters, label):
            return inventory.copy() if label == "Inventory extract" else pd.DataFrame()

        def fake_demand(frame, usage):
            return frame.assign(DailyDemand12M=3.0, DailyDemandStdDev12M=2.0)

        for source in ("PO", "WO"):
            for count in (9, 10):
                with self.subTest(source=source, count=count), tempfile.TemporaryDirectory() as directory:
                    settings = replace(Settings.from_env(), data_dir=Path(directory), include_bom=False, min_lead_time_records=10)
                    with patch.object(refresh, "dataload"), \
                         patch.object(refresh, "read_sql", side_effect=fake_read), \
                         patch.object(refresh, "rolling_usage", side_effect=fake_demand), \
                         patch.object(refresh, "combine_lead_time", return_value=(wo_lines(count if source == "WO" else 0), pd.DataFrame())), \
                         patch.object(refresh, "combine_po_lead_time", return_value=po_lines([10] * count if source == "PO" else [])):
                        history, raw = refresh.build_dataset(settings)
                    row = history.iloc[0]
                    self.assertEqual(row["Lead Time Sample Size"], count)
                    self.assertEqual(row["Lead Time SS Eligible"], count >= 10)
                    for level in (97, 99):
                        self.assertEqual(pd.notna(row[f"Calculated Safety Stock {level}"]), count >= 10)
                    # The existing, more conservative 30-record review rule stays in place.
                    self.assertFalse(row["Safety Stock Review"])
                    refresh.write_outputs(settings, history, raw)
                    saved = pd.read_parquet(settings.data_dir / "current.parquet")
                    self.assertEqual(pd.notna(saved["Calculated Safety Stock 97"].iloc[0]), count >= 10)
                    metadata = json.loads((settings.data_dir / "refresh_metadata.json").read_text())
                    self.assertEqual(metadata["minimum_lead_time_records"], 10)

    def test_dashboard_gates_saved_current_and_history_without_database_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            data = pd.concat([example(**{"Lead Time Sample Size": 9}), example()], ignore_index=True)
            data["item_nbr"] = ["NINE", "TEN"]
            data["plant_cd"] = "US02"
            data["SKU Source"] = "EDW-Agile"
            data["Date"] = pd.Timestamp("2026-11-23")
            data["hub_spoke"] = "hub"
            for column in ("qty_available", "qty_on_hand", "qty_in_transit"):
                data[column] = 10.0
            for name in ("current.parquet", "history.parquet"):
                data.to_parquet(root / "data" / name, index=False)
            code = (ROOT / "app.py").read_text().replace("ROOT = Path(__file__).resolve().parent", f"ROOT = Path({directory!r})")
            code += "\nst.session_state['test_detail'] = locals().get('detail')\n"
            with patch.dict(os.environ, {"ICT_MIN_LEAD_TIME_RECORDS": "10"}):
                app = AppTest.from_string(code).run(timeout=30)
                comparison = next(value for value in app.selectbox if value.label == "Safety-stock comparison")
                comparison.select("Insufficient lead-time data").run()
                self.assertFalse(app.exception, [error.message for error in app.exception])
                table = app.dataframe[0].value
                self.assertEqual(table["item_nbr"].tolist(), ["NINE"])
                self.assertTrue(table["Calculated Safety Stock 97"].isna().all())
                self.assertIn("fewer than 10", app.info[0].value)
                detail = app.session_state["test_detail"]
                self.assertTrue(detail["Calculated Safety Stock 99"].isna().all())
                self.assertEqual(detail["Lead Time Sample Size"].iloc[0], 9)
                for level in (97, 99):
                    comparison = next(value for value in app.selectbox if value.label == "Safety-stock comparison")
                    comparison.select(f"Calculated {level}% above current").run()
                    self.assertFalse(app.exception, [error.message for error in app.exception])
                    self.assertEqual(app.dataframe[0].value["item_nbr"].tolist(), ["TEN"])


if __name__ == "__main__":
    unittest.main()
