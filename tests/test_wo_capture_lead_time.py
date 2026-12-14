from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import refresh
from config import Settings


START_COLUMNS = [*refresh.LEAD_KEYS, "WO Number", "WO Start Date"]
CAPTURE_COLUMNS = [*refresh.LEAD_KEYS, "lot_nbr", "EndDate"]


def settings(data_dir: Path) -> Settings:
    return Settings(
        server="unused", database="unused", driver="unused",
        trusted_connection=True, username=None, password=None,
        platform="Test", inventory_type="FG", start_date="2026-11-01",
        data_dir=data_dir, service_level_z=1.8808, service_level_99_z=2.3263,
        scope_limit=0, sku_filter=(), branch_filter=(),
        include_bom=False,
    )


class CaptureLeadTimeTests(unittest.TestCase):
    def test_first_capture_and_missing_capture_exception(self):
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-01"],
            ["EDW-Agile", "A", "US02", "2", "2026-11-01"],
        ], columns=START_COLUMNS)
        captures = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-03"],
            ["EDW-Agile", "A", "US02", "1", "2026-11-02"],
        ], columns=CAPTURE_COLUMNS)
        valid, excluded = refresh.combine_lead_time(starts, captures)
        self.assertEqual(valid["WO Number"].tolist(), ["1"])
        self.assertEqual(valid["WO End Date"].iloc[0], pd.Timestamp("2026-11-02"))
        self.assertEqual(valid["Lead Time Days"].iloc[0], 1)
        self.assertEqual(excluded["WO Number"].tolist(), ["2"])
        self.assertEqual(excluded["Exception Reason"].iloc[0], "Missing qualifying inventory capture")
        self.assertTrue(pd.isna(excluded["Lead Time Days"].iloc[0]))

    def test_same_day_is_valid_and_bad_dates_are_exceptions(self):
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "same-day", "2026-11-01"],
            ["EDW-Agile", "A", "US02", "negative", "2026-11-02"],
            ["EDW-Agile", "A", "US02", "bad-start", "invalid"],
            ["EDW-Agile", "A", "US02", "bad-end", "2026-11-01"],
        ], columns=START_COLUMNS)
        captures = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "same-day", "2026-11-01"],
            ["EDW-Agile", "A", "US02", "negative", "2026-11-01"],
            ["EDW-Agile", "A", "US02", "bad-start", "2026-11-01"],
            ["EDW-Agile", "A", "US02", "bad-end", "invalid"],
        ], columns=CAPTURE_COLUMNS)
        valid, excluded = refresh.combine_lead_time(starts, captures)
        self.assertEqual(valid["WO Number"].tolist(), ["same-day"])
        self.assertEqual(valid["Lead Time Days"].iloc[0], 0)
        self.assertEqual(excluded.set_index("WO Number")["Exception Reason"].to_dict(), {
            "negative": "Inventory capture precedes WO start date",
            "bad-start": "Missing or invalid WO start date",
            "bad-end": "Missing qualifying inventory capture",
        })

    def test_order_numbers_cannot_cross_item_branch_or_source(self):
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-01"],
            ["EDW-Agile", "A", "US03", "1", "2026-11-01"],
            ["EDW-Agile", "B", "US02", "1", "2026-11-01"],
            ["Other", "A", "US02", "1", "2026-11-01"],
        ], columns=START_COLUMNS)
        captures = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-02"],
        ], columns=CAPTURE_COLUMNS)
        valid, excluded = refresh.combine_lead_time(starts, captures)
        self.assertEqual(len(valid), 1)
        self.assertEqual(len(excluded), 3)
        self.assertEqual(valid["Branch Code"].iloc[0], "US02")

    def test_empty_capture_extract_keeps_all_starts_as_exceptions(self):
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-01"],
        ], columns=START_COLUMNS)
        valid, excluded = refresh.combine_lead_time(starts, pd.DataFrame())
        self.assertTrue(valid.empty)
        self.assertEqual(len(excluded), 1)
        self.assertTrue(pd.isna(excluded["WO End Date"].iloc[0]))

    def test_empty_starts_return_empty_outputs_with_headers(self):
        valid, excluded = refresh.combine_lead_time(pd.DataFrame(), pd.DataFrame())
        self.assertTrue(valid.empty)
        self.assertTrue(excluded.empty)
        self.assertIn("Lead Time Days", valid.columns)
        self.assertIn("Exception Reason", excluded.columns)

    def test_pipeline_skips_transactions_and_retains_endpoint_evidence(self):
        inventory = pd.DataFrame({
            "SKU Source": ["EDW-Agile"], "item_nbr": ["A"], "plant_cd": ["US02"],
            "Date": [pd.Timestamp("2026-11-03")], "Internal Supplier": [0],
            "Alternate Supplier ID": [None], "Transit Avg Days": [float("nan")],
            "Transit 95p Days": [float("nan")], "Transit StdDev Days": [float("nan")],
            "Master Safety Stock": [10.0], "Unit Cost": [2.0],
            "qty_available": [5.0], "qty_on_hand": [10.0], "qty_in_transit": [0.0],
        })
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", number, "2026-11-01"]
            for number in ("1", "2", "3")
        ], columns=START_COLUMNS)
        captures = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-02"],
            ["EDW-Agile", "A", "US02", "2", "2026-11-03"],
        ], columns=CAPTURE_COLUMNS)
        extracts = {
            "Inventory extract": inventory,
            "Usage extract": pd.DataFrame(),
            "Safety-stock change extract": pd.DataFrame(),
            "LIFR extract": pd.DataFrame(),
            "WO start-date extract": starts,
            "Inventory capture end-date extract": captures,
            "PO order-date extract": pd.DataFrame(),
            "PO receipt-date extract": pd.DataFrame(),
        }
        labels = []
        parameters_by_label = {}

        def fake_read(connection, sql, parameters, label):
            self.assertNotIn("EDP_f_invntry_txn", sql)
            labels.append(label)
            parameters_by_label[label] = parameters
            return extracts[label].copy()

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(refresh, "dataload"), patch.object(refresh, "read_sql", side_effect=fake_read):
                history, raw = refresh.build_dataset(settings(Path(directory)))
        self.assertEqual(len(labels), 8)
        self.assertEqual(parameters_by_label["Inventory extract"][-1], "20261101")
        self.assertEqual(parameters_by_label["Usage extract"][-1], "20251101")
        self.assertEqual(parameters_by_label["LIFR extract"][-1], "20260801")
        self.assertEqual(parameters_by_label["WO start-date extract"][-1], "20250101")
        self.assertEqual(parameters_by_label["Inventory capture end-date extract"][-1], "20250101")
        self.assertEqual(parameters_by_label["PO order-date extract"][-1], "2025-01-01")
        self.assertEqual(parameters_by_label["PO receipt-date extract"], ["Test", "FG"])
        self.assertEqual(history["WO Lead Time Sample Size"].iloc[0], 2)
        self.assertEqual(history["Avg Lead Time Days"].iloc[0], 1.5)
        self.assertEqual(raw["wo_lead_time_exceptions"]["WO Number"].tolist(), ["3"])
        pd.testing.assert_frame_equal(raw["wo_start_dates"], starts)
        pd.testing.assert_frame_equal(raw["wo_capture_end_dates"], captures)

    def test_output_files_record_method_and_clear_old_exceptions(self):
        starts = pd.DataFrame([
            ["EDW-Agile", "A", "US02", "1", "2026-11-01"],
        ], columns=START_COLUMNS)
        _, excluded = refresh.combine_lead_time(starts, pd.DataFrame())
        history = pd.DataFrame({"item_nbr": ["A"], "plant_cd": ["US02"], "Date": [pd.Timestamp("2026-11-03")]})
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory))
            refresh.write_outputs(config, history, {"wo_lead_time_exceptions": excluded})
            saved = pd.read_csv(config.data_dir / "wo_lead_time_exceptions.csv")
            self.assertEqual(len(saved), 1)
            self.assertTrue(pd.isna(saved["Lead Time Days"].iloc[0]))
            metadata = json.loads((config.data_dir / "refresh_metadata.json").read_text())
            self.assertEqual(metadata["wo_lead_time_method"], "first_qualifying_inventory_capture")
            self.assertEqual(metadata["wo_lead_time_exception_rows"], 1)
            self.assertEqual(metadata["start_date"], "2026-11-01")
            self.assertEqual(metadata["lead_time_start_date"], "2025-01-01")
            refresh.write_outputs(config, history, {"wo_lead_time_exceptions": excluded.iloc[:0]})
            self.assertTrue(pd.read_csv(config.data_dir / "wo_lead_time_exceptions.csv").empty)
            self.assertTrue(pd.read_parquet(config.data_dir / "wo_lead_time_exceptions.parquet").empty)


