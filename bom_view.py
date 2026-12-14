from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st


@st.cache_data(ttl=900)
def load_bom_components(data_dir: str, version: int, item: str, sku_source: str):
    return pd.read_parquet(
        Path(data_dir) / "bom_components.parquet",
        filters=[("Top Level SKU Number", "=", item), ("SKU Source", "=", sku_source)],
    )


@st.cache_data(ttl=900)
def load_component_history(data_dir: str, version: int, sku: str, branch: str, system: str, sku_source: str):
    return pd.read_parquet(
        Path(data_dir) / "bom_component_lead_time_detail.parquet",
        filters=[("SKU Number", "=", sku), ("Branch Code", "=", branch),
                 ("Source System ID", "=", system), ("SKU Source", "=", sku_source)],
    )


@st.cache_data(ttl=900)
def load_bom_order_history(data_dir: str, version: int, components: tuple[str, ...], branch: str, system: str, sku_source: str):
    return pd.read_parquet(
        Path(data_dir) / "bom_component_lead_time_detail.parquet",
        filters=[("SKU Number", "in", list(components)), ("Branch Code", "=", branch),
                 ("Source System ID", "=", system), ("SKU Source", "=", sku_source)],
    )


def component_order_table(history: pd.DataFrame, components: pd.DataFrame, top_level_sku: str) -> pd.DataFrame:
    """Format matched orders once per observation, independent of BOM paths."""
    keys = ["SKU Source", "Source System ID", "Branch Code", "SKU Number"]
    context = components[[
        "SKU Source", "Source System ID", "Branch Code", "Component SKU Number",
        "Component SKU Name", "Lead Time Source",
    ]].rename(columns={"Component SKU Number": "SKU Number", "Lead Time Source": "Selected Lead Time Source"}).drop_duplicates()
    orders = history.merge(context, on=keys, how="left", validate="many_to_one")
    orders["Top Level SKU Number"] = top_level_sku
    orders["Order Type"] = orders["Lead Time Source"]
    is_wo = orders["Order Type"].eq("WO")
    empty = pd.Series(pd.NA, index=orders.index)
    orders["Order Number"] = orders.get("WO Number", empty).where(is_wo, orders.get("PO Number", empty)).astype("string")
    orders["PO Line"] = orders.get("PO Line", empty).astype("string")
    orders["Order / WO Start Date"] = pd.to_datetime(
        orders.get("WO Start Date", empty).where(is_wo, orders.get("order_date", empty)), errors="coerce"
    )
    orders["Receipt / First Capture Date"] = pd.to_datetime(
        orders.get("WO End Date", empty).where(is_wo, orders.get("receipt_date", empty)), errors="coerce"
    )
    orders["PO Outlier"] = ~is_wo & orders.get("PO Lead Time Outlier", empty).eq(True)
    orders["Used in Selected Statistics"] = (
        orders["Order Type"].eq(orders["Selected Lead Time Source"])
        & ~orders["PO Outlier"]
    ).fillna(False)
    orders = orders.rename(columns={"SKU Number": "Component SKU Number"})
    columns = [
        "Top Level SKU Number", "Component SKU Number", "Component SKU Name",
        "Branch Code", "Source System ID", "Order Type", "Order Number", "PO Line",
        "Order / WO Start Date", "Receipt / First Capture Date", "Lead Time Days",
        "Selected Lead Time Source", "Used in Selected Statistics", "PO Outlier",
        "PO IQR Checked", "PO IQR Upper Limit Days", "Outlier Reason",
    ]
    return orders.reindex(columns=columns).sort_values(
        ["Component SKU Number", "Receipt / First Capture Date", "Order Type", "Order Number"],
        ascending=[True, False, True, True], na_position="last",
    ).reset_index(drop=True)


def render_component_history_chart(detail: pd.DataFrame):
    detail = detail.copy()
    empty_dates = pd.Series(pd.NaT, index=detail.index)
    detail["Completion Date"] = pd.to_datetime(detail.get("WO End Date", empty_dates)).fillna(
        pd.to_datetime(detail.get("receipt_date", empty_dates))
    )
    detail["Outlier"] = detail.get("PO Lead Time Outlier", pd.Series(False, index=detail.index)).eq(True)
    order = detail.get("WO Number", pd.Series(index=detail.index, dtype=object))
    detail["Order Reference"] = order.where(detail["Lead Time Source"].eq("WO"), detail.get("PO Number"))
    fig = go.Figure()
    for source, flagged, label, symbol in (
        ("WO", False, "WO", "circle"),
        ("PO", False, "PO retained", "diamond"),
        ("PO", True, "PO outlier — excluded", "x"),
    ):
        series = detail.loc[detail["Lead Time Source"].eq(source) & detail["Outlier"].eq(flagged)].sort_values("Completion Date")
        if not series.empty:
            fig.add_trace(go.Scatter(
                x=series["Completion Date"], y=series["Lead Time Days"], name=label,
                mode="markers", marker={"symbol": symbol}, customdata=series[["Order Reference"]],
                hovertemplate="%{x|%Y-%m-%d}<br>%{y} days<br>Order %{customdata[0]}<extra>%{fullData.name}</extra>",
            ))
    fig.update_layout(xaxis_title="WO capture / PO receipt date", yaxis_title="Lead time (calendar days)")
    fig.update_yaxes(rangemode="tozero")
    st.plotly_chart(fig, use_container_width=True)


