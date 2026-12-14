from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyodbc

import bom
from bom_queries import (
    BOM_SQL, COMPONENT_MASTER_SQL, COMPONENT_WO_START_SQL,
    COMPONENT_CAPTURE_END_SQL, COMPONENT_PO_ORDER_SQL, COMPONENT_PO_RECEIPT_SQL,
)
from config import Settings
from safety_stock_reasons import add_safety_stock_reasons
from safety_stock_eligibility import apply_lead_time_minimum
from queries import (
    CAPTURE_END_SQL,
    INVENTORY_SQL,
    LIFR_SQL,
    PO_ORDER_SQL,
    PO_RECEIPT_SQL,
    SAFETY_STOCK_SQL,
    USAGE_SQL,
    WO_START_SQL,
)


KEYS = ["SKU Source", "item_nbr", "plant_cd"]
LEAD_KEYS = ["SKU Source", "SKU Number", "Branch Code"]


def progress(message: str) -> None:
    print(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}",
        flush=True,
    )


def dataload() -> pyodbc.Connection:
    """Open the MIDB connection used by the refresh workflow."""
    progress("Opening MIDB connection")
    return pyodbc.connect(
        "Driver={SQL Server};"
        "Server=awsu1-10wp6d01p.amer.thermo.com;"
        "Database=MIDB;"
        "Trusted_Connection=yes;",
        timeout=120,
    )


def read_sql(
    connection: pyodbc.Connection,
    sql: str,
    params: list,
    label: str,
) -> pd.DataFrame:
    """Execute a query through the supplied pyodbc connection."""
    started = time.perf_counter()
    progress(f"{label}: started")
    cursor = connection.cursor()
    try:
        cursor.execute(sql, *params)
        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
        frame = pd.DataFrame.from_records(rows, columns=columns)
        elapsed = time.perf_counter() - started
        progress(f"{label}: finished; {len(frame):,} rows; {elapsed:,.1f} seconds")
        return frame
    finally:
        cursor.close()


def render_scoped_sql(sql: str, settings: Settings) -> str:
    clauses: list[str] = []
    if settings.sku_filter:
        clauses.append(
            "AND [SKU Number] IN ("
            + ",".join("?" for _ in settings.sku_filter)
            + ")"
        )
    if settings.branch_filter:
        clauses.append(
            "AND [Branch Code] IN ("
            + ",".join("?" for _ in settings.branch_filter)
            + ")"
        )

    return sql.replace(
        "/*SKU_FILTER*/", "\n" + "\n".join(clauses[:1]) if settings.sku_filter else ""
    ).replace(
        "/*BRANCH_FILTER*/", "\n" + clauses[-1] if settings.branch_filter else ""
    ).replace(
        "/*SCOPE_LIMIT*/",
        f"\nAND [Scope Rank] <= {settings.scope_limit}"
        if settings.scope_limit
        else "",
    )

def scope_params(settings: Settings, *tail: str) -> list[str]:
    return [
        settings.platform,
        settings.inventory_type,
        *settings.sku_filter,
        *settings.branch_filter,
        *tail,
    ]


