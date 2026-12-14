from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from bom_view import render_bom_review
from safety_stock_reasons import CONTRIBUTIONS, add_safety_stock_reasons
from safety_stock_eligibility import apply_lead_time_minimum
from config import Settings

ROOT = Path(__file__).resolve().parent
st.set_page_config(page_title="Inventory Control Tower", layout="wide")
DATA_DIR = Path(st.sidebar.text_input("Data directory", str(ROOT / "data")))
MIN_LEAD_TIME_RECORDS = Settings.from_env().min_lead_time_records


@st.cache_data(ttl=900)
def load_data(
    data_dir: str,
    extract_versions: tuple[int, int],
    minimum_records: int,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Reload cached data when either saved extract changes."""
    path = Path(data_dir)
    current = pd.read_parquet(path / "current.parquet")
    history = pd.read_parquet(path / "history.parquet")
    metadata_path = path / "refresh_metadata.json"
    metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    for frame in (current, history):
        frame["Date"] = pd.to_datetime(frame["Date"])
    current = add_safety_stock_reasons(apply_lead_time_minimum(current, minimum_records))
    return current, history, metadata


st.title("Inventory Control Tower")
st.caption("Candidate safety-stock review with historical support")

try:
    extract_versions = (
        (DATA_DIR / "current.parquet").stat().st_mtime_ns,
        (DATA_DIR / "history.parquet").stat().st_mtime_ns,
    )
    current, history, metadata = load_data(str(DATA_DIR), extract_versions, MIN_LEAD_TIME_RECORDS)
except FileNotFoundError:
    st.error("No extracts found. Run `python refresh.py` first.")
    st.stop()

with st.sidebar:
    st.subheader("Filters")
    skus = sorted(current["item_nbr"].dropna().astype(str).unique())
    sku_filter = st.multiselect("SKU", skus)
    branches = sorted(current["plant_cd"].dropna().unique())
    branch = st.multiselect("Branch", branches)
    hub_spoke = st.multiselect(
        "Location type",
        sorted(current["hub_spoke"].dropna().unique()),
    )
    comparison = st.selectbox("Safety-stock comparison", [
        "Safety-stock ratio", "Calculated 97% above current", "Calculated 99% above current",
        "Insufficient lead-time data",
    ])
    increase_view = comparison != "Safety-stock ratio"
    min_ratio = st.slider("Minimum safety-stock ratio", 0.0, 10.0, 2.0, 0.1, disabled=increase_view)
    only_review = st.checkbox("Review candidates only", value=False, disabled=increase_view)

filtered = current.copy()
if sku_filter:
    filtered = filtered[filtered["item_nbr"].astype(str).isin(sku_filter)]
if branch:
    filtered = filtered[filtered["plant_cd"].isin(branch)]
if hub_spoke:
    filtered = filtered[filtered["hub_spoke"].isin(hub_spoke)]
bom_fg_scope = filtered.copy()
if comparison == "Insufficient lead-time data":
    filtered = filtered[~filtered["Lead Time SS Eligible"]]
elif increase_view:
    comparison_level = 97 if comparison == "Calculated 97% above current" else 99
    filtered = filtered[filtered[f"Safety Stock Increase Units {comparison_level}"].gt(0)]
else:
    filtered = filtered[filtered["Safety Stock Ratio"].fillna(0) >= min_ratio]
    if only_review:
        filtered = filtered[filtered["Safety Stock Review"].fillna(False)]

col1, col2, col3, col4 = st.columns(4)
col1.metric("SKU / branch candidates", f"{len(filtered):,}")
col2.metric("Review flags", f"{filtered['Safety Stock Review'].fillna(False).sum():,}")
ratios = filtered["Safety Stock Ratio"].dropna()
col3.metric("Median safety-stock ratio", f"{ratios.median():.1f}x" if not ratios.empty else "—")
col4.metric("Extracted history rows", f"{len(history):,}")

display_cols = [
    "item_nbr", "SKU Name", "Planner Label", "plant_cd", "Item Pool Code", "hub_spoke", "Supply Type", "Safety Stock",
    "Supplier ID", "Alternate Supplier ID", "Primary Branch Code",
    "Internal Supplier",
    "Current Safety Stock Value PMAR",
    "Transit Avg Days", "Transit 95p Days", "Transit StdDev Days",
    "Unit Cost", "Safety Stock Value PMAR",
    "DailyDemandStdDev12M", "Calculated Safety Stock Variability 97",
    "Calculated Safety Stock Variability 99",
    "Internal Transit Coverage Days", "Internal Transit Lead Time Demand",
    "Calculated Safety Stock 97",
    "Safety Stock Increase Units 97", "Safety Stock Increase Driver 97", "Safety Stock Increase Reason 97",
    "Calculated Safety Stock 99",
    "Safety Stock Increase Units 99", "Safety Stock Increase Driver 99", "Safety Stock Increase Reason 99",
    "Safety Stock Excess Units",
    "Calculated Safety Stock 97 Value PMAR",
    "Calculated Safety Stock 99 Value PMAR",
    "Excess Safety Stock Value PMAR",
    "Safety Stock Ratio", "DailyDemand12M", "DOH_Available",
    "LIFR_3M", "LIFR_Total_Lines_3M", "Lead Time Sample Size",
    "Minimum Lead Time Records", "Lead Time SS Eligible", "Lead Time SS Status",
    "Lead Time Source", "Avg Lead Time Days", "Lead Time StdDev Days",
    "PO Lead Time Sample Size", "WO Lead Time Sample Size",
    "PO Lead Time Raw Sample Size", "PO Lead Time Outlier Count",
    "PO Lead Time IQR Checked",
    "Safety Stock Review",
]
display_cols = [c for c in display_cols if c in filtered.columns]
st.dataframe(
    filtered.sort_values("Safety Stock Ratio", ascending=False)[display_cols],
    use_container_width=True,
    hide_index=True,
)

default_bom_choice = None
if not filtered.empty:
    choices = filtered.apply(
        lambda r: f"{r['item_nbr']} | {r['plant_cd']}", axis=1
    ).tolist()
    selected = st.selectbox("Historical detail", choices)
    selected_item, selected_branch = [x.strip() for x in selected.split("|")]
    detail = history[
        (history["item_nbr"] == selected_item)
        & (history["plant_cd"] == selected_branch)
    ].sort_values("Date")
    detail = add_safety_stock_reasons(apply_lead_time_minimum(detail, MIN_LEAD_TIME_RECORDS))

    st.subheader(f"History: {selected_item} / {selected_branch}")
    if not detail.empty:
        latest = detail.iloc[-1]
        if not latest["Lead Time SS Eligible"]:
            st.info(f"Calculated safety stock unavailable: {latest['Lead Time SS Status']}.")
        has_increase = any(latest[f"Safety Stock Increase Units {level}"] > 0 for level in (97, 99))
        with st.expander("Safety-stock increase explanation", expanded=has_increase):
            if has_increase:
                for level in (97, 99):
                    reason = latest[f"Safety Stock Increase Reason {level}"]
                    if pd.notna(reason):
                        st.write(f"{level}%: {reason}")
                breakdown = pd.DataFrame([
                    {"Model driver": label, "97% units": latest[f"{column} 97"], "99% units": latest[f"{column} 99"]}
                    for column, label in CONTRIBUTIONS.items()
                ])
                st.dataframe(breakdown, use_container_width=True, hide_index=True)
                st.caption(
                    "Contributions sum to calculated safety stock, rather than the gap above the current setting. "
                    "The variability buffer is allocated by variance share. The average-lead-time contribution "
                    "uses the portion above the positive master lead-time setting; internal-transfer coverage uses the 95th percentile."
                )
            else:
                st.caption("No calculated increase is identified for this capture, or the comparison inputs are unavailable.")
    st.subheader("Inventory and Safety Stock")
    fig = go.Figure()
    unit_traces = [
        ("qty_available", "Available", "#1976D2", "solid"),
        ("qty_on_hand", "On hand", "#90A4AE", "solid"),
        ("Safety Stock", "Effective safety stock", "#1B5E20", "solid"),
        ("Calculated Safety Stock 97", "Calculated safety stock (97%)", "#43A047", "dash"),
        ("Calculated Safety Stock 99", "Calculated safety stock (99%)", "#A5D6A7", "dot"),
    ]
    for column, label, color, dash in unit_traces:
        if column in detail:
            fig.add_trace(
                go.Scatter(
                    x=detail["Date"],
                    y=detail[column],
                    name=label,
                    line={"color": color, "dash": dash},
                ),
            )
    fig.update_layout(
        yaxis_title="Units",
        xaxis_title="Date",
        hovermode="x unified",
    )
    fig.update_yaxes(rangemode="tozero")
    st.plotly_chart(fig, use_container_width=True)

    st.subheader("Days of Supply")
    doh_fig = go.Figure()
    if "DOH_Available" in detail:
        doh_fig.add_trace(
            go.Scatter(
                x=detail["Date"],
                y=detail["DOH_Available"],
                name="DOH available",
                line={"color": "#8E24AA", "dash": "solid"},
            )
        )
    doh_fig.update_layout(
        yaxis_title="Days of Supply",
        xaxis_title="Date",
        hovermode="x unified",
    )
    st.plotly_chart(doh_fig, use_container_width=True)
    selected_row = filtered.loc[
        filtered["item_nbr"].astype(str).eq(selected_item)
        & filtered["plant_cd"].astype(str).eq(selected_branch)
    ].iloc[0]
    default_bom_choice = (str(selected_row["SKU Source"]), selected_item, selected_branch)

if not bom_fg_scope.empty:
    bom_choices = list(
        bom_fg_scope[["SKU Source", "item_nbr", "plant_cd"]].astype(str)
        .drop_duplicates().sort_values(["item_nbr", "plant_cd", "SKU Source"])
        .itertuples(index=False, name=None)
    )
    preferred_bom = bom_choices.index(default_bom_choice) if default_bom_choice in bom_choices else 0
    bom_source, bom_item, bom_fg_branch = st.selectbox(
        "FG for BOM component analysis", bom_choices, index=preferred_bom,
        format_func=lambda value: f"{value[1]} | {value[2]}", key="bom_fg_selection",
    )
    st.caption("BOM review includes all FGs matching the SKU, branch and location filters.")
    render_bom_review(
        DATA_DIR, bom_item, bom_fg_branch, bom_source,
        metadata.get("refreshed_at_utc"),
    )

st.caption(
    f"Last refresh: {metadata.get('refreshed_at_utc', 'unknown')} | "
    f"Platform: {metadata.get('platform', 'unknown')}"
)
