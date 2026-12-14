"""Pure transformations for component scope, master data, and BOM reporting."""

from __future__ import annotations

import numpy as np
import pandas as pd


LEAD_KEYS = ["SKU Source", "SKU Number", "Branch Code"]
SCOPE_KEYS = ["SKU Source", "Source System ID", "SKU Number", "Branch Code"]
BOM_COLUMNS = [
    "SKU Source", "Source System ID", "Branch Code", "Top Level SKU Number",
    "Parent SKU Number", "Component SKU Number", "Variable Standard Quantity",
    "Fixed Standard Quantity", "BOM Level",
]
MASTER_COLUMNS = [*SCOPE_KEYS, "SKU Name", "Inventory Type", "Safety Stock"]
STAT_COLUMNS = [
    "Lead Time Source", "Avg Lead Time Days", "Lead Time StdDev Days",
    "Lead Time Sample Size", "WO Lead Time Sample Size", "PO Lead Time Sample Size",
    "PO Lead Time Raw Sample Size", "PO Lead Time Outlier Count", "PO Lead Time IQR Checked",
]


def normalize_keys(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    result = frame.copy()
    for column in columns:
        result[column] = result[column].astype("string").str.strip().replace("", pd.NA)
    return result


def fg_scope(inventory: pd.DataFrame) -> pd.DataFrame:
    result = inventory.rename(columns={"item_nbr": "SKU Number", "plant_cd": "Branch Code"})
    result = normalize_keys(result.reindex(columns=SCOPE_KEYS), SCOPE_KEYS)
    return result.dropna(subset=SCOPE_KEYS).drop_duplicates().reset_index(drop=True)


def component_scope(structure: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Do not filter component type, safety stock, status, or platform."""
    keys = structure.rename(columns={"Component SKU Number": "SKU Number"})
    keys = normalize_keys(keys.reindex(columns=SCOPE_KEYS), SCOPE_KEYS)
    keys = keys.dropna(subset=SCOPE_KEYS).drop_duplicates().reset_index(drop=True)
    # PO orders have no Source System ID column. Ambiguous ERP mappings must
    # remain visible, but cannot safely be combined into one PO/WO population.
    ambiguous = keys.duplicated(LEAD_KEYS, keep=False)
    return keys.loc[~ambiguous].copy(), keys.loc[ambiguous].copy()


def attach_source_system(frame: pd.DataFrame, scope: pd.DataFrame) -> pd.DataFrame:
    result = frame.drop(columns=["Source System ID"], errors="ignore")
    return result.merge(scope, on=LEAD_KEYS, how="left", validate="many_to_one")


def build_component_report(
    structure: pd.DataFrame,
    master: pd.DataFrame,
    stats: pd.DataFrame,
    ambiguous_scope: pd.DataFrame,
) -> pd.DataFrame:
    structure = normalize_keys(structure.reindex(columns=BOM_COLUMNS), [
        "SKU Source", "Source System ID", "Branch Code", "Top Level SKU Number",
        "Parent SKU Number", "Component SKU Number",
    ])
    master = normalize_keys(master.reindex(columns=MASTER_COLUMNS), SCOPE_KEYS).drop_duplicates()
    counts = master.groupby(SCOPE_KEYS, dropna=False).size().rename("Component Master Record Count").reset_index()
    unique_master = master.loc[~master.duplicated(SCOPE_KEYS, keep=False)].copy()
    lookup = counts.merge(unique_master, on=SCOPE_KEYS, how="left", validate="one_to_one")
    lookup = lookup.rename(columns={"SKU Number": "Component SKU Number", "SKU Name": "Component SKU Name"})
    edge_keys = ["SKU Source", "Source System ID", "Component SKU Number", "Branch Code"]
    result = structure.merge(lookup, on=edge_keys, how="left", validate="many_to_one")
    result["Component Master Status"] = np.select(
        [result["Component Master Record Count"].gt(1), result["Component Master Record Count"].eq(1)],
        ["Conflicting master records", "Matched"], default="Master record missing",
    )
    stats = stats.reindex(columns=[*SCOPE_KEYS, *STAT_COLUMNS]).rename(columns={"SKU Number": "Component SKU Number"})
    result = result.merge(stats, on=edge_keys, how="left", validate="many_to_one")
    ambiguous = ambiguous_scope.rename(columns={"SKU Number": "Component SKU Number"}).copy()
    ambiguous["__ambiguous"] = True
    result = result.merge(ambiguous, on=edge_keys, how="left", validate="many_to_one")
    incomplete = result[edge_keys].isna().any(axis=1)
    mean = pd.to_numeric(result["Avg Lead Time Days"], errors="coerce")
    std = pd.to_numeric(result["Lead Time StdDev Days"], errors="coerce")
    result["Component Lead Time Status"] = np.select(
        [incomplete, result["__ambiguous"].eq(True), mean.isna(), std.isna()],
        ["Incomplete component key", "Ambiguous ERP mapping", "No matched PO/WO history", "Insufficient observations for standard deviation"],
        default="Available",
    )
    result["Component Variability Rank"] = result.groupby(
        ["SKU Source", "Source System ID", "Branch Code", "Top Level SKU Number"], dropna=False,
    )["Lead Time StdDev Days"].rank(method="dense", ascending=False)
    return result.drop(columns="__ambiguous")