def combine_lead_time(
    wo_start: pd.DataFrame,
    capture_end: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Use the first qualifying capture; return valid WOs and exceptions."""
    columns = [
        *LEAD_KEYS, "WO Number", "WO Start Date", "WO End Date", "Lead Time Days",
    ]
    exception_columns = [*columns, "Exception Reason"]
    if wo_start.empty:
        return (
            pd.DataFrame(columns=columns),
            pd.DataFrame(columns=exception_columns),
        )

    end_candidates = capture_end.reindex(
        columns=[*LEAD_KEYS, "lot_nbr", "EndDate"]
    ).copy()
    end_candidates["EndDate"] = pd.to_datetime(
        end_candidates["EndDate"], errors="coerce"
    )
    end_dates = (
        end_candidates.groupby([*LEAD_KEYS, "lot_nbr"], as_index=False)["EndDate"]
        .min()
        .rename(columns={"lot_nbr": "WO Number", "EndDate": "WO End Date"})
    )

    detail = wo_start.merge(
        end_dates,
        on=[*LEAD_KEYS, "WO Number"],
        how="left",
        validate="one_to_one",
    )
    detail["WO Start Date"] = pd.to_datetime(
        detail["WO Start Date"], errors="coerce"
    )
    detail["Lead Time Days"] = (
        detail["WO End Date"] - detail["WO Start Date"]
    ).dt.days
    detail["Exception Reason"] = np.select(
        [
            detail["WO Start Date"].isna(),
            detail["WO End Date"].isna(),
            detail["Lead Time Days"].lt(0),
        ],
        [
            "Missing or invalid WO start date",
            "Missing qualifying inventory capture",
            "Inventory capture precedes WO start date",
        ],
        default="",
    )
    valid = detail["Exception Reason"].eq("")
    return (
        detail.loc[valid, columns].copy(),
        detail.loc[~valid, exception_columns].copy(),
    )


def combine_po_lead_time(
    po_orders: pd.DataFrame,
    po_receipts: pd.DataFrame,
) -> pd.DataFrame:
    """Match PO lines to their first receipt and calculate receipt lead time."""
    columns = [
        "SKU Source", "SKU Number", "Branch Code", "PO Number", "PO Line",
        "order_date", "receipt_date", "Lead Time Days",
    ]
    if po_orders.empty or po_receipts.empty:
        return pd.DataFrame(columns=columns)

    order_keys = ["SKU Source", "SKU Number", "Branch Code", "PO Number", "PO Line"]
    orders = po_orders.copy()
    receipts = po_receipts.copy()
    orders["order_date"] = pd.to_datetime(orders["order_date"], errors="coerce")
    receipts["receipt_date"] = pd.to_datetime(
        receipts["receipt_date"], errors="coerce"
    )
    detail = orders.merge(receipts, on=order_keys, how="inner")
    detail["Lead Time Days"] = (
        detail["receipt_date"] - detail["order_date"]
    ).dt.days
    return detail.loc[
        detail["Lead Time Days"] >= 0,
        columns,
    ].copy()


def check_po_lead_time_outliers(
    detail: pd.DataFrame,
    multiplier: float = 3.0,
    min_records: int = 20,
    min_buffer_days: float = 7.0,
) -> pd.DataFrame:
    """Annotate upper-tail PO outliers within each SKU/source/branch."""
    if not np.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("PO IQR multiplier must be positive and finite")
    if not isinstance(min_records, int) or min_records < 1:
        raise ValueError("PO IQR minimum records must be a positive integer")
    if not np.isfinite(min_buffer_days) or min_buffer_days < 0:
        raise ValueError("PO IQR buffer days must be nonnegative and finite")

    result = detail.copy()
    audit_columns = {
        "PO IQR Sample Size": "int64",
        "PO IQR Q1 Days": "float64",
        "PO IQR Median Days": "float64",
        "PO IQR Q3 Days": "float64",
        "PO IQR Upper Limit Days": "float64",
        "PO IQR Checked": "bool",
        "PO Lead Time Outlier": "bool",
        "Outlier Reason": "object",
    }
    result = result.drop(columns=list(audit_columns), errors="ignore")
    if result.empty:
        for column, dtype in audit_columns.items():
            result[column] = pd.Series(index=result.index, dtype=dtype)
        return result

    result["Lead Time Days"] = pd.to_numeric(result["Lead Time Days"], errors="coerce")
    durations = result["Lead Time Days"]
    if durations.isna().any() or not np.isfinite(durations).all() or durations.lt(0).any():
        raise ValueError("PO IQR check requires valid nonnegative matched lead times")

    grouped = result.groupby(LEAD_KEYS, dropna=False)["Lead Time Days"]
    quartiles = grouped.quantile([0.25, 0.5, 0.75]).unstack().rename(columns={
        0.25: "PO IQR Q1 Days", 0.5: "PO IQR Median Days", 0.75: "PO IQR Q3 Days",
    })
    quartiles["PO IQR Sample Size"] = grouped.size()
    quartiles["PO IQR Upper Limit Days"] = np.maximum(
        quartiles["PO IQR Q3 Days"]
        + multiplier * (quartiles["PO IQR Q3 Days"] - quartiles["PO IQR Q1 Days"]),
        quartiles["PO IQR Median Days"] + min_buffer_days,
    )
    quartiles["PO IQR Checked"] = quartiles["PO IQR Sample Size"].ge(min_records)
    result = result.merge(quartiles.reset_index(), on=LEAD_KEYS, how="left", validate="many_to_one", sort=False)
    result["PO Lead Time Outlier"] = (
        result["PO IQR Checked"]
        & result["Lead Time Days"].gt(result["PO IQR Upper Limit Days"])
    )
    result["Outlier Reason"] = np.where(
        result["PO Lead Time Outlier"], "Above PO IQR upper limit", ""
    )
    return result


def summarize_lead_time(
    detail: pd.DataFrame,
    prefix: str,
) -> pd.DataFrame:
    columns = [
        *LEAD_KEYS,
        f"{prefix} Lead Time Sample Size",
        f"{prefix} Avg Lead Time Days",
        f"{prefix} Lead Time StdDev Days",
    ]
    if detail.empty:
        return pd.DataFrame(columns=columns)

    detail = detail.copy()
    detail["Lead Time Days"] = pd.to_numeric(
        detail["Lead Time Days"], errors="coerce"
    )
    summary = (
        detail.dropna(subset=["Lead Time Days"])
        .groupby(LEAD_KEYS, as_index=False)
        .agg(
            **{
                f"{prefix} Lead Time Sample Size": ("Lead Time Days", "size"),
                f"{prefix} Avg Lead Time Days": ("Lead Time Days", "mean"),
                f"{prefix} Lead Time StdDev Days": ("Lead Time Days", "std"),
            }
        )
    )
    return summary


def select_lead_time_stats(
    wo_detail: pd.DataFrame,
    po_detail: pd.DataFrame,
    supply_profile: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Select lead-time variability, with internal transit taking precedence."""
    wo_stats = summarize_lead_time(wo_detail, "WO")
    po_outliers = po_detail.get(
        "PO Lead Time Outlier", pd.Series(False, index=po_detail.index, dtype=bool)
    ).eq(True)
    po_stats = summarize_lead_time(po_detail.loc[~po_outliers], "PO")
    if po_detail.empty:
        po_stats["PO Lead Time Raw Sample Size"] = pd.Series(dtype="int64")
        po_stats["PO Lead Time Outlier Count"] = pd.Series(dtype="int64")
        po_stats["PO Lead Time IQR Checked"] = pd.Series(dtype="bool")
    else:
        po_audit = po_detail.assign(**{
            "PO Lead Time Outlier": po_outliers,
            "PO IQR Checked": po_detail.get(
                "PO IQR Checked", pd.Series(False, index=po_detail.index, dtype=bool)
            ).eq(True),
        }).groupby(LEAD_KEYS, as_index=False).agg(**{
            "PO Lead Time Raw Sample Size": ("Lead Time Days", "size"),
            "PO Lead Time Outlier Count": ("PO Lead Time Outlier", "sum"),
            "PO Lead Time IQR Checked": ("PO IQR Checked", "max"),
        })
        po_stats = po_audit.merge(po_stats, on=LEAD_KEYS, how="left", validate="one_to_one")
    observed_stats = wo_stats.merge(po_stats, on=LEAD_KEYS, how="outer")

    profile_columns = [
        *LEAD_KEYS,
        "Internal Supplier",
        "Alternate Supplier ID",
        "Transit Avg Days",
        "Transit StdDev Days",
    ]
    profile = supply_profile[profile_columns].drop_duplicates(LEAD_KEYS)
    stats = profile.merge(observed_stats, on=LEAD_KEYS, how="left")

    # A statistically unusual PO is still evidence of purchased supply.
    # Keep routing based on matched PO counts; use retained counts for the
    # PO mean, standard deviation, and selected statistical sample size.
    po_count = pd.to_numeric(stats["PO Lead Time Raw Sample Size"], errors="coerce").fillna(0)
    wo_count = pd.to_numeric(stats["WO Lead Time Sample Size"], errors="coerce").fillna(0)
    stats["PO Lead Time Raw Sample Size"] = po_count.astype("int64")
    stats["PO Lead Time Outlier Count"] = pd.to_numeric(
        stats["PO Lead Time Outlier Count"], errors="coerce"
    ).fillna(0).astype("int64")
    stats["PO Lead Time IQR Checked"] = stats["PO Lead Time IQR Checked"].eq(True)
    stats["Lead Time Source"] = np.select(
        [po_count > wo_count, wo_count > po_count],
        ["PO", "WO"],
        # WO remains the tie-breaker, including when both sources have the
        # same number of observations.
        default="WO",
    )
    stats["Lead Time Sample Size"] = np.where(
        stats["Lead Time Source"].eq("PO"),
        stats["PO Lead Time Sample Size"],
        stats["WO Lead Time Sample Size"],
    )
    stats["Avg Lead Time Days"] = np.where(
        stats["Lead Time Source"].eq("PO"),
        stats["PO Avg Lead Time Days"],
        stats["WO Avg Lead Time Days"],
    )
    stats["Lead Time StdDev Days"] = np.where(
        stats["Lead Time Source"].eq("PO"),
        stats["PO Lead Time StdDev Days"],
        stats["WO Lead Time StdDev Days"],
    )

    internal_supplier = (
        pd.to_numeric(stats["Internal Supplier"], errors="coerce")
        .fillna(0)
        .eq(1)
    )
    use_internal_transit = internal_supplier & (po_count > wo_count)
    stats.loc[use_internal_transit, "Lead Time Source"] = "Internal Transit"
    stats.loc[use_internal_transit, "Avg Lead Time Days"] = stats.loc[
        use_internal_transit, "Transit Avg Days"
    ]
    stats.loc[use_internal_transit, "Lead Time StdDev Days"] = stats.loc[
        use_internal_transit, "Transit StdDev Days"
    ]
    # SVC_Transit_Std_Table supplies a precomputed standard deviation, while
    # branch-prefix fallback rows carry the fallback standard deviation from
    # the inventory profile. Keep the sample-size field blank rather than
    # inventing a count from the PO/WO history that was intentionally bypassed.
    # This override applies only when internal PO history exceeds WO history.
    stats.loc[use_internal_transit, "Lead Time Sample Size"] = np.nan
    stats = stats.drop(columns=profile_columns[3:], errors="ignore")

    combined_detail = pd.concat(
        [
            wo_detail.assign(**{"Lead Time Source": "WO"}),
            po_detail.assign(**{"Lead Time Source": "PO"}),
        ],
        ignore_index=True,
    )
    return stats, combined_detail


def build_bom_dataset(
    connection: pyodbc.Connection,
    settings: Settings,
    inventory: pd.DataFrame,
) -> dict[str, pd.DataFrame]:
    """Extract only components of the displayed FGs, without FG master filters."""
    if settings.bom_query_timeout_seconds < 1:
        raise ValueError("BOM query timeout must be positive")

    def extract(sql: str, params: list, label: str) -> pd.DataFrame:
        previous_timeout = connection.timeout
        connection.timeout = settings.bom_query_timeout_seconds
        try:
            return read_sql(connection, sql, params, label)
        finally:
            connection.timeout = previous_timeout

    roots = bom.fg_scope(inventory)
    progress(f"BOM review: {len(roots):,} FG/branch keys; component type and safety stock unrestricted")
    structure = (
        extract(BOM_SQL, [roots.to_json(orient="records")], "BOM structure extract")
        if not roots.empty else pd.DataFrame(columns=bom.BOM_COLUMNS)
    )
    structure = structure.reindex(columns=bom.BOM_COLUMNS)
    scope, ambiguous = bom.component_scope(structure)
    master_scope = pd.concat([scope, ambiguous], ignore_index=True).drop_duplicates()
    master = (
        extract(COMPONENT_MASTER_SQL, [master_scope.to_json(orient="records")], "BOM component master extract")
        if not master_scope.empty else pd.DataFrame(columns=bom.MASTER_COLUMNS)
    )
    progress(f"BOM component scope: {len(scope):,} unique keys; {len(ambiguous):,} ambiguous ERP keys retained for review")
    start = pd.Timestamp(settings.lead_time_start_date)
    scope_json = scope.to_json(orient="records")
    start_key = start.strftime("%Y%m%d")
    if not scope.empty:
        wo_start = extract(COMPONENT_WO_START_SQL, [scope_json, start_key], "BOM component WO start extract")
        capture_scope = scope.merge(wo_start[LEAD_KEYS].drop_duplicates(), on=LEAD_KEYS, validate="one_to_one")
        capture_end = (
            extract(COMPONENT_CAPTURE_END_SQL, [capture_scope.to_json(orient="records"), start_key], "BOM component capture extract")
            if not capture_scope.empty else pd.DataFrame(columns=[*LEAD_KEYS, "lot_nbr", "EndDate"])
        )
        po_orders = extract(COMPONENT_PO_ORDER_SQL, [scope_json, start.strftime("%Y-%m-%d")], "BOM component PO order extract")
        receipt_scope = scope.merge(po_orders[LEAD_KEYS].drop_duplicates(), on=LEAD_KEYS, validate="one_to_one")
        po_receipts = (
            extract(COMPONENT_PO_RECEIPT_SQL, [receipt_scope.to_json(orient="records")], "BOM component PO receipt extract")
            if not receipt_scope.empty else pd.DataFrame(columns=[*LEAD_KEYS, "PO Number", "PO Line", "receipt_date"])
        )
    else:
        wo_start = pd.DataFrame(columns=[*LEAD_KEYS, "WO Number", "WO Start Date"])
        capture_end = pd.DataFrame(columns=[*LEAD_KEYS, "lot_nbr", "EndDate"])
        po_orders = pd.DataFrame(columns=[*LEAD_KEYS, "PO Number", "PO Line", "order_date"])
        po_receipts = pd.DataFrame(columns=[*LEAD_KEYS, "PO Number", "PO Line", "receipt_date"])
    wo_detail, wo_exceptions = combine_lead_time(wo_start, capture_end)
    po_detail = check_po_lead_time_outliers(
        combine_po_lead_time(po_orders, po_receipts),
        settings.po_iqr_multiplier, settings.po_iqr_min_records, settings.po_iqr_min_buffer_days,
    )
    if scope.empty:
        stats = pd.DataFrame(columns=[*bom.SCOPE_KEYS, *bom.STAT_COLUMNS])
        lead_detail = pd.DataFrame(columns=[*LEAD_KEYS, "Lead Time Days", "Lead Time Source"])
    else:
        # Component diagnostics compare actual PO/WO records. FG internal
        # transit overrides do not replace these measured component statistics.
        profile = scope.copy()
        profile["Internal Supplier"] = 0
        profile["Alternate Supplier ID"] = None
        profile["Transit Avg Days"] = np.nan
        profile["Transit StdDev Days"] = np.nan
        stats, lead_detail = select_lead_time_stats(wo_detail, po_detail, profile)
        no_history = (
            pd.to_numeric(stats["WO Lead Time Sample Size"], errors="coerce").fillna(0).eq(0)
            & stats["PO Lead Time Raw Sample Size"].eq(0)
        )
        stats.loc[no_history, "Lead Time Source"] = None
        stats = bom.attach_source_system(stats, scope)
    report = bom.build_component_report(structure, master, stats, ambiguous)
    lead_detail = bom.attach_source_system(lead_detail, scope)
    wo_exceptions = bom.attach_source_system(wo_exceptions, scope)
    po_exceptions = bom.attach_source_system(po_detail.loc[po_detail["PO Lead Time Outlier"]], scope)
    progress(
        f"BOM review ready: {len(report):,} BOM rows; {len(wo_detail):,} matched component WOs; "
        f"{len(po_detail):,} matched component PO lines; {len(po_exceptions):,} PO outliers"
    )
    return {
        "bom_structure": structure,
        "bom_components": report,
        "bom_component_master": master,
        "bom_component_lead_time_stats": stats,
        "bom_component_lead_time_detail": lead_detail,
        "bom_component_wo_start_dates": wo_start,
        "bom_component_capture_end_dates": capture_end,
        "bom_component_wo_exceptions": wo_exceptions,
        "bom_component_po_orders": po_orders,
        "bom_component_po_receipts": po_receipts,
        "bom_component_po_exceptions": po_exceptions,
    }


def rolling_usage(inventory: pd.DataFrame, usage: pd.DataFrame) -> pd.DataFrame:
    """Attach a 12-month rolling usage estimate to each inventory date.

    Usage is already aggregated weekly in SQL. The calculation is performed
    on the smaller weekly dataset instead of the raw usage fact table.
    """
    result = inventory.copy()
    result["Date"] = pd.to_datetime(result["Date"])
    if usage.empty:
        result["DemandQty12M"] = np.nan
        result["DailyDemand12M"] = np.nan
        result["DailyDemandStdDev12M"] = np.nan
        result["DemandWeeks12M"] = np.nan
        result["DemandDataThrough"] = pd.NaT
        return result

    usage = usage.copy()
    usage["UsageWeek"] = pd.to_datetime(usage["UsageWeek"])
    usage = usage.rename(columns={"SKU Number": "item_nbr", "Branch Code": "plant_cd"})
    usage["UsageQty"] = pd.to_numeric(usage["UsageQty"], errors="coerce").fillna(0)

    rows: list[pd.DataFrame] = []
    for key, inv_group in result.groupby(KEYS, sort=False, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        mask = np.ones(len(usage), dtype=bool)
        for col, value in zip(KEYS, key):
            mask &= usage[col].eq(value).to_numpy()
        use_group = usage.loc[mask, ["UsageWeek", "UsageQty"]].copy()
        dates = pd.DatetimeIndex(inv_group["Date"].unique())
        if use_group.empty:
            out = inv_group.copy()
            out["DemandQty12M"] = 0.0
            out["DailyDemand12M"] = 0.0
            out["DailyDemandStdDev12M"] = 0.0
            out["DemandWeeks12M"] = 0
            out["DemandDataThrough"] = pd.NaT
            rows.append(out)
            continue

        use_group = (
            use_group.groupby("UsageWeek", as_index=True)["UsageQty"]
            .sum()
            .sort_index()
        )
        full_dates = use_group.index.union(dates).sort_values()
        series = use_group.reindex(full_dates, fill_value=0.0)
        rolling = series.rolling("365D", closed="both")
        demand = rolling.sum()
        weeks = (series.gt(0).astype(int)).rolling("365D", closed="both").sum()

        # Usage is available at weekly grain. Convert weekly demand to an
        # average daily amount before calculating its rolling standard
        # deviation. Resampling inserts zero-demand weeks so intermittent
        # demand is represented in the variability measure.
        weekly = use_group.resample(
            "7D", origin=use_group.index.min()
        ).sum()
        daily_usage = weekly / 7.0
        daily_demand_std = daily_usage.rolling(
            "365D", closed="both", min_periods=2
        ).std()
        observed = pd.Series(series.index, index=series.index).where(
            series.gt(0)
        ).ffill()

        out = inv_group.copy().set_index("Date")
        out["DemandQty12M"] = demand.reindex(out.index).ffill().fillna(0.0)
        out["DemandWeeks12M"] = weeks.reindex(out.index).ffill().fillna(0).astype(int)
        out["DailyDemandStdDev12M"] = (
            daily_demand_std.reindex(out.index).ffill().fillna(0.0)
        )
        out["DemandDataThrough"] = observed.reindex(out.index).ffill()
        days = (out.index - out.index.to_period("M").to_timestamp()).days + 1
        # Use the exact elapsed days for daily demand; the rolling window is
        # 365 days, which is the practical equivalent of the SQL 12-month window.
        out["DailyDemand12M"] = out["DemandQty12M"] / 365.0
        rows.append(out.reset_index())

    return pd.concat(rows, ignore_index=True)


def rolling_lifr(inventory: pd.DataFrame, lifr: pd.DataFrame) -> pd.DataFrame:
    result = inventory.copy()
    result["Date"] = pd.to_datetime(result["Date"])
    result["LIFR_3M"] = np.nan
    result["LIFR_Total_Lines_3M"] = np.nan
    if lifr.empty:
        return result

    lifr = lifr.copy()
    lifr["CaptureDate"] = pd.to_datetime(lifr["CaptureDate"])
    lifr = lifr.rename(columns={"SKU Number": "item_nbr", "Branch Code": "plant_cd"})

    # The SQL extract is already aggregated, but group once here so the
    # rolling step remains correct if multiple source rows share a date. Keep
    # a keyed lookup rather than scanning the full LIFR frame for every
    # inventory group.
    lifr = (
        lifr.groupby(KEYS + ["CaptureDate"], as_index=False, dropna=False)[
            ["TotalNoLines", "TotalFilledLines"]
        ]
        .sum()
    )
    lifr_by_key = {
        key if isinstance(key, tuple) else (key,): group
        for key, group in lifr.groupby(KEYS, sort=False, dropna=False)
    }
    for key, inv_group in result.groupby(KEYS, sort=False, dropna=False):
        key_tuple = key if isinstance(key, tuple) else (key,)
        l = lifr_by_key.get(key_tuple)
        if l is None or l.empty:
            continue
        l = l.set_index("CaptureDate")[["TotalNoLines", "TotalFilledLines"]]
        dates = pd.DatetimeIndex(inv_group["Date"].unique())
        full_dates = l.index.union(dates).sort_values()
        l = l.reindex(full_dates, fill_value=0)
        roll = l.rolling("90D", closed="both").sum()
        idx = inv_group["Date"]
        lines = roll["TotalNoLines"].reindex(idx).ffill()
        filled = roll["TotalFilledLines"].reindex(idx).ffill()
        result.loc[inv_group.index, "LIFR_Total_Lines_3M"] = lines.to_numpy()
        result.loc[inv_group.index, "LIFR_3M"] = (
            filled.div(lines.replace(0, np.nan)).mul(100).to_numpy()
        )
    return result


def effective_safety_stock(inventory: pd.DataFrame, changes: pd.DataFrame) -> pd.DataFrame:
    result = inventory.copy()
    result["Safety Stock"] = result["Master Safety Stock"]
    if changes.empty:
        return result

    changes = changes.copy()
    changes["CaptureDate"] = pd.to_datetime(
        changes["CaptureDateKey"].astype("Int64").astype(str), format="%Y%m%d", errors="coerce"
    )
    changes = changes.rename(columns={"SKU Number": "item_nbr", "Branch Code": "plant_cd"})
    changes = changes.dropna(subset=["CaptureDate"]).sort_values(KEYS + ["CaptureDate"])

    for key, inv_group in result.groupby(KEYS, sort=False, dropna=False):
        key_tuple = key if isinstance(key, tuple) else (key,)
        mask = np.ones(len(changes), dtype=bool)
        for col, value in zip(KEYS, key_tuple):
            mask &= changes[col].eq(value).to_numpy()
        c = changes.loc[mask].sort_values("CaptureDate")
        if c.empty:
            continue
        dates = c["CaptureDate"].to_numpy(dtype="datetime64[ns]")
        inv_dates = inv_group["Date"].to_numpy(dtype="datetime64[ns]")
        positions = np.searchsorted(dates, inv_dates, side="right") - 1
        first_prior = c.iloc[0]["PriorValue"]
        values = np.where(
            positions >= 0,
            c["NewValue"].to_numpy()[np.maximum(positions, 0)],
            first_prior,
        )
        result.loc[inv_group.index, "Safety Stock"] = values
    return result


def build_dataset(settings: Settings) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    started = time.perf_counter()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    start = pd.Timestamp(settings.start_date)
    usage_start = (start - pd.DateOffset(months=12)).strftime("%Y%m%d")
    lifr_start = (start - pd.DateOffset(months=3)).strftime("%Y%m%d")
    start_key = start.strftime("%Y%m%d")
    lead_time_start = pd.Timestamp(settings.lead_time_start_date)
    lead_time_start_key = lead_time_start.strftime("%Y%m%d")
    lead_time_start_date = lead_time_start.strftime("%Y-%m-%d")

    progress(
        "Refresh scope: "
        f"platform={settings.platform}, inventory_type={settings.inventory_type}, "
        f"scope limit={settings.scope_limit or 'all'}, "
        f"SKU filters={len(settings.sku_filter) or 'all'}, "
        f"branch filters={len(settings.branch_filter) or 'all'}"
    )
    progress(
        f"History dates: inventory from {start:%Y-%m-%d}; "
        f"WO/PO lead times from {lead_time_start_date}"
    )

    with dataload() as connection:
        progress("MIDB connection established")
        inventory = read_sql(
            connection,
            render_scoped_sql(INVENTORY_SQL, settings),
            scope_params(settings, start_key),
            "Inventory extract",
        )
        usage = read_sql(
            connection,
            render_scoped_sql(USAGE_SQL, settings),
            scope_params(settings, usage_start),
            "Usage extract",
        )
        changes = read_sql(
            connection,
            render_scoped_sql(SAFETY_STOCK_SQL, settings),
            scope_params(settings),
            "Safety-stock change extract",
        )
        lifr = read_sql(
            connection,
            render_scoped_sql(LIFR_SQL, settings),
            scope_params(settings, lifr_start),
            "LIFR extract",
        )
        wo_start = read_sql(
            connection,
            render_scoped_sql(WO_START_SQL, settings),
            scope_params(settings, lead_time_start_key),
            "WO start-date extract",
        )
        capture_end = read_sql(
            connection,
            render_scoped_sql(CAPTURE_END_SQL, settings),
            scope_params(settings, lead_time_start_key),
            "Inventory capture end-date extract",
        )
        po_orders = read_sql(
            connection,
            render_scoped_sql(PO_ORDER_SQL, settings),
            scope_params(settings, lead_time_start_date),
            "PO order-date extract",
        )
        po_receipts = read_sql(
            connection,
            render_scoped_sql(PO_RECEIPT_SQL, settings),
            scope_params(settings),
            "PO receipt-date extract",
        )
        bom_raw = build_bom_dataset(connection, settings, inventory) if settings.include_bom else {}

    progress("All SQL extracts finished")
    progress("Joining WO starts to first qualifying inventory captures")
    wo_lead_detail, wo_exceptions = combine_lead_time(wo_start, capture_end)
    progress(
        f"WO lead-time join finished; {len(wo_lead_detail):,} matched WOs; "
        f"{len(wo_exceptions):,} excluded WOs retained for review"
    )
    progress("Joining PO order and receipt dates in Python")
    po_lead_detail = combine_po_lead_time(po_orders, po_receipts)
    progress(f"PO lead-time join finished; {len(po_lead_detail):,} matched PO lines")
    progress("Checking PO lead-time outliers by SKU/source/branch")
    po_lead_detail = check_po_lead_time_outliers(
        po_lead_detail,
        multiplier=settings.po_iqr_multiplier,
        min_records=settings.po_iqr_min_records,
        min_buffer_days=settings.po_iqr_min_buffer_days,
    )
    po_exceptions = po_lead_detail.loc[po_lead_detail["PO Lead Time Outlier"]].copy()
    checked_po_groups = len(po_lead_detail.loc[po_lead_detail["PO IQR Checked"], LEAD_KEYS].drop_duplicates())
    progress(
        f"PO IQR check finished; {checked_po_groups:,} SKU/branch groups checked; "
        f"{len(po_exceptions):,} outlier lines excluded "
        f"from statistics; {len(po_lead_detail) - len(po_exceptions):,} retained"
    )
    supply_profile = inventory.rename(
        columns={"item_nbr": "SKU Number", "plant_cd": "Branch Code"}
    )[
        [
            *LEAD_KEYS,
            "Internal Supplier",
            "Alternate Supplier ID",
            "Transit Avg Days",
            "Transit 95p Days",
            "Transit StdDev Days",
        ]
    ].drop_duplicates(LEAD_KEYS)
    stats, lead_detail = select_lead_time_stats(
        wo_lead_detail,
        po_lead_detail,
        supply_profile,
    )
    source_counts = stats["Lead Time Source"].fillna("None").value_counts()
    progress(
        f"Selected lead-time statistics for {len(stats):,} SKU/branch rows "
        f"({source_counts.get('PO', 0):,} PO, "
        f"{source_counts.get('WO', 0):,} WO, "
        f"{source_counts.get('Internal Transit', 0):,} internal transit)"
    )
    inventory["Date"] = pd.to_datetime(inventory["Date"])
    progress("Applying historical effective safety stock")
    inventory = effective_safety_stock(inventory, changes)
    progress("Calculating rolling demand")
    inventory = rolling_usage(inventory, usage)
    progress("Calculating rolling 3-month LIFR")
    inventory = rolling_lifr(inventory, lifr)

    inventory = inventory.merge(
        stats,
        how="left",
        left_on=["SKU Source", "item_nbr", "plant_cd"],
        right_on=LEAD_KEYS,
    ).drop(columns=["SKU Number", "Branch Code"], errors="ignore")

    progress("Calculating safety-stock review metrics")
    avg_lead_time = pd.to_numeric(
        inventory["Avg Lead Time Days"], errors="coerce"
    )
    daily_demand = pd.to_numeric(
        inventory["DailyDemand12M"], errors="coerce"
    )
    daily_demand_std = pd.to_numeric(
        inventory["DailyDemandStdDev12M"], errors="coerce"
    ).fillna(0.0)
    lead_time_std = pd.to_numeric(
        inventory["Lead Time StdDev Days"], errors="coerce"
    )

    # For independent demand and lead-time variation, the variance of demand
    # during lead time is:
    #   AvgLT * sigma_daily_demand^2
    #   + AvgDailyDemand^2 * sigma_lead_time^2
    demand_during_lead_time_variance = (
        avg_lead_time * daily_demand_std.pow(2)
        + daily_demand.pow(2) * lead_time_std.pow(2)
    )
    demand_during_lead_time_std = np.sqrt(
        demand_during_lead_time_variance.clip(lower=0)
    )
    inventory["Calculated Safety Stock Variability 97"] = (
        settings.service_level_z
        * demand_during_lead_time_std
    )
    inventory["Calculated Safety Stock Variability 99"] = (
        settings.service_level_99_z
        * demand_during_lead_time_std
    )
    transit_95p_days = pd.to_numeric(
        inventory["Transit 95p Days"], errors="coerce"
    )
    inventory["Internal Transit Coverage Days"] = np.where(
        inventory["Lead Time Source"].eq("Internal Transit"),
        transit_95p_days,
        0.0,
    )
    inventory["Internal Transit Lead Time Demand"] = (
        inventory["Internal Transit Coverage Days"] * daily_demand
    )
    inventory["Calculated Safety Stock 97"] = (
        inventory["Calculated Safety Stock Variability 97"]
        + inventory["Internal Transit Lead Time Demand"]
    )
    inventory["Calculated Safety Stock 99"] = (
        inventory["Calculated Safety Stock Variability 99"]
        + inventory["Internal Transit Lead Time Demand"]
    )
    inventory["Safety Stock Excess Units"] = (
        inventory["Safety Stock"] - inventory["Calculated Safety Stock 97"]
    )
    inventory["Safety Stock Value PMAR"] = (
        inventory["Safety Stock"] * inventory["Unit Cost"]
    )
    inventory["Calculated Safety Stock 97 Value PMAR"] = (
        inventory["Calculated Safety Stock 97"] * inventory["Unit Cost"]
    )
    inventory["Calculated Safety Stock 99 Value PMAR"] = (
        inventory["Calculated Safety Stock 99"] * inventory["Unit Cost"]
    )
    inventory["Excess Safety Stock Value PMAR"] = (
        inventory["Safety Stock Excess Units"] * inventory["Unit Cost"]
    )
    inventory["Safety Stock Ratio"] = inventory["Safety Stock"] / inventory[
        "Calculated Safety Stock 97"
    ].replace(0, np.nan)
    inventory["DOH_Available"] = inventory["qty_available"] / inventory[
        "DailyDemand12M"
    ].replace(0, np.nan)
    inventory["DOH_OnHand"] = inventory["qty_on_hand"] / inventory[
        "DailyDemand12M"
    ].replace(0, np.nan)
    inventory["Safety Stock Review"] = (
        (inventory["Safety Stock Ratio"] >= 2)
        & (inventory["LIFR_3M"] >= 97)
        & (inventory["LIFR_Total_Lines_3M"] >= 30)
        & (
            (inventory["Lead Time Sample Size"] >= 30)
            | (
                inventory["Lead Time Source"].eq("Internal Transit")
                & inventory["Lead Time StdDev Days"].notna()
            )
        )
    )

    progress(f"Applying minimum {settings.min_lead_time_records} usable PO/WO lead-time records for calculated SS")
    inventory = apply_lead_time_minimum(inventory, settings.min_lead_time_records, copy=False)
    progress("Explaining calculated safety-stock increases")
    inventory = add_safety_stock_reasons(inventory, copy=False)
    raw = {
        "usage_weekly": usage,
        "safety_stock_changes": changes,
        "lifr_history": lifr,
        "lead_time_detail": lead_detail,
        "lead_time_stats": stats,
        "wo_start_dates": wo_start,
        "wo_capture_end_dates": capture_end,
        "wo_lead_time_exceptions": wo_exceptions,
        "po_orders": po_orders,
        "po_receipts": po_receipts,
        "po_lead_time_detail": po_lead_detail,
        "po_lead_time_exceptions": po_exceptions,
        **bom_raw,
    }
    progress(
        f"Dataset build finished: {len(inventory):,} history rows; "
        f"{time.perf_counter() - started:,.1f} seconds total"
    )
    return inventory, raw


def write_raw_outputs(settings: Settings, raw: dict[str, pd.DataFrame]) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    for name, frame in raw.items():
        progress(f"Writing {name}.parquet: {len(frame):,} rows")
        frame.to_parquet(settings.data_dir / f"{name}.parquet", index=False)
        if name.endswith("_exceptions"):
            progress(f"Writing {name}.csv")
            frame.to_csv(settings.data_dir / f"{name}.csv", index=False)


def write_bom_metadata(settings: Settings, raw: dict[str, pd.DataFrame], fg_metadata: dict) -> None:
    metadata = {
        "platform": fg_metadata.get("platform", settings.platform),
        "fg_refreshed_at_utc": fg_metadata.get("refreshed_at_utc"),
        "lead_time_start_date": settings.lead_time_start_date,
        "bom_rows": len(raw["bom_components"]),
        "component_keys": len(raw["bom_component_lead_time_stats"]),
        "po_iqr_multiplier": settings.po_iqr_multiplier,
        "po_iqr_min_records": settings.po_iqr_min_records,
        "po_iqr_min_buffer_days": settings.po_iqr_min_buffer_days,
        "refreshed_at_utc": pd.Timestamp.utcnow().isoformat(),
    }
    (settings.data_dir / "bom_refresh_metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")


def refresh_bom_only(settings: Settings) -> None:
    progress("BOM-only refresh: reading saved FG scope")
    current = pd.read_parquet(settings.data_dir / "current.parquet")
    metadata_path = settings.data_dir / "refresh_metadata.json"
    fg_metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    with dataload() as connection:
        raw = build_bom_dataset(connection, settings, current)
    write_raw_outputs(settings, raw)
    write_bom_metadata(settings, raw, fg_metadata)
    progress("BOM-only refresh complete; FG inventory, demand, LIFR, and safety-stock extracts preserved")


def write_outputs(settings: Settings, history: pd.DataFrame, raw: dict[str, pd.DataFrame]) -> None:
    progress(f"Writing outputs to {settings.data_dir}")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    history = history.sort_values(["item_nbr", "plant_cd", "Date"])
    history.to_parquet(settings.data_dir / "history.parquet", index=False)

    latest = history.sort_values("Date").groupby(
        ["item_nbr", "plant_cd"], as_index=False, group_keys=False
    ).tail(1)
    latest.to_parquet(settings.data_dir / "current.parquet", index=False)

    write_raw_outputs(settings, raw)

    metadata = {
        "platform": settings.platform,
        "start_date": settings.start_date,
        "lead_time_start_date": settings.lead_time_start_date,
        "service_level_97_z": settings.service_level_z,
        "service_level_99_z": settings.service_level_99_z,
        "minimum_lead_time_records": settings.min_lead_time_records,
        "safety_stock_reason_method": "variance_share_with_configured_lead_time_reference_v1",
        "history_rows": int(len(history)),
        "current_rows": int(len(latest)),
        "bom_included": "bom_components" in raw,
        "wo_lead_time_method": "first_qualifying_inventory_capture",
        "wo_lead_time_exception_rows": len(raw.get("wo_lead_time_exceptions", [])),
        "po_lead_time_outlier_rows": len(raw.get("po_lead_time_exceptions", [])),
        "po_lead_time_outlier_rule": {
            "method": "upper_iqr_with_median_buffer",
            "multiplier": settings.po_iqr_multiplier,
            "minimum_records": settings.po_iqr_min_records,
            "minimum_buffer_days": settings.po_iqr_min_buffer_days,
            "source_selection_count_basis": "all_valid_matched_po_lines",
        },
        "refreshed_at_utc": pd.Timestamp.utcnow().isoformat(),
    }
    (settings.data_dir / "refresh_metadata.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )
    if "bom_components" in raw:
        write_bom_metadata(settings, raw, metadata)
    progress("Output writing complete")


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh Inventory Control Tower extracts")
    parser.add_argument("--start-date", help="Override inventory history ICT_START_DATE, e.g. 2025-11-29")
    parser.add_argument(
        "--lead-time-start-date",
        help="Override WO/PO history ICT_LEAD_TIME_START_DATE, e.g. 2025-01-01",
    )
    parser.add_argument("--bom-only", action="store_true", help="Refresh BOM/component data using the saved FG scope without rerunning inventory, demand, or LIFR")
    args = parser.parse_args()
    progress("Inventory Control Tower refresh started")
    settings = Settings.from_env()
    if args.start_date:
        settings = Settings(**{**settings.__dict__, "start_date": args.start_date})
    if args.lead_time_start_date:
        settings = Settings(**{**settings.__dict__, "lead_time_start_date": args.lead_time_start_date})
    try:
        if args.bom_only:
            refresh_bom_only(settings)
            return
        history, raw = build_dataset(settings)
        write_outputs(settings, history, raw)
        progress(f"Refresh complete. Wrote {len(history):,} history rows.")
    except Exception as exc:
        progress(f"Refresh failed: {type(exc).__name__}: {exc}")
        raise


if __name__ == "__main__":
    main()
