"""Require sufficient selected-source history before publishing SS results."""

from __future__ import annotations

import numpy as np
import pandas as pd


def apply_lead_time_minimum(
    frame: pd.DataFrame,
    minimum_records: int = 10,
    *,
    copy: bool = True,
) -> pd.DataFrame:
    """Keep observed lead-time statistics, but mask unsupported SS outputs.

    PO counts are retained statistical observations, not raw routing counts.
    Internal transit keeps its existing precomputed-statistics method; no
    observation count is invented for that separate source.
    """
    if not isinstance(minimum_records, int) or minimum_records < 2:
        raise ValueError("Minimum lead-time records must be an integer of at least 2")
    result = frame.copy() if copy else frame

    def number(column: str) -> pd.Series:
        return pd.to_numeric(
            result.get(column, pd.Series(np.nan, index=result.index, dtype=float)),
            errors="coerce",
        ).astype(float)

    source = result.get("Lead Time Source", pd.Series(pd.NA, index=result.index, dtype="string"))
    observed = source.isin(["PO", "WO"])
    transit = source.eq("Internal Transit").fillna(False)
    count = number("Lead Time Sample Size")
    valid_count = np.isfinite(count) & count.ge(0) & count.mod(1).eq(0)
    enough = observed & valid_count & count.ge(minimum_records)
    average = number("Avg Lead Time Days")
    std = number("Lead Time StdDev Days")
    valid_stats = np.isfinite(average) & average.ge(0) & np.isfinite(std) & std.ge(0)
    eligible = (enough | transit) & valid_stats
    result["Minimum Lead Time Records"] = pd.Series(minimum_records, index=result.index, dtype="Int64").where(observed)
    result["Lead Time SS Eligible"] = eligible
    status = pd.Series("No selected lead-time source", index=result.index, dtype="string")
    for order_type in ("PO", "WO"):
        selected = source.eq(order_type).fillna(False)
        status.loc[selected & ~valid_count] = f"{order_type} sample size unavailable; minimum {minimum_records} required"
        status.loc[selected & valid_count & ~enough] = f"Insufficient {order_type} history: fewer than {minimum_records} usable records"
        status.loc[selected & enough & ~valid_stats] = f"{order_type} lead-time average or standard deviation unavailable"
        status.loc[selected & eligible] = f"Eligible: at least {minimum_records} usable {order_type} records"
    status.loc[transit & ~valid_stats] = "Internal-transit lead-time statistics unavailable"
    status.loc[transit & valid_stats] = "Precomputed internal-transit statistics; PO/WO count minimum not applied"
    result["Lead Time SS Status"] = status

    blocked = ~eligible
    numeric_outputs = {
        "Safety Stock Ratio", "Safety Stock Excess Units", "Excess Safety Stock Value PMAR",
    }
    for column in result.columns:
        if column.startswith("Calculated Safety Stock ") or (
            column.startswith("SS ") and " Units " in column
        ) or column.startswith("Safety Stock Increase Units "):
            numeric_outputs.add(column)
    for column in numeric_outputs.intersection(result.columns):
        result[column] = pd.to_numeric(result[column], errors="coerce").where(eligible)
    for column in result.columns:
        if column.startswith(("Safety Stock Increase Reason ", "Safety Stock Increase Driver ")):
            result[column] = result[column].where(eligible, pd.NA)
    if "Safety Stock Review" in result:
        result.loc[blocked, "Safety Stock Review"] = False
    return result
