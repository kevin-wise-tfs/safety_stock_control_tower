from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from streamlit.testing.v1 import AppTest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from safety_stock_reasons import CONTRIBUTIONS, add_safety_stock_reasons


def example(**changes):
    row = {
        "Avg Lead Time Days": 4.0, "Leadtime Level Number": 4.0,
        "DailyDemand12M": 3.0, "DailyDemandStdDev12M": 2.0,
        "Lead Time StdDev Days": 0.0, "Internal Transit Lead Time Demand": 0.0,
        "Calculated Safety Stock Variability 97": 8.0, "Calculated Safety Stock Variability 99": 12.0,
        "Calculated Safety Stock 97": 8.0, "Calculated Safety Stock 99": 12.0,
        "Safety Stock": 5.0,
    }
    row.update(changes)
    return pd.DataFrame([row], index=[42])


class SafetyStockReasonTests(unittest.TestCase):
    def test_demand_driver_and_original_calculations_are_preserved(self):
        data = example()
        before = data.copy(deep=True)
        result = add_safety_stock_reasons(data)
        pd.testing.assert_frame_equal(data, before)
        pd.testing.assert_frame_equal(result[before.columns], before)
        self.assertEqual(result.loc[42, "Safety Stock Increase Driver 97"], "Demand variability")
        self.assertEqual(result.loc[42, "Safety Stock Increase Units 97"], 3)
        self.assertEqual(result.loc[42, "SS Demand Variability Units 97"], 8)
        self.assertIn("100.0%", result.loc[42, "Safety Stock Increase Reason 97"])

    def test_supply_driver(self):
        result = add_safety_stock_reasons(example(**{
            "DailyDemandStdDev12M": 0, "Lead Time StdDev Days": 2,
            "Calculated Safety Stock Variability 97": 12, "Calculated Safety Stock 97": 12,
            "Calculated Safety Stock Variability 99": 18, "Calculated Safety Stock 99": 18,
        }))
        self.assertEqual(result.loc[42, "Safety Stock Increase Driver 97"], "Supply variability")
        self.assertEqual(result.loc[42, "SS Supply Variability Units 97"], 12)

    def test_average_lead_time_is_measured_above_configured_reference(self):
        result = add_safety_stock_reasons(example(**{
            "Avg Lead Time Days": 16,
            "Calculated Safety Stock Variability 97": 16, "Calculated Safety Stock 97": 16,
            "Calculated Safety Stock Variability 99": 24, "Calculated Safety Stock 99": 24,
        }))
        self.assertEqual(result.loc[42, "SS Demand Variability Units 97"], 4)
        self.assertEqual(result.loc[42, "SS Average Lead Time Units 97"], 12)
        self.assertEqual(result.loc[42, "Safety Stock Increase Driver 97"], "Average lead time above setting")
        self.assertIn("75.0%", result.loc[42, "Safety Stock Increase Reason 97"])
        self.assertIn("16.0 days vs setting 4.0 days", result.loc[42, "Safety Stock Increase Reason 97"])

    def test_internal_coverage_is_not_mislabeled_average_lead_time(self):
        result = add_safety_stock_reasons(example(**{
            "Avg Lead Time Days": 3, "Leadtime Level Number": 15,
            "DailyDemandStdDev12M": 0, "Internal Transit Lead Time Demand": 18,
            "Calculated Safety Stock Variability 97": 0, "Calculated Safety Stock 97": 18,
            "Calculated Safety Stock Variability 99": 0, "Calculated Safety Stock 99": 18,
        }))
        self.assertEqual(result.loc[42, "Safety Stock Increase Driver 97"], "Internal-transfer coverage (95p)")
        self.assertEqual(result.loc[42, "SS Average Lead Time Units 97"], 0)
        self.assertEqual(result.loc[42, "SS Transit Coverage Units 97"], 18)

    def test_contributions_reconcile_for_each_service_level(self):
        result = add_safety_stock_reasons(example(**{
            "Avg Lead Time Days": 16, "Lead Time StdDev Days": 2,
            "Internal Transit Lead Time Demand": 10,
            "Calculated Safety Stock Variability 97": 20, "Calculated Safety Stock 97": 30,
            "Calculated Safety Stock Variability 99": 30, "Calculated Safety Stock 99": 40,
        }))
        for level in (97, 99):
            total = result[[f"{column} {level}" for column in CONTRIBUTIONS]].sum(axis=1).iloc[0]
            self.assertAlmostEqual(total, result.loc[42, f"Calculated Safety Stock {level}"])

    def test_only_levels_above_current_get_a_reason(self):
        result = add_safety_stock_reasons(example(**{"Safety Stock": 10}))
        self.assertTrue(pd.isna(result.loc[42, "Safety Stock Increase Reason 97"]))
        self.assertEqual(result.loc[42, "Safety Stock Increase Units 97"], 0)
        self.assertEqual(result.loc[42, "Safety Stock Increase Units 99"], 2)
        self.assertEqual(result.loc[42, "Safety Stock Increase Driver 99"], "Demand variability")

    def test_missing_or_nonpositive_lead_time_setting_does_not_invent_an_excess(self):
        for setting in (None, 0, -1):
            with self.subTest(setting=setting):
                result = add_safety_stock_reasons(example(**{"Leadtime Level Number": setting}))
                self.assertEqual(result.loc[42, "SS Average Lead Time Units 97"], 0)
                self.assertEqual(result.loc[42, "SS Demand Variability Units 97"], 8)

    def test_missing_comparisons_and_incomplete_attribution_are_distinct(self):
        missing = add_safety_stock_reasons(example(**{"Safety Stock": None}))
        self.assertTrue(pd.isna(missing.loc[42, "Safety Stock Increase Units 97"]))
        self.assertTrue(pd.isna(missing.loc[42, "Safety Stock Increase Reason 97"]))
        incomplete = add_safety_stock_reasons(example(**{"Lead Time StdDev Days": None}))
        self.assertEqual(incomplete.loc[42, "Safety Stock Increase Units 97"], 3)
        self.assertEqual(incomplete.loc[42, "Safety Stock Increase Driver 97"], "Attribution unavailable")
        self.assertTrue(incomplete.loc[42, [f"{column} 97" for column in CONTRIBUTIONS]].isna().all())

    def test_zero_requirement_and_tied_drivers(self):
        zero = add_safety_stock_reasons(example(**{
            "DailyDemand12M": 0, "DailyDemandStdDev12M": 0,
            "Calculated Safety Stock Variability 97": 0, "Calculated Safety Stock 97": 0,
            "Calculated Safety Stock Variability 99": 0, "Calculated Safety Stock 99": 0,
            "Safety Stock": 0,
        }))
        self.assertTrue(pd.isna(zero.loc[42, "Safety Stock Increase Reason 97"]))
        self.assertEqual(zero[[f"{column} 97" for column in CONTRIBUTIONS]].sum(axis=1).iloc[0], 0)
        tied = add_safety_stock_reasons(example(**{
            "Avg Lead Time Days": 8,
            "Calculated Safety Stock Variability 97": 2 * math.sqrt(32),
            "Calculated Safety Stock 97": 2 * math.sqrt(32),
        }))
        self.assertEqual(tied.loc[42, "Safety Stock Increase Driver 97"], "Mixed drivers")

    def test_streamlit_increase_views_use_saved_data_without_ratio_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            data = pd.concat([example(), example(**{"Safety Stock": 10})], ignore_index=True)
            data["item_nbr"] = ["INCREASE97", "INCREASE99_ONLY"]
            data["plant_cd"] = "US02"
            data["SKU Source"] = "EDW-Agile"
            data["Source System ID"] = "E1"
            data["Date"] = pd.Timestamp("2026-11-23")
            data["hub_spoke"] = "hub"
            data["Safety Stock Ratio"] = data["Safety Stock"] / data["Calculated Safety Stock 97"]
            data["Safety Stock Review"] = False
            data["Lead Time Source"] = "WO"
            data["Lead Time Sample Size"] = 10
            for column in ("qty_available", "qty_on_hand", "qty_in_transit"):
                data[column] = 10.0
            for name in ("current.parquet", "history.parquet"):
                data.to_parquet(root / "data" / name, index=False)
            (root / "data" / "refresh_metadata.json").write_text(json.dumps({"platform": "Test"}))
            code = (ROOT / "app.py").read_text().replace("ROOT = Path(__file__).resolve().parent", f"ROOT = Path({directory!r})")
            app = AppTest.from_string(code).run(timeout=30)
            self.assertFalse(app.exception, [error.message for error in app.exception])
            self.assertTrue(app.dataframe[0].value.empty)
            app.sidebar.checkbox[0].set_value(True).run()
            comparison = next(value for value in app.selectbox if value.label == "Safety-stock comparison")
            comparison.select("Calculated 97% above current").run()
            self.assertFalse(app.exception, [error.message for error in app.exception])
            table = app.dataframe[0].value
            self.assertEqual(table["item_nbr"].tolist(), ["INCREASE97"])
            self.assertEqual(table["Safety Stock Increase Units 97"].iloc[0], 3)
            self.assertIn("Demand variability", table["Safety Stock Increase Reason 97"].iloc[0])
            comparison = next(value for value in app.selectbox if value.label == "Safety-stock comparison")
            comparison.select("Calculated 99% above current").run()
            self.assertFalse(app.exception, [error.message for error in app.exception])
            self.assertEqual(len(app.dataframe[0].value), 2)


if __name__ == "__main__":
    unittest.main()