def render_bom_review(data_dir: Path, item: str, branch: str, sku_source: str, fg_refreshed_at: str | None):
    st.subheader("BOM component lead-time review")
    files = [data_dir / name for name in (
        "bom_components.parquet", "bom_component_lead_time_detail.parquet", "bom_refresh_metadata.json",
    )]
    if not all(path.exists() for path in files):
        st.info("Build the BOM analysis with `python refresh.py --bom-only`.")
        return
    metadata = json.loads(files[2].read_text())
    if metadata.get("fg_refreshed_at_utc") != fg_refreshed_at:
        st.info("The FG data changed since the BOM refresh. Run `python refresh.py --bom-only` to align the component analysis.")
        return
    subset = load_bom_components(str(data_dir), files[0].stat().st_mtime_ns, item, sku_source).copy()
    if subset.empty:
        st.info(f"No BOM was found for {item} in the extracted BOM data.")
        return
    subset[["Branch Code", "Source System ID"]] = subset[["Branch Code", "Source System ID"]].fillna("")
    variants = list(subset[["Branch Code", "Source System ID"]].drop_duplicates().sort_values(["Branch Code", "Source System ID"]).itertuples(index=False, name=None))
    preferred = next((i for i, value in enumerate(variants) if value[0] == branch), 0)
    bom_branch, system = st.selectbox(
        "BOM branch / source system", variants, index=preferred,
        format_func=lambda value: f"{value[0] or 'Unknown branch'} | {value[1] or 'Unknown ERP'}",
        key=f"bom_branch_{sku_source}_{item}_{branch}",
    )
    subset = subset.loc[subset["Branch Code"].eq(bom_branch) & subset["Source System ID"].eq(system)]
    subset = subset.sort_values(
        ["Lead Time StdDev Days", "BOM Level", "Parent SKU Number", "Component SKU Number"],
        ascending=[False, True, True, True], na_position="last",
    )
    st.caption(
        f"FG planning branch: {branch} | BOM/component branch: {bom_branch or 'unknown'} | "
        f"Component WO/PO history from {metadata.get('lead_time_start_date', 'unknown')}"
    )
    st.caption("Ranked by observed component lead-time standard deviation. Confirming causes requires material-availability and WO timing evidence.")
    columns = [
        "Top Level SKU Number", "Parent SKU Number", "Component SKU Number", "Component SKU Name",
        "Branch Code", "Source System ID", "Variable Standard Quantity", "Fixed Standard Quantity",
        "BOM Level", "Inventory Type", "Safety Stock", "Lead Time Source",
        "Avg Lead Time Days", "Lead Time StdDev Days", "Lead Time Sample Size",
        "WO Lead Time Sample Size", "PO Lead Time Raw Sample Size", "PO Lead Time Sample Size",
        "PO Lead Time Outlier Count", "PO Lead Time IQR Checked", "Component Variability Rank",
        "Component Master Status", "Component Lead Time Status",
    ]
    st.dataframe(subset[columns], use_container_width=True, hide_index=True)
    st.download_button(
        "Download BOM component analysis", subset[columns].to_csv(index=False).encode("utf-8"),
        file_name=f"bom_{item}_{bom_branch}.csv", mime="text/csv",
        key=f"bom_download_{sku_source}_{item}_{branch}_{bom_branch}_{system}",
    )
    choices = subset["Component SKU Number"].dropna().astype(str).drop_duplicates().tolist()
    if not choices:
        return
    component = st.selectbox(
        "Component lead-time history", choices,
        key=f"bom_history_{sku_source}_{item}_{branch}_{bom_branch}_{system}",
    )
    detail = load_component_history(
        str(data_dir), files[1].stat().st_mtime_ns, component, bom_branch, system, sku_source,
    ).copy()
    if detail.empty:
        st.info("No matched PO/WO history is available for this component and BOM branch.")
    else:
        render_component_history_chart(detail)

    st.subheader("Component PO and WO orders")
    show_all = st.checkbox(
        "Show orders for all components in this BOM", value=False,
        key=f"bom_all_orders_{sku_source}_{item}_{branch}_{bom_branch}_{system}",
    )
    order_history = (
        load_bom_order_history(str(data_dir), files[1].stat().st_mtime_ns, tuple(sorted(choices)), bom_branch, system, sku_source)
        if show_all else detail
    )
    orders = component_order_table(order_history, subset, item)
    st.caption(
        "Matched PO receipts and WOs with qualifying captures for the BOM branch. Both order types and PO outliers remain visible; "
        "Used in Selected Statistics identifies records included in the component's selected lead-time statistics."
    )
    st.dataframe(orders, use_container_width=True, hide_index=True)
    st.download_button(
        "Download component PO and WO orders", orders.to_csv(index=False).encode("utf-8"),
        file_name=f"bom_orders_{item}_{bom_branch}_{'all' if show_all else component}.csv", mime="text/csv",
        key=f"bom_orders_download_{sku_source}_{item}_{branch}_{bom_branch}_{system}",
    )
    st.caption(f"BOM/component refresh: {metadata.get('refreshed_at_utc', 'unknown')}")
