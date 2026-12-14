"""Read-only sensitivity check; does not change app data or filtering rules."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item", default="A27830")
    parser.add_argument("--branch", default="LT02")
    args = parser.parse_args()
    detail = pd.read_parquet(ROOT / "data" / "lead_time_detail.parquet")
    detail = detail.loc[
        detail["SKU Number"].astype(str).eq(args.item)
        & detail["Branch Code"].astype(str).eq(args.branch)
        & detail["Lead Time Source"].eq("WO")
    ].copy()
    keys = ["SKU Source", "SKU Number", "Branch Code", "WO Number"]
    if detail.empty or detail.duplicated(keys).any():
        raise ValueError("Expected a nonempty sample of distinct WOs")
    durations = pd.to_numeric(detail["Lead Time Days"], errors="raise")
    if durations.isna().any() or durations.lt(0).any():
        raise ValueError("Expected valid nonnegative lead times")
    q1, q3 = durations.quantile([0.25, 0.75])
    median = durations.median()
    iqr_fence = q3 + 3 * (q3 - q1)
    # Proposed operating policy, not a statistically calibrated boundary.
    # The one-week margin protects small ordinary fluctuations at low medians.
    candidate_cutoff = max(iqr_fence, median + 7.0)
    flagged = durations.gt(candidate_cutoff)
    retained = durations.loc[~flagged]
    current = pd.read_parquet(ROOT / "data" / "current.parquet")
    current = current.loc[
        current["item_nbr"].astype(str).eq(args.item)
        & current["plant_cd"].astype(str).eq(args.branch)
    ]
    if len(current) != 1:
        raise ValueError("Expected one current SKU/branch row")
    row = current.iloc[0]
    metadata = json.loads((ROOT / "data" / "refresh_metadata.json").read_text())
    demand = float(row["DailyDemand12M"])
    demand_std = float(row["DailyDemandStdDev12M"])

    def safety_stock(sample: pd.Series, z_score: float) -> float:
        return z_score * math.sqrt(
            float(sample.mean()) * demand_std**2
            + demand**2 * float(sample.std(ddof=1)) ** 2
        )

    result = {
        "item": args.item,
        "branch": args.branch,
        "extract_refreshed_at_utc": metadata["refreshed_at_utc"],
        "wo_count": len(detail),
        "duration_counts": durations.value_counts().sort_index().to_dict(),
        "q1_days": q1,
        "median_days": median,
        "q3_days": q3,
        "upper_3iqr_days": iqr_fence,
        "plain_3iqr_flag_count": int(durations.gt(iqr_fence).sum()),
        "proposed_cutoff_days": candidate_cutoff,
        "flagged_wos": detail.loc[
            flagged, ["WO Number", "WO Start Date", "WO End Date", "Lead Time Days"]
        ].to_dict(orient="records"),
        "current_selected_source": row["Lead Time Source"],
        "current_demand_daily": demand,
        "current_demand_daily_std": demand_std,
        "raw_mean_days": durations.mean(),
        "raw_std_days": durations.std(ddof=1),
        "retained_count": len(retained),
        "retained_mean_days": retained.mean(),
        "retained_std_days": retained.std(ddof=1),
        "raw_ss_97_units": safety_stock(durations, metadata["service_level_97_z"]),
        "scenario_ss_97_units": safety_stock(retained, metadata["service_level_97_z"]),
        "raw_ss_99_units": safety_stock(durations, metadata["service_level_99_z"]),
        "scenario_ss_99_units": safety_stock(retained, metadata["service_level_99_z"]),
        "scenario_note": "Holds demand and WO source fixed; no app changes applied",
    }
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