class HistoryDateSettingsTests(unittest.TestCase):
    def test_default_lead_time_start_is_independent_of_inventory_start(self):
        with patch.dict(os.environ, {"ICT_START_DATE": "2026-06-01"}):
            os.environ.pop("ICT_LEAD_TIME_START_DATE", None)
            config = Settings.from_env()
        self.assertEqual(config.start_date, "2026-06-01")
        self.assertEqual(config.lead_time_start_date, "2025-01-01")

    def test_lead_time_start_can_be_configured_separately(self):
        with patch.dict(os.environ, {
            "ICT_START_DATE": "2025-11-29",
            "ICT_LEAD_TIME_START_DATE": "2024-12-01",
        }):
            config = Settings.from_env()
        self.assertEqual(config.start_date, "2025-11-29")
        self.assertEqual(config.lead_time_start_date, "2024-12-01")

    def test_cli_overrides_keep_the_two_horizons_independent(self):
        cases = [
            (["--start-date", "2026-02-01"], "2026-02-01", "2025-01-01"),
            (["--lead-time-start-date", "2024-12-01"], "2026-11-01", "2024-12-01"),
            (["--start-date", "2026-02-01", "--lead-time-start-date", "2024-12-01"], "2026-02-01", "2024-12-01"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for arguments, inventory_start, lead_time_start in cases:
                with self.subTest(arguments=arguments):
                    with patch.object(sys, "argv", ["refresh.py", *arguments]), \
                         patch.object(Settings, "from_env", return_value=settings(Path(directory))), \
                         patch.object(refresh, "build_dataset", return_value=(pd.DataFrame(), {})) as build, \
                         patch.object(refresh, "write_outputs"):
                        refresh.main()
                    config = build.call_args.args[0]
                    self.assertEqual(config.start_date, inventory_start)
                    self.assertEqual(config.lead_time_start_date, lead_time_start)


if __name__ == "__main__":
    unittest.main()
