from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bom
import refresh
from bom_view import component_order_table
from config import Settings


def structure():
    return pd.DataFrame([
        ["EDW-Agile", "E1", "US03", "FG1", "FG1", "RM1", 1.0, 0.0, 1],
        ["EDW-Agile", "E1", "US03", "FG1", "FG1", "WIP1", 2.0, 1.0, 1],
        ["EDW-Agile", "E1", "US03", "FG1", "WIP1", "RM1", 3.0, 0.0, 2],
        ["EDW-Agile", "E1", "US03", "FG1", "FG1", "FG2", 10.0, 0.0, 1],
        ["EDW-Agile", "E1", "US03", "FG1", "FG1", "MISSING", 1.0, 0.0, 1],
    ], columns=bom.BOM_COLUMNS)


def master():
    return pd.DataFrame([
        ["EDW-Agile", "E1", "RM1", "US03", "Raw material", "RM", 0.0],
        ["EDW-Agile", "E1", "WIP1", "US03", "Intermediate", "WIP", None],
        ["EDW-Agile", "E1", "FG2", "US03", "FG subassembly", "FG", 100.0],
    ], columns=bom.MASTER_COLUMNS)


def config(path):
    return replace(Settings.from_env(), data_dir=Path(path), include_bom=True, bom_query_timeout_seconds=77)


def fake_extract(connection, sql, parameters, label):
    assert connection.timeout == 77
    keys = json.loads(parameters[0])
    if label == "BOM structure extract":
        assert keys[0]["SKU Number"] == "FG1"
        return structure()
    expected_keys = (
        {"WIP1"} if label == "BOM component capture extract" else
        {"RM1", "WIP1"} if label == "BOM component PO receipt extract" else
        {"RM1", "WIP1", "FG2", "MISSING"}
    )
    assert {row["SKU Number"] for row in keys} == expected_keys
    assert len(keys) == len(expected_keys)
    assert "m.[inventory type] = ?" not in sql
    assert "m.[Safety Stock] <> 0" not in sql
    if label == "BOM component master extract":
        return master()
    if label == "BOM component WO start extract":
        return pd.DataFrame([
            ["EDW-Agile", "WIP1", "US03", "W1", "2025-01-01"],
            ["EDW-Agile", "WIP1", "US03", "W2", "2025-01-01"],
        ], columns=[*refresh.LEAD_KEYS, "WO Number", "WO Start Date"])
    if label == "BOM component capture extract":
        return pd.DataFrame([
            ["EDW-Agile", "WIP1", "US03", "W1", "2025-01-03"],
            ["EDW-Agile", "WIP1", "US03", "W2", "2025-01-05"],
        ], columns=[*refresh.LEAD_KEYS, "lot_nbr", "EndDate"])
    if label == "BOM component PO order extract":
        return pd.DataFrame([
            ["EDW-Agile", "RM1", "US03", "P1", "1", "2025-01-01"],
            ["EDW-Agile", "RM1", "US03", "P2", "1", "2025-01-01"],
            ["EDW-Agile", "RM1", "US03", "P3", "1", "2025-01-01"],
            ["EDW-Agile", "WIP1", "US03", "P4", "1", "2025-01-01"],
        ], columns=[*refresh.LEAD_KEYS, "PO Number", "PO Line", "order_date"])
    if label == "BOM component PO receipt extract":
        return pd.DataFrame([
            ["EDW-Agile", "RM1", "US03", "P1", "1", "2025-01-02"],
            ["EDW-Agile", "RM1", "US03", "P2", "1", "2025-01-04"],
            ["EDW-Agile", "RM1", "US03", "P3", "1", "2025-01-06"],
            ["EDW-Agile", "WIP1", "US03", "P4", "1", "2025-01-09"],
        ], columns=[*refresh.LEAD_KEYS, "PO Number", "PO Line", "receipt_date"])
    raise AssertionError(label)


def fg_inventory():
    return pd.DataFrame({"SKU Source": ["EDW-Agile"], "Source System ID": ["E1"], "item_nbr": ["FG1"], "plant_cd": ["US02"]})


