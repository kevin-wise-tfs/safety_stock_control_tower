"""Explain existing safety-stock results without changing the calculation."""

from __future__ import annotations

import numpy as np
import pandas as pd


CONTRIBUTIONS = {
    "SS Demand Variability Units": "Demand variability",
    "SS Supply Variability Units": "Supply variability",
    "SS Average Lead Time Units": "Average lead time above setting",
    "SS Transit Coverage Units": "Internal-transfer coverage (95p)",
}


def add_safety_stock_reasons(frame: pd.DataFrame, *, copy: bool = True) -> pd.DataFrame:
    """Allocate the modeled requirement, then explain rows above the setting.

    Variability-buffer units are allocated by variance share. Demand variance
    is split at the positive configured master lead time, so only observed
    lead time above that reference is assigned to the average-lead-time term.
    The internal-transfer coverage is already additive and is retained as-is.
    Contributions sum to calculated SS, not to the increase over current SS.
    """
    result = frame.copy() if copy else frame

    def number(column: str) -> pd.Series:
        return pd.to_numeric(
            result.get(column, pd.Series(np.nan, index=result.index, dtype=float)),
            errors="coerce",
        ).astype(float)

    avg = number("Avg Lead Time Days")
    configured = number("Leadtime Level Number")
    reference_valid = configured.gt(0) & np.isfinite(configured)
    baseline = avg.where(~reference_valid | avg.le(configured), configured)
    demand_std = number("DailyDemandStdDev12M").fillna(0.0)
    demand = number("DailyDemand12M")
    supply_std = number("Lead Time StdDev Days")
    demand_variance = avg * demand_std.pow(2)
    supply_variance = demand.pow(2) * supply_std.pow(2)
    variance = (demand_variance + supply_variance).clip(lower=0)
    base_demand_variance = baseline * demand_std.pow(2)
    extra_lead_time_variance = (demand_variance - base_demand_variance).clip(lower=0)
    coverage = number("Internal Transit Lead Time Demand")
    current = number("Safety Stock")
    observed_above_setting = reference_valid & avg.gt(configured)

    for level in (97, 99):
        calculated = number(f"Calculated Safety Stock {level}")
        buffer = number(f"Calculated Safety Stock Variability {level}")
        valid = (
            avg.ge(0) & demand.ge(0) & supply_std.ge(0) & demand_std.ge(0)
            & np.isfinite(variance) & np.isfinite(buffer) & buffer.ge(0)
            & np.isfinite(coverage) & coverage.ge(0) & np.isfinite(calculated)
            & np.isclose(buffer + coverage, calculated, rtol=1e-9, atol=1e-9)
            & (variance.gt(0) | buffer.eq(0))
        )
        zero_buffer = variance.eq(0) & buffer.eq(0)
        denominator = variance.replace(0, np.nan)
        parts = pd.DataFrame({
            "SS Demand Variability Units": (buffer * base_demand_variance / denominator).mask(zero_buffer, 0.0),
            "SS Supply Variability Units": (buffer * supply_variance / denominator).mask(zero_buffer, 0.0),
            "SS Average Lead Time Units": (buffer * extra_lead_time_variance / denominator).mask(zero_buffer, 0.0),
            "SS Transit Coverage Units": coverage,
        }, index=result.index).where(valid, np.nan)
        for column in CONTRIBUTIONS:
            result[f"{column} {level}"] = parts[column]

        comparable = np.isfinite(calculated) & np.isfinite(current)
        increase = comparable & calculated.gt(current)
        result[f"Safety Stock Increase Units {level}"] = (calculated - current).clip(lower=0).where(comparable)
        driver = pd.Series(pd.NA, index=result.index, dtype="string")
        reason = pd.Series(pd.NA, index=result.index, dtype="string")
        attributable = increase & valid & calculated.gt(0)
        active = parts.loc[attributable]
        if not active.empty:
            largest = active.max(axis=1)
            primary = active.idxmax(axis=1).map(CONTRIBUTIONS).astype("string")
            ties = active.sub(largest, axis=0).abs().le(1e-9).sum(axis=1).gt(1)
            primary.loc[ties] = "Mixed drivers"
            driver.loc[active.index] = primary
            description = pd.Series("", index=active.index, dtype="string")
            for column, label in CONTRIBUTIONS.items():
                positive = active[column].gt(0)
                percent = active[column].div(calculated.loc[active.index]).mul(100)
                text = percent.round(1).astype("string").mask(positive & percent.lt(0.05), "<0.1")
                text = label + " (" + text + "%)"
                separator = description.ne("").map({True: "; ", False: ""}).astype("string")
                description = description.where(~positive, description + separator + text)
            longer = observed_above_setting.loc[active.index]
            lead_time_context = (
                "; avg LT " + avg.loc[active.index].round(1).astype("string")
                + " days vs setting " + configured.loc[active.index].round(1).astype("string") + " days"
            )
            description = description.where(~longer, description + lead_time_context)
            reason.loc[active.index] = description
        unavailable = increase & ~attributable
        driver.loc[unavailable] = "Attribution unavailable"
        reason.loc[unavailable] = "Calculated safety stock exceeds the setting; complete, consistent driver inputs are unavailable."
        result[f"Safety Stock Increase Driver {level}"] = driver
        result[f"Safety Stock Increase Reason {level}"] = reason
    return result
