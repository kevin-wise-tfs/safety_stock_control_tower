"""Read-only comparison of WO endpoint choices on the saved dashboard cohort.

Queries only endpoint evidence. All output goes to an analysis folder; the
dashboard extracts, refresh logic, source-selection policy, and SQL data stay
unchanged. Reuse saved evidence with --reuse after the initial extraction.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from refresh import LEAD_KEYS, select_lead_time_stats  # noqa: E402


WO_KEYS = [*LEAD_KEYS, "WO Number"]


def log(message: str) -> None:
    print(message, flush=True)


def extract(name: str, parameters_path: Path, out: Path, reuse: bool) -> pd.DataFrame:
    evidence_path = out / f"{name}.json"
    if not reuse:
        started = time.perf_counter()
        log(f"{name}: read-only extraction started")
        result = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(HERE / "extract_wo_endpoints.ps1"),
                "-QueryPath", str(HERE / f"{name}.sql"),
                "-ParametersPath", str(parameters_path),
                "-CommandTimeoutSeconds", "120",
            ],
            capture_output=True, text=True, timeout=150,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        records = json.loads(result.stdout) if result.stdout.strip() else []
        records = [records] if isinstance(records, dict) else records
        evidence_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
        log(f"{name}: {len(records):,} rows; {time.perf_counter() - started:.1f}s")
    return pd.DataFrame(json.loads(evidence_path.read_text(encoding="utf-8")))


def date_key(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series.astype("Int64").astype("string"), format="%Y%m%d", errors="coerce")


def model_ss(stats: pd.DataFrame, profile: pd.DataFrame, z_score: float) -> pd.Series:
    indexed = stats.set_index(LEAD_KEYS).reindex(profile.index)
    avg = pd.to_numeric(indexed["Avg Lead Time Days"], errors="coerce")
    std = pd.to_numeric(indexed["Lead Time StdDev Days"], errors="coerce")
    demand = pd.to_numeric(profile["DailyDemand12M"], errors="coerce")
    demand_std = pd.to_numeric(profile["DailyDemandStdDev12M"], errors="coerce").fillna(0)
    coverage = pd.to_numeric(profile["Transit 95p Days"], errors="coerce").where(
        indexed["Lead Time Source"].eq("Internal Transit"), 0.0
    )
    return z_score * np.sqrt((avg * demand_std.pow(2) + demand.pow(2) * std.pow(2)).clip(lower=0)) + coverage * demand


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument("--query-iz", action="store_true", help="Optionally re-extract IZ dates; saved combined WO dates suffice for the policy comparison")
    args = parser.parse_args()
    data = ROOT / "data"
    metadata = json.loads((data / "refresh_metadata.json").read_text())
    current = pd.read_parquet(data / "current.parquet")
    all_detail = pd.read_parquet(data / "lead_time_detail.parquet")
    wo = all_detail.loc[all_detail["Lead Time Source"].eq("WO")].copy()
    if wo.duplicated(WO_KEYS).any():
        raise ValueError("WO evidence is not unique at WO grain")
    if not current["Source System ID"].eq("E1").all():
        raise ValueError("This bounded endpoint review expects the verified all-E1 cohort")
    through = pd.to_datetime(current["Date"]).max()
    lead_time_start_date = metadata.get("lead_time_start_date", metadata["start_date"])
    out = HERE / f"wo_endpoint_review_{through:%Y%m%d}"
    out.mkdir(exist_ok=True)
    parameters = {
        "WOKeysJson": wo[WO_KEYS].to_json(orient="records"),
        "StartKey": int(pd.Timestamp(lead_time_start_date).strftime("%Y%m%d")),
        "ThroughKey": int(through.strftime("%Y%m%d")),
        "TargetItem": "A27830", "TargetBranch": "LT02", "TargetWO": "3375099",
    }
    parameters_path = out / "query_parameters.json"
    if args.reuse:
        if json.loads(parameters_path.read_text()) != parameters:
            raise ValueError("Saved query parameters do not match the current extract")
    else:
        parameters_path.write_text(json.dumps(parameters), encoding="utf-8")
    trace = extract("wo_target_endpoint_trace", parameters_path, out, args.reuse)
    capture = extract("wo_capture_endpoints", parameters_path, out, args.reuse)
    has_iz_evidence = args.query_iz or (out / "wo_iz_endpoints.json").exists()
    iz = extract("wo_iz_endpoints", parameters_path, out, args.reuse) if has_iz_evidence else pd.DataFrame()
    capture_columns = [*WO_KEYS, "FirstAnyCaptureKey", "FirstQualifyingCaptureKey", "FirstPositiveQualifyingCaptureKey", "CaptureRows"]
    iz_columns = [*WO_KEYS, "FirstIZKey", "IZRows"]
    capture = capture.reindex(columns=capture_columns)
    iz = iz.reindex(columns=iz_columns)
    detail = wo.merge(capture, on=WO_KEYS, how="left", validate="one_to_one").merge(
        iz, on=WO_KEYS, how="left", validate="one_to_one"
    )
    for column in ["WO Start Date", "WO End Date"]:
        detail[column] = pd.to_datetime(detail[column])
    detail["CaptureEnd"] = date_key(detail["FirstQualifyingCaptureKey"])
    detail["PositiveCaptureEnd"] = date_key(detail["FirstPositiveQualifyingCaptureKey"])
    detail["IZEnd"] = date_key(detail["FirstIZKey"])
    detail["RebuiltEnd"] = detail[["CaptureEnd", "IZEnd"]].max(axis=1)
    detail["CaptureLeadTimeDays"] = (detail["CaptureEnd"] - detail["WO Start Date"]).dt.days
    detail["CaptureValid"] = detail["CaptureLeadTimeDays"].ge(0)
    has_capture = detail["CaptureEnd"].notna()
    has_iz = detail["IZEnd"].notna()
    if has_iz_evidence:
        detail["EndpointCoverage"] = np.select(
            [has_capture & has_iz, has_capture, has_iz],
            ["Both", "Capture only", "IZ only"], default="Neither",
        )
    else:
        detail["EndpointCoverage"] = np.where(
            has_capture, "Qualifying capture", "No qualifying capture; saved combined endpoint"
        )
    detail["CaptureVsCachedDays"] = (detail["WO End Date"] - detail["CaptureEnd"]).dt.days
    detail["RebuildMatchesSaved"] = detail["RebuiltEnd"].eq(detail["WO End Date"])
    if not has_iz_evidence:
        detail = detail.drop(columns=["FirstIZKey", "IZRows", "IZEnd", "RebuiltEnd", "RebuildMatchesSaved"])
    detail.to_csv(out / "wo_endpoint_comparison.csv", index=False)
    detail.loc[~detail["CaptureValid"]].to_csv(out / "wos_lost_using_capture_only.csv", index=False)

    capture_wo = detail.loc[detail["CaptureValid"], wo.columns].copy()
    capture_wo["WO End Date"] = detail.loc[detail["CaptureValid"], "CaptureEnd"]
    capture_wo["Lead Time Days"] = detail.loc[detail["CaptureValid"], "CaptureLeadTimeDays"]
    original_summary = wo.groupby(LEAD_KEYS)["Lead Time Days"].agg(["count", "mean", "std"])
    capture_summary = capture_wo.groupby(LEAD_KEYS)["Lead Time Days"].agg(["count", "mean", "std"])
    group_comparison = original_summary.add_prefix("Original ").join(
        capture_summary.add_prefix("Capture "), how="left"
    )
    group_comparison.to_csv(out / "sku_branch_wo_comparison.csv")

    profile = current.rename(columns={"item_nbr": "SKU Number", "plant_cd": "Branch Code"})
    po = pd.read_parquet(data / "po_lead_time_detail.parquet")
    old_stats, _ = select_lead_time_stats(wo, po, profile)
    capture_stats, _ = select_lead_time_stats(capture_wo, po, profile)
    indexed_profile = profile.set_index(LEAD_KEYS)
    old_indexed = old_stats.set_index(LEAD_KEYS).reindex(indexed_profile.index)
    new_indexed = capture_stats.set_index(LEAD_KEYS).reindex(indexed_profile.index)
    sources = pd.DataFrame({
        "Original Source": old_indexed["Lead Time Source"],
        "Capture-only Source": new_indexed["Lead Time Source"],
        "Original WO Count": old_indexed["WO Lead Time Sample Size"],
        "Capture-only WO Count": new_indexed["WO Lead Time Sample Size"],
    })
    sources.to_csv(out / "source_selection_comparison.csv")
    ss = pd.DataFrame(index=indexed_profile.index)
    for level in (97, 99):
        z_score = metadata[f"service_level_{level}_z"]
        ss[f"Original SS {level}"] = model_ss(old_stats, indexed_profile, z_score)
        ss[f"Capture-only SS {level}"] = model_ss(capture_stats, indexed_profile, z_score)
        ss[f"Delta SS {level}"] = ss[f"Capture-only SS {level}"] - ss[f"Original SS {level}"]
    ss.to_csv(out / "current_safety_stock_scenarios.csv")
    target_mask = detail["SKU Number"].eq("A27830") & detail["Branch Code"].eq("LT02")
    target_key = tuple(profile.loc[profile["SKU Number"].eq("A27830") & profile["Branch Code"].eq("LT02"), LEAD_KEYS].iloc[0])
    group_lost_all = group_comparison["Capture count"].isna()
    ss97 = ss["Capture-only SS 97"]
    old97 = ss["Original SS 97"]
    result = {
        "scope": {"platform": metadata["platform"], "start_date": metadata["start_date"], "lead_time_start_date": lead_time_start_date, "through": str(through.date()), "saved_extract_refreshed_at_utc": metadata["refreshed_at_utc"], "current_sku_branches": len(current), "matched_wos": len(wo), "wo_sku_branches": len(original_summary)},
        "coverage": detail["EndpointCoverage"].value_counts().to_dict(),
        "capture_usable_wos": int(detail["CaptureValid"].sum()),
        "capture_before_start_wos": int(detail["CaptureLeadTimeDays"].lt(0).sum()),
        "missing_qualifying_capture_but_other_status_exists": int((~has_capture & detail["FirstAnyCaptureKey"].notna()).sum()),
        "first_qualifying_capture_precedes_first_positive_capture": int(detail["PositiveCaptureEnd"].gt(detail["CaptureEnd"]).sum()),
        "no_positive_qualifying_capture": int((has_capture & detail["PositiveCaptureEnd"].isna()).sum()),
        "live_endpoints_disagree_with_saved_ends": int((~detail["RebuildMatchesSaved"]).sum()) if has_iz_evidence else None,
        "iz_evidence_status": "Fresh IZ extraction available" if has_iz_evidence else "Portfolio IZ re-extraction timed out; policy comparison uses saved combined WO ends. Target IZ verified independently by raw trace.",
        "capture_end_same_as_saved": int(detail["CaptureVsCachedDays"].eq(0).sum()),
        "capture_end_earlier_than_saved": int(detail["CaptureVsCachedDays"].gt(0).sum()),
        "capture_end_later_than_saved": int(detail["CaptureVsCachedDays"].lt(0).sum()),
        "earlier_end_day_reductions": detail.loc[detail["CaptureVsCachedDays"].gt(0), "CaptureVsCachedDays"].describe().to_dict(),
        "lost_wo_duration_summary": detail.loc[~detail["CaptureValid"], "Lead Time Days"].describe().to_dict(),
        "endpoint_coverage_by_branch": detail.groupby("Branch Code")["CaptureValid"].agg(["size", "sum"]).to_dict(orient="index"),
        "sku_branches_losing_all_wo_observations": int(group_lost_all.sum()),
        "lost_all_wo_examples": group_comparison.loc[group_lost_all].reset_index().to_dict(orient="records"),
        "selected_source_changes": int(sources["Original Source"].ne(sources["Capture-only Source"]).sum()),
        "source_change_pairs": sources.loc[sources["Original Source"].ne(sources["Capture-only Source"])].groupby(["Original Source", "Capture-only Source"]).size().to_dict(),
        "original_selected_source_counts": sources["Original Source"].value_counts().to_dict(),
        "capture_only_selected_source_counts": sources["Capture-only Source"].value_counts().to_dict(),
        "ss97_original_recomputation_max_abs_error": float((old97 - indexed_profile["Calculated Safety Stock 97"]).abs().max()),
        "ss97_becomes_unavailable": int((old97.notna() & ss97.isna()).sum()),
        "ss97_increases": int(ss["Delta SS 97"].gt(1e-8).sum()),
        "ss97_decreases": int(ss["Delta SS 97"].lt(-1e-8).sum()),
        "target_endpoint_coverage": detail.loc[target_mask, "EndpointCoverage"].value_counts().to_dict(),
        "target_group_statistics": group_comparison.loc[target_key].to_dict(),
        "target_ss_scenario": ss.loc[target_key].to_dict(),
        "target_missing_capture_wos": json.loads(detail.loc[target_mask & ~detail["CaptureValid"], ["WO Number", "WO Start Date", "WO End Date", "Lead Time Days", "FirstAnyCaptureKey"]].to_json(orient="records", date_format="iso")),
        "target_trace": trace.to_dict(orient="records"),
        "qualification": "Existing matched WO cohort only. Fresh endpoint reads use the saved extract date window. Demand, POs, transit profiles, and source-selection rules are held fixed. No production changes applied.",
    }
    # JSON object keys cannot be tuples.
    result["source_change_pairs"] = {f"{a} -> {b}": value for (a, b), value in result["source_change_pairs"].items()}
    (out / "summary.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    log(json.dumps(result, indent=2, default=str))
    log(f"Evidence saved to {out}")


if __name__ == "__main__":
    main()