class BOMTests(unittest.TestCase):
    def build(self, path):
        connection = SimpleNamespace(timeout=0)
        with patch.object(refresh, "read_sql", side_effect=fake_extract) as reader:
            raw = refresh.build_bom_dataset(connection, config(path), fg_inventory())
        self.assertEqual(connection.timeout, 0)
        self.assertEqual(reader.call_count, 6)
        return raw

    def test_scope_includes_all_component_types_and_deduplicates_shared_components(self):
        scope, ambiguous = bom.component_scope(structure())
        self.assertTrue(ambiguous.empty)
        self.assertEqual(len(scope), 4)
        self.assertEqual(set(scope["SKU Number"]), {"RM1", "WIP1", "FG2", "MISSING"})

    def test_component_statistics_and_missing_data_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = self.build(directory)
        report = raw["bom_components"]
        self.assertEqual(len(report), 5)
        rows = report.drop_duplicates("Component SKU Number").set_index("Component SKU Number")
        self.assertEqual(rows.loc["RM1", "Inventory Type"], "RM")
        self.assertEqual(rows.loc["RM1", "Safety Stock"], 0)
        self.assertEqual(rows.loc["RM1", "Lead Time Source"], "PO")
        self.assertEqual(rows.loc["RM1", "Avg Lead Time Days"], 3)
        self.assertEqual(rows.loc["RM1", "Lead Time StdDev Days"], 2)
        self.assertEqual(rows.loc["WIP1", "Lead Time Source"], "WO")
        self.assertTrue(pd.isna(rows.loc["WIP1", "Safety Stock"]))
        self.assertEqual(rows.loc["FG2", "Inventory Type"], "FG")
        self.assertEqual(rows.loc["MISSING", "Component Master Status"], "Master record missing")
        self.assertEqual(rows.loc["MISSING", "Component Lead Time Status"], "No matched PO/WO history")
        self.assertTrue(pd.isna(rows.loc["MISSING", "Lead Time StdDev Days"]))
        repeated = report.loc[report["Component SKU Number"].eq("RM1")]
        self.assertTrue(repeated["PO Lead Time Raw Sample Size"].eq(3).all())
        self.assertEqual(repeated["Variable Standard Quantity"].tolist(), [1, 3])

    def test_ambiguous_erp_keys_are_not_mixed(self):
        edges = structure().iloc[:1].copy()
        other = edges.copy()
        other["Source System ID"] = "ABI"
        edges = pd.concat([edges, other], ignore_index=True)
        scope, ambiguous = bom.component_scope(edges)
        self.assertTrue(scope.empty)
        self.assertEqual(len(ambiguous), 2)
        report = bom.build_component_report(edges, master(), pd.DataFrame(columns=[*bom.SCOPE_KEYS, *bom.STAT_COLUMNS]), ambiguous)
        self.assertTrue(report["Component Lead Time Status"].eq("Ambiguous ERP mapping").all())

    def test_conflicting_master_attributes_do_not_multiply_bom_rows(self):
        duplicate = master().iloc[:1].copy()
        duplicate["Safety Stock"] = 99
        report = bom.build_component_report(
            structure(), pd.concat([master(), duplicate]),
            pd.DataFrame(columns=[*bom.SCOPE_KEYS, *bom.STAT_COLUMNS]),
            pd.DataFrame(columns=bom.SCOPE_KEYS),
        )
        self.assertEqual(len(report), 5)
        affected = report.loc[report["Component SKU Number"].eq("RM1")]
        self.assertTrue(affected["Component Master Status"].eq("Conflicting master records").all())
        self.assertTrue(affected["Safety Stock"].isna().all())

    def test_empty_bom_skips_component_fact_extracts(self):
        connection = SimpleNamespace(timeout=0)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(refresh, "read_sql", return_value=pd.DataFrame(columns=bom.BOM_COLUMNS)) as reader:
                raw = refresh.build_bom_dataset(connection, config(directory), fg_inventory())
        self.assertEqual(reader.call_count, 1)
        self.assertTrue(raw["bom_components"].empty)
        self.assertIn("Inventory Type", raw["bom_components"])
        self.assertEqual(connection.timeout, 0)

    def test_components_without_wo_starts_skip_capture_scan(self):
        def reader(connection, sql, parameters, label):
            if label == "BOM component WO start extract":
                return pd.DataFrame(columns=[*refresh.LEAD_KEYS, "WO Number", "WO Start Date"])
            self.assertNotEqual(label, "BOM component capture extract")
            return fake_extract(connection, sql, parameters, label)

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(refresh, "read_sql", side_effect=reader) as mocked:
                raw = refresh.build_bom_dataset(SimpleNamespace(timeout=0), config(directory), fg_inventory())
        self.assertEqual(mocked.call_count, 5)
        self.assertTrue(raw["bom_component_capture_end_dates"].empty)
        self.assertEqual(len(raw["bom_components"]), 5)

    def test_query_timeout_is_restored_on_error(self):
        connection = SimpleNamespace(timeout=0)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(refresh, "read_sql", side_effect=RuntimeError("test failure")):
                with self.assertRaises(RuntimeError):
                    refresh.build_bom_dataset(connection, config(directory), fg_inventory())
        self.assertEqual(connection.timeout, 0)

    def test_bom_only_refresh_preserves_fg_files(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory)
            fg = fg_inventory()
            fg.to_parquet(cfg.data_dir / "current.parquet", index=False)
            fg.to_parquet(cfg.data_dir / "history.parquet", index=False)
            fg_meta = {"platform": "Test", "refreshed_at_utc": "snapshot-1"}
            (cfg.data_dir / "refresh_metadata.json").write_text(json.dumps(fg_meta))
            names = ["current.parquet", "history.parquet", "refresh_metadata.json"]
            before = {name: hashlib.sha256((cfg.data_dir / name).read_bytes()).hexdigest() for name in names}
            raw = self.build(directory)
            with patch.object(refresh, "dataload"), patch.object(refresh, "build_bom_dataset", return_value=raw):
                refresh.refresh_bom_only(cfg)
            after = {name: hashlib.sha256((cfg.data_dir / name).read_bytes()).hexdigest() for name in names}
            self.assertEqual(before, after)
            meta = json.loads((cfg.data_dir / "bom_refresh_metadata.json").read_text())
            self.assertEqual(meta["fg_refreshed_at_utc"], "snapshot-1")
            self.assertEqual(meta["bom_rows"], 5)

    def test_streamlit_bom_table_and_component_history(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = self.build(directory)
            cfg = config(directory)
            refresh.write_raw_outputs(cfg, raw)
            refresh.write_bom_metadata(cfg, raw, {"refreshed_at_utc": "snapshot-1"})
            code = (
                "from pathlib import Path\nfrom bom_view import render_bom_review\n"
                f"render_bom_review(Path({directory!r}), 'FG1', 'US02', 'EDW-Agile', 'snapshot-1')\n"
            )
            app = AppTest.from_string(code).run(timeout=30)
            self.assertFalse(app.exception, [error.message for error in app.exception])
            table = app.dataframe[0].value
            self.assertEqual(len(table), 5)
            self.assertTrue({"Top Level SKU Number", "Parent SKU Number", "Component SKU Number", "Safety Stock", "Lead Time StdDev Days"}.issubset(table.columns))
            self.assertEqual(set(table["Inventory Type"].dropna()), {"RM", "WIP", "FG"})
            orders = app.dataframe[1].value
            self.assertEqual(len(orders), 3)
            self.assertEqual(set(orders["Component SKU Number"]), {"RM1"})
            self.assertEqual(set(orders["Order Number"]), {"P1", "P2", "P3"})
            app.selectbox[1].select("WIP1").run()
            self.assertFalse(app.exception, [error.message for error in app.exception])
            orders = app.dataframe[1].value
            self.assertEqual(set(orders["Order Type"]), {"WO", "PO"})
            self.assertEqual(orders["Used in Selected Statistics"].sum(), 2)
            app.checkbox[0].set_value(True).run()
            self.assertFalse(app.exception, [error.message for error in app.exception])
            orders = app.dataframe[1].value
            self.assertEqual(len(orders), 6)
            self.assertEqual(set(orders["Component SKU Number"]), {"RM1", "WIP1"})
            app.selectbox[1].select("MISSING").run()
            self.assertFalse(app.exception, [error.message for error in app.exception])
            self.assertTrue(any("No matched PO/WO history" in message.value for message in app.info))
            metadata_path = cfg.data_dir / "bom_refresh_metadata.json"
            metadata = json.loads(metadata_path.read_text())
            metadata["fg_refreshed_at_utc"] = "different-snapshot"
            metadata_path.write_text(json.dumps(metadata))
            app.run()
            self.assertTrue(any("FG data changed" in message.value for message in app.info))

    def test_order_table_preserves_both_sources_dates_outliers_and_fractional_po_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = self.build(directory)
        history = raw["bom_component_lead_time_detail"].copy()
        history.loc[history["PO Number"].eq("P1"), "PO Lead Time Outlier"] = True
        history.loc[history["PO Number"].eq("P1"), "Outlier Reason"] = "Above PO IQR upper limit"
        history.loc[history["PO Number"].eq("P2"), "PO Line"] = "1.1"
        before = history.copy(deep=True)
        orders = component_order_table(history, raw["bom_components"], "FG1")
        pd.testing.assert_frame_equal(history, before)
        self.assertEqual(len(orders), 6)
        self.assertEqual(orders["Component SKU Number"].eq("RM1").sum(), 3)
        by_order = orders.set_index("Order Number")
        self.assertEqual(by_order.loc["W1", "Order Type"], "WO")
        self.assertEqual(by_order.loc["W1", "Order / WO Start Date"], pd.Timestamp("2025-01-01"))
        self.assertEqual(by_order.loc["W1", "Receipt / First Capture Date"], pd.Timestamp("2025-01-03"))
        self.assertTrue(by_order.loc["W1", "Used in Selected Statistics"])
        self.assertFalse(by_order.loc["P4", "Used in Selected Statistics"])
        self.assertTrue(by_order.loc["P1", "PO Outlier"])
        self.assertFalse(by_order.loc["P1", "Used in Selected Statistics"])
        self.assertEqual(by_order.loc["P1", "Outlier Reason"], "Above PO IQR upper limit")
        self.assertEqual(by_order.loc["P2", "PO Line"], "1.1")

    def test_full_app_keeps_bom_available_below_candidate_ratio(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(Path(directory) / "data")
            cfg.data_dir.mkdir()
            fg = fg_inventory()
            fg["Date"] = pd.Timestamp("2026-11-20")
            fg["hub_spoke"] = "hub"
            fg["Safety Stock Ratio"] = 0.1
            fg["Safety Stock Review"] = False
            fg.to_parquet(cfg.data_dir / "current.parquet", index=False)
            fg.to_parquet(cfg.data_dir / "history.parquet", index=False)
            metadata = {"platform": "Test", "refreshed_at_utc": "snapshot-1"}
            (cfg.data_dir / "refresh_metadata.json").write_text(json.dumps(metadata))
            raw = self.build(directory)
            refresh.write_raw_outputs(cfg, raw)
            refresh.write_bom_metadata(cfg, raw, metadata)
            code = (ROOT / "app.py").read_text().replace(
                "ROOT = Path(__file__).resolve().parent", f"ROOT = Path({directory!r})",
            )
            app = AppTest.from_string(code).run(timeout=30)
            self.assertFalse(app.exception, [error.message for error in app.exception])
            self.assertEqual(len(app.dataframe[0].value), 0)
            self.assertEqual(len(app.dataframe[1].value), 5)


if __name__ == "__main__":
    unittest.main()
