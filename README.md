# Inventory Control Tower

The workflow extracts scoped MIDB data, calculates daily inventory and safety-stock review metrics in Python, and saves Parquet files for Streamlit. Changing a dashboard filter reads saved files; it does not query MIDB.

| Task | Command | Behavior |
| --- | --- | --- |
| Full refresh | `python refresh.py` | Extracts inventory, usage, safety-stock changes, LIFR, and WO/PO history; calculates metrics; includes BOM analysis when enabled. |
| Component refresh | `python refresh.py --bom-only` | Queries BOM/component data using the saved FG scope; preserves FG inventory and safety-stock outputs. |
| Dashboard | `streamlit run app.py` | Displays saved extracts, comparisons, historical charts, and component diagnostics. |

## Setup and connection

Run commands from the directory containing `refresh.py`, `app.py`, and this README. Dependencies are listed in `requirements.txt`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Edit `.env` before the first refresh. The copy command preserves an existing configuration.

`refresh.py:dataload()` opens the actual database connection using:

```python
pyodbc.connect(
    "Driver={SQL Server};"
    "Server=awsu1-10wp6d01p.amer.thermo.com;"
    "Database=MIDB;"
    "Trusted_Connection=yes;",
    timeout=120,
)
```

The refresh machine needs that ODBC driver, connectivity to MIDB, and Windows read access to the source tables. No temporary or permanent database tables are created. The connection timeout above is a login timeout; BOM queries have a separate statement timeout.

To change the connection, update `dataload()`. The `MSSQL_*` settings and `Settings.connection_string()` exist in `config.py`, but the current refresh does not use them to open its connection.

## Configuration and scope

`config.py:Settings.from_env()` loads `.env` beside the Python files. Existing process environment variables take precedence. Restart the Python/Streamlit process after changing `.env` so the configuration is loaded again.

The local `.env` reviewed on **2026-12-14** selects **Biosciences**, **FG**, and the top **4,000** scope keys, with inventory from **2025-11-29** and WO/PO history from **2025-01-01**. These are local settings: `config.py` falls back to `Genetic Sciences` and 5,000 keys when those variables are absent, while `.env.example` currently specifies `Clinical NGS` and 5,000. Copying the example therefore requires selecting the intended platform.

| Setting | Fallback in `config.py` | Purpose |
| --- | --- | --- |
| `ICT_PLATFORM` | `Genetic Sciences` | Platform in the product hierarchy. |
| `ICT_INVENTORY_TYPE` | `FG` | Inventory type for the primary inventory/SS scope. |
| `ICT_SCOPE_LIMIT` | `5000` | Top scope keys by current safety-stock PMAR value; `0` removes the limit. |
| `ICT_SKUS` | Empty | Optional comma-separated SKU filter applied before extraction and ranking. |
| `ICT_BRANCHES` | Empty | Optional comma-separated four-character branch filter applied before extraction and ranking. |
| `ICT_START_DATE` | `2025-11-29` | First inventory capture date and basis for demand/LIFR extract lookbacks. |
| `ICT_LEAD_TIME_START_DATE` | `2025-01-01` | WO start/capture and PO order-creation lower bound, including component history. |
| `ICT_MIN_LEAD_TIME_RECORDS` | `10` | Minimum usable observations from the selected PO or WO source for calculated SS. Must be an integer of at least 2. |
| `ICT_SERVICE_LEVEL_Z` | `1.8808` | Z score for `Calculated Safety Stock 97`. |
| `ICT_SERVICE_LEVEL_99_Z` | `2.3263` | Z score for `Calculated Safety Stock 99`. |
| `ICT_PO_IQR_MULTIPLIER` | `3.0` | Upper PO outlier fence multiplier. |
| `ICT_PO_IQR_MIN_RECORDS` | `20` | Minimum raw PO observations before applying the IQR check. |
| `ICT_PO_IQR_MIN_BUFFER_DAYS` | `7` | Minimum upper fence above the PO median, in days. |
| `ICT_INCLUDE_BOM` | `yes` | Include BOM/component extraction during a full refresh. |
| `ICT_BOM_QUERY_TIMEOUT_SECONDS` | `180` | Statement timeout for each BOM/component SQL extract. |
| `ICT_DATA_DIR` | `data` beside the Python files | Refresh output directory. A configured relative path such as `./data` resolves from the working directory. |

For a smaller initial scope:

```text
ICT_PLATFORM=Biosciences
ICT_SCOPE_LIMIT=4000
ICT_SKUS=A40269,A54130
ICT_BRANCHES=US02,US03
```

Leave SKU or branch filters empty to include all values for that dimension within the other scope conditions. Platform, inventory type, and optional SKU/branch filters are applied in SQL before fact extraction. Candidate master rows must have status `ACT`, `01`, or `02`, SKU Source `EDW-Agile`, and current safety stock other than zero.

Candidates are ranked by `Safety Stock × Unit Cost PMAR Amount`, descending, with deterministic key tie-breakers. The main scope keys include SKU Source, Source System ID, SKU, and normalized branch. Both hubs and spokes are included. A candidate without inventory captures in the requested period will not appear in the inventory outputs.

### Hub/spoke labels

`queries.py:SCOPE_CTE` applies these hub rules for E1 rows; other rows are labeled `spoke`:

| Stocking type | Additional condition for `hub` |
| --- | --- |
| `G`, `P`, `2`, `3`, `4` | None. |
| `H`, `L`, `T`, `1`, `S` | Supply Branch is `UT4` or `USB`. |
| `H`, `L`, `T`, `1`, `S` | Supply Branch is `UXX` and E1 Branch Code is outside `AU02`, `AU03`, `AU06`, `NZ06`, `NZ03`. |
| `A`, `Q`, `W`, `Y`, `M` | Line Type is `S`, and Supply Branch is `UT4`, empty, `UXX`, or null. |
| `L` | Line Type is `S`, and Supply Branch is `U03` or null. |

`Supply Type` is `Hub` for a hub, `Internal Transfer` for an internally flagged spoke, and `Unconfirmed Spoke` otherwise. This display label is separate from `Lead Time Source`; a hub can use Internal Transit statistics.

## Refresh sequence and dates

```powershell
python refresh.py
```

The refresh extracts inventory, usage, change history, LIFR, WO starts/captures, and PO orders/receipts separately. With BOM enabled, component extracts follow in the same SQL session. Python joins WO and PO endpoints, filters PO outliers, selects lead-time statistics, and calculates inventory metrics. It then writes current/history outputs, supporting extracts, and metadata. Progress messages show stages, SQL row counts and elapsed time, exclusions, selected lead-time sources, and output files.

One-run date overrides:

```powershell
python refresh.py --start-date 2025-11-29 --lead-time-start-date 2025-01-01
```

| Data | Date behavior |
| --- | --- |
| Inventory | Capture date on or after `ICT_START_DATE`. |
| Usage extract | Transaction week on or after inventory start minus 12 calendar months. |
| LIFR extract | Capture date on or after inventory start minus 3 calendar months. |
| WO history | Status-40 start events and qualifying captures on or after `ICT_LEAD_TIME_START_DATE`. |
| PO history | Order creation on or after `ICT_LEAD_TIME_START_DATE`, matched to the first receipt; the receipt extract has no independent lower-date filter. |
| Safety-stock changes | All matching Safety Stock change records; older records are needed to reconstruct the setting before inventory history starts. |

There is no explicit upper-date parameter or completion-date cutoff. All available matching records can enter the extracts subject to their lower-date filters. Inventory history and WO/PO history have independent start dates.

## Metric definitions

### Effective safety stock and PMAR values

For each inventory date, `Safety Stock` uses the most recent change record on or before that date. Before the first change it uses that record's `PriorValue`. With no valid dated change record, it uses `Master Safety Stock`.

| Output | Calculation |
| --- | --- |
| `Current Safety Stock Value PMAR` | Current master safety stock × current unit cost; also used for scope ranking. |
| `Safety Stock Value PMAR` | Effective safety stock on the capture date × current unit cost. |
| `Calculated Safety Stock 97 Value PMAR` | Calculated 97% quantity × current unit cost. |
| `Calculated Safety Stock 99 Value PMAR` | Calculated 99% quantity × current unit cost. |
| `Safety Stock Excess Units` | Effective safety stock − calculated 97% quantity. Can be negative. |
| `Excess Safety Stock Value PMAR` | Excess units × current unit cost. |
| `Safety Stock Ratio` | Effective safety stock ÷ calculated 97% quantity; blank for a zero or unavailable denominator. |

`SKU Name`, `Planner Label`, unit cost, configured lead time, supplier mapping, and location attributes are current master attributes, including on historical rows.

### Demand, variability, and days of supply

Demand comes from `[Plan].[EDW_Usage_by_Type]` with `Company Usage Flag = 1`. Negative `Primary UOM Quantity` becomes positive usage; positive quantities do not add demand. SQL sums usage by SKU Source / SKU / branch / transaction week.

`rolling_usage()` uses a fixed `365D` window with both endpoints included, through each inventory date:

- `DemandQty12M`: sum of qualifying weekly usage quantities in that window.
- `DailyDemand12M`: `DemandQty12M / 365`.
- `DailyDemandStdDev12M`: sample standard deviation of seven-day bucket quantities divided by 7, over a rolling 365-day window. Missing buckets between available usage weeks are filled with zero; the result is aligned/forward-filled to capture dates, with unavailable values filled with zero.
- `DemandWeeks12M`: count of positive-usage week dates in the window. `DemandDataThrough` tracks the most recent positive-usage date.
- `DOH_Available`: available quantity ÷ average daily demand. `DOH_OnHand` uses on-hand quantity. Both are blank when average demand is zero or missing.

The demand standard deviation is a **proxy based on weekly average daily demand**, not a standard deviation calculated from individual daily transactions or forecast errors. The `12M` fields use a 365-day window rather than an exact 12-calendar-month calculation. An entirely empty usage extract leaves demand fields blank; a SKU absent from an otherwise populated extract receives zero demand.

### Rolling LIFR

LIFR comes from `[Plan].[EDW_LIFR_History_Table]`. SQL uses a smaller master-only scope and aggregates total/filled line counts by SKU Source / SKU / normalized branch / capture date. Python uses keyed groups and a fixed `90D` window with both endpoints included:

```text
LIFR_3M = 100 × sum(TotalFilledLines) / sum(TotalNoLines)
```

`LIFR_Total_Lines_3M` is the denominator. Zero lines or no matching history leaves LIFR blank. This is a ratio of summed line counts over 90 days, rather than an average of percentages or an exact three-calendar-month window.

## Lead-time observations and source selection

### WO and PO history

| Source | Start | End | Included observations |
| --- | --- | --- | --- |
| WO | Earliest qualifying `order status = 40` event in `fact_WO_Change_Table`, with the WO Status Code decode join. | First qualifying inventory capture matched by SKU Source / SKU / branch / WO number. | Capture source `e1lsg`, lot status `M` or `none`, lot number other than `none`, and nonnegative elapsed calendar days. |
| PO | Earliest `Date - Created` for an eligible `CDW_PO_Table` line with status `999` and SKU Source `EDW-Agile`. | First `CDW_Receipts_Table` receipt for that PO line. | Matched SKU Source / SKU / branch / PO number / PO line, with nonnegative elapsed calendar days. |

The lot-number portion after `*` is assumed to match WO number. Same-day observations are valid zero-day lead times. Missing/invalid WO starts, missing qualifying captures, and captures preceding the start are retained in WO exception outputs and excluded from statistics. `IZ` inventory transaction dates are not extracted or used as replacement endpoints. Current WO filtering uses these validity/capture rules; it does not apply the PO IQR rule to WOs.

### When is `Internal Transit` used?

First, SQL sets `Internal Supplier = 1` only when **all three** conditions hold:

1. Master `Source System ID = 'E1'`.
2. `E1_Item_Branch.Supplier`, converted to text, has length 4.
3. The mapped `CDW_Supplier_Table.Alternate Supplier ID`, converted to text, also has length 4.

These are length checks, not numeric or valid-branch-code checks. The supplier join uses Supplier ID, SKU Source, and Source System ID.

Then `refresh.py:select_lead_time_stats()` chooses the source for each SKU Source / SKU / branch:

| Condition | Selected `Lead Time Source` |
| --- | --- |
| Internal Supplier = 1 **and raw PO count > valid WO count** | `Internal Transit` |
| Not internally flagged and raw PO count > valid WO count | `PO` |
| WO count >= raw PO count | `WO`, including ties. With no observations its statistics remain blank. |

The exact internal override is `use_internal_transit = internal_supplier & (po_count > wo_count)`. `PO Lead Time Raw Sample Size` is the count before IQR filtering; `PO Lead Time Sample Size` is the retained count used for PO statistics. WO counts include valid matched captures only. Counts choose the source; they do not establish that a SKU is manufactured or purchased. Hub/spoke labels and supplier branch equality are not additional conditions in the Python override.

For `Internal Transit`, PO order-to-receipt averages/stddevs are replaced with transit statistics. `Lead Time Sample Size` is deliberately blank because no transit observation count is supplied. The override does not require populated transit values: the label can remain Internal Transit while missing statistics prevent calculated SS. It does not automatically fall back to PO statistics.

### Transit lookup and fallback

The supplier's normalized Alternate Supplier ID must equal its normalized Primary Branch Code for the `SVC_Transit_Std_Table` lookup. Origin is the first four characters of Alternate Supplier ID; destination is the first four characters of the inventory branch. The fields used are `Ship To Receipt (Ave)`, `95p`, and `StDev`.

When the alternate and primary IDs differ, the SQL fallback applies to E1 rows with a four-character supplier ID:

| First two characters of primary branch vs destination branch | Fallback average | Fallback 95p | Fallback standard deviation |
| --- | --- | --- | --- |
| Same | 9 days | 9 days | 2.7 days |
| Different | 30 days | 30 days | 9 days |

Branch comparisons trim whitespace and ignore case. A missing primary branch does not match the destination prefix and follows the 30-day case when the fallback is otherwise triggered. Equal IDs without a matching transit row do not trigger this mismatch fallback. Transit fields may be populated for a profile that does not pass the separate Internal Supplier flag; they affect calculated SS only when Internal Transit is selected.

### PO outlier check

Within each SKU Source / SKU / branch, the check calculates Q1, median, Q3, and `IQR = Q3 - Q1` from matched nonnegative PO-line lead times. With the defaults, a line is excluded from PO statistics only when the group has at least 20 records and:

```text
Lead Time Days > max(Q3 + 3 × IQR, median + 7 days)
```

The check uses one pass over the original distribution, removes only the upper tail, and retains values equal to the fence. Smaller groups are retained without filtering and show `PO Lead Time IQR Checked = false`. Flagged lines remain in detail/exception outputs with their thresholds and reasons. They count toward PO source selection, but not the retained PO average, sample standard deviation, or calculation sample size. The same rule applies to component POs.

### Minimum history for calculated SS

Both 97% and 99% calculations require at least `ICT_MIN_LEAD_TIME_RECORDS` usable observations from the **selected** PO or WO source, default **10**. PO counts are after IQR exclusion. PO and WO counts are not combined, and a selected source below the minimum is not replaced by the other source. Average lead time and standard deviation must also be finite and nonnegative.

Below the minimum, calculated quantities/PMAR values, ratios, excess comparisons, increase reasons, and model contributions are blank; the review flag is false. Observed statistics, counts, current/effective SS, inventory, demand, and DOH stay visible. `Minimum Lead Time Records`, `Lead Time SS Eligible`, and `Lead Time SS Status` explain eligibility. Eligibility checks lead-time inputs; demand and internal 95p coverage must also be available for a final SS value.

**Internal Transit is exempt from the PO/WO record minimum** and uses its precomputed transit average/stddev. Its status explicitly identifies that exception; invalid or missing transit statistics still block calculation. BOM component diagnostics retain observed statistics at any sample size because they do not calculate component SS.

## Calculated safety stock and review flags

Let `D` be average daily demand, `sigma_D` its weekly-based daily-demand proxy standard deviation, `L` selected average lead time in calendar days, and `sigma_L` selected lead-time sample/precomputed standard deviation:

```text
Variability buffer = Z × sqrt(L × sigma_D² + D² × sigma_L²)
Coverage           = Transit 95p Days × D, for Internal Transit; otherwise 0
Calculated SS      = Variability buffer + Coverage
```

| Output | Default Z |
| --- | --- |
| `Calculated Safety Stock 97` | `1.8808` |
| `Calculated Safety Stock 99` | `2.3263` |

The model assumes independent demand and lead-time variation. WO/PO calculations use the variability buffer alone; Internal Transit also includes 95p coverage. Transit average remains in the variability term. Missing demand stddev is treated as zero in the formula; quantities are not rounded or adjusted for MOQ/order multiples. The 97%/99% names reflect the default model Z settings, not measured LIFR guarantees.

`Safety Stock Review` flags a possible reduction only when all of these hold:

- Safety Stock Ratio >= 2, based on the 97% calculation.
- Rolling LIFR >= 97 and at least 30 LIFR lines.
- At least 30 selected PO/WO observations, or Internal Transit with a populated standard deviation.
- The lead-time eligibility check passes.

The 30-observation review rule is separate from the 10-observation calculation minimum. The dashboard slider changes which ratios are shown; it does not recalculate the stored review flag.

### Reasons for increases

When calculated SS exceeds effective SS, `Safety Stock Increase Units 97/99` shows the positive gap and the corresponding Driver/Reason columns explain the model requirement. The variability buffer is allocated by variance shares to demand variability, supply variability, and the demand variance associated with average lead time above a positive configured `Leadtime Level Number`. Internal-transfer 95p coverage is a separate additive contributor.

Contributions sum to calculated SS, not to the gap above the setting. If configured lead time is missing/nonpositive, no separate above-setting contribution is claimed. The largest contributor is the driver; ties show Mixed drivers. This allocation explains model inputs, not the historical cause of the existing SS setting.

## Streamlit dashboard

```powershell
streamlit run app.py
```

The sidebar provides Data directory, SKU, Branch, Location type, and Safety-stock comparison controls. The app defaults its data directory to `data` beside `app.py`; for a custom refresh `ICT_DATA_DIR`, enter the same path in the sidebar.

| Comparison | Behavior |
| --- | --- |
| `Safety-stock ratio` | Filters by the ratio slider, default 2.0; optionally limits to stored review flags. |
| `Calculated 97% above current` | Shows positive 97% increase gaps independently of the ratio/review filters. |
| `Calculated 99% above current` | Shows positive 99% increase gaps independently of the ratio/review filters. |
| `Insufficient lead-time data` | Shows rows failing lead-time eligibility, including missing statistics; calculated SS stays blank. |

The table includes SKU Name, Planner Label, SS quantities/PMAR values, supplier/transit details, demand, LIFR, lead-time counts, eligibility status, and increase explanations. `Historical detail` shows available/on-hand inventory and effective/97%/99% SS together, with SS lines in green hues. The units axis includes zero; negative inventory can extend it below zero. Days of Supply has its own chart. A selected row can expand the contribution breakdown at both service levels.

The app reapplies the lead-time gate and increase explanations to saved current data and the selected historical series. A stricter minimum can therefore hide unsupported saved calculations without a MIDB refresh after restarting the app. Lowering the minimum cannot restore calculations already masked in saved files; use a full refresh to rebuild them. Scope, date, Z-score, extraction, and source-selection changes also require a full refresh.

**Historical SS targets are retrospective:** effective SS, demand, and LIFR vary by capture date, but lead-time statistics/source selection use the full extracted history at refresh time and current master/transit settings. They are not restricted to observations completed before each capture. The graphs support review; they are not an as-of backtest.

## BOM component analysis

`FG for BOM component analysis` includes FGs matching the sidebar SKU/branch/location filters independently of candidate comparison, ratio, or review-only filters. The BOM comes from `[Plan].[SVC_Multi_Level_BOM]`, using `Top Level SKU Number` to find scoped FGs and `Component SKU Number` to build a separate component scope.

Components are not restricted by the FG platform, inventory type, item status, nonzero safety stock, or scope limit. RM, WIP, FG subassemblies, and zero/null-SS components are retained. The table includes top-level/parent/component SKUs, component name, variable/fixed standard quantities, BOM level, inventory type, safety stock, selected PO/WO average/stddev, counts, outliers, rank, and master/history status.

All BOM branches for a top-level SKU/source are available. The branch/ERP selector prefers the FG planning branch when present. Component master and lead-time observations use the selected BOM branch/ERP. Shared components are extracted once per key and joined to BOM relationships without multiplying order observations. Missing/conflicting master records, incomplete keys, and ambiguous ERP mappings are flagged; ambiguous mappings are excluded from the order-statistics population.

Components use the same lead-time start date, capture-only WO method, and PO IQR rule. Source selection compares raw valid PO counts with valid WO counts, with WO winning ties; Internal Transit does not override component statistics. No observations show no source; one observation can show an average with no sample standard deviation. Component safety stock is the master setting, not a newly calculated SS target. Standard quantities remain at their source BOM relationship; they are not recursively rolled up.

Select a component to see its PO/WO observations over time. `Component PO and WO orders` shows order type/number, PO line, start/order date, capture/receipt date, lead time, outlier status/reason, and `Used in Selected Statistics`. The checkbox can include all components in the selected BOM branch/ERP. Both order types and flagged PO outliers remain visible, without duplicating orders for repeated BOM paths. BOM and order tables have CSV download buttons. Open/unmatched orders are outside the matched-order table.

High component standard deviation identifies a possible contributor, not proof of an FG delay. Confirming causation needs dated material availability or shortage evidence. Component variances are not added together.

### Refreshing only components

```powershell
python refresh.py --bom-only
```

This reads FG keys from saved `current.parquet`, queries BOM/component data, and leaves FG inventory, usage, LIFR, calculated SS, and refresh metadata unchanged. It does not apply new platform/SKU/branch scope settings to the saved FG population; run a full refresh for a new primary scope. It runs even when `ICT_INCLUDE_BOM=no`.

BOM queries use deduplicated JSON keys with `OPENJSON` and `OPTION (RECOMPILE)`. Capture extraction is limited to component keys with WO starts, receipt extraction to keys with eligible PO orders, and each query uses `ICT_BOM_QUERY_TIMEOUT_SECONDS`. No component daily inventory, demand, or LIFR extract is built.

The app reads only the chosen FG/component portions of the BOM Parquet files. It compares the BOM metadata's parent FG refresh timestamp with FG metadata and requests a BOM-only refresh when they differ. The timestamp check does not compare configuration values; rerun a full refresh to align FG and component statistics after shared date/outlier-rule changes.

## Saved files

Each full refresh overwrites the applicable files in the configured output directory.

| Files | Contents |
| --- | --- |
| `history.parquet` | Inventory capture rows with effective SS, demand, LIFR, selected lead-time statistics, calculated SS, values, eligibility, and reasons. |
| `current.parquet` | Latest saved history row per SKU/branch for candidate review. |
| `usage_weekly.parquet`, `lifr_history.parquet`, `safety_stock_changes.parquet` | Supporting scoped extracts. |
| `wo_start_dates.parquet`, `wo_capture_end_dates.parquet` | WO endpoint evidence. |
| `po_orders.parquet`, `po_receipts.parquet` | PO endpoint evidence. |
| `lead_time_detail.parquet`, `lead_time_stats.parquet` | Matched WO/PO observations, including flagged POs, and selected statistics. |
| `po_lead_time_detail.parquet` | Matched PO lines with IQR flags, thresholds, and reasons. |
| `wo_lead_time_exceptions.parquet` / `.csv`, `po_lead_time_exceptions.parquet` / `.csv` | Excluded WO observations and PO outliers. |
| `refresh_metadata.json` | Platform, inventory/lead-time dates, Z scores, minimum lead-time count, row counts, WO method, PO outlier rule/count, BOM inclusion, reason method, and UTC refresh timestamp. |

When BOM is refreshed, outputs also include:

- `bom_structure.parquet`, `bom_components.parquet`, `bom_component_master.parquet`.
- `bom_component_lead_time_detail.parquet`, `bom_component_lead_time_stats.parquet`.
- `bom_component_wo_start_dates.parquet`, `bom_component_capture_end_dates.parquet`.
- `bom_component_po_orders.parquet`, `bom_component_po_receipts.parquet`.
- `bom_component_wo_exceptions.parquet` / `.csv`, `bom_component_po_exceptions.parquet` / `.csv`.
- `bom_refresh_metadata.json`: parent FG timestamp, component horizon, PO outlier settings, row counts, and BOM UTC refresh timestamp.

## Operating notes and code map

Run `refresh.py` on the machine with MIDB access, manually or through a scheduler, and run Streamlit against its saved extracts. To let colleagues use a browser without running Python themselves, host the Streamlit process on a machine they can reach; the host runs Python and the refresh. The code does not configure hosting or scheduling automatically.

If a SKU is missing, check platform, active status, inventory type, EDW-Agile source, current nonzero SS, top-value scope limit, inventory capture availability, and then dashboard filters. If calculated SS is blank, check `Lead Time SS Status`, selected usable count, average/stddev, demand availability, and internal 95p coverage. SAP WO captures are not supplied by the current E1-only capture query. Observed values can remain visible even when no target is eligible.

Inventory and usage branch codes are expected to match normalized four-character master branches. Lead-time aggregation uses SKU Source / SKU / branch; `current.parquet` chooses the latest row per SKU/branch, without a separate latest-row group for each ERP/source. Consistent source mappings and unambiguous master joins are therefore assumptions of the primary workflow. BOM diagnostics explicitly flag ambiguous ERP mappings.

| File/function | Responsibility |
| --- | --- |
| `config.py:Settings.from_env()` | Environment settings and fallback values. |
| `queries.py:SCOPE_CTE` | Candidate scope, ranking, hub/spoke rules, supplier flag, transit lookup/fallback. |
| `queries.py:LIFR_SCOPE_CTE` | Smaller master-only scope for LIFR. |
| `refresh.py:dataload()` / `read_sql()` | Actual connection and timed SQL extracts. |
| `refresh.py:combine_lead_time()` / `combine_po_lead_time()` | Match WO captures and PO receipts in Python. |
| `refresh.py:check_po_lead_time_outliers()` / `select_lead_time_stats()` | PO filtering and PO/WO/Internal Transit selection. |
| `refresh.py:rolling_usage()` / `rolling_lifr()` / `effective_safety_stock()` | Historical demand, service, and effective SS. |
| `refresh.py:build_dataset()` / `write_outputs()` | SS formula, review metrics, and saved outputs. |
| `safety_stock_eligibility.py` / `safety_stock_reasons.py` | Calculation minimum and increase attribution. |
| `bom.py` / `bom_queries.py` | Component keys, queries, master matching, and report transformations. |
| `app.py` / `bom_view.py` | Dashboard filters, charts, component tables, and downloads. |

The active refresh joins separate endpoint extracts in Python; the combined `LEAD_TIME_DETAIL_SQL` constant left in `queries.py` is not executed by `build_dataset()`.

For local regression checks without live MIDB queries:

```powershell
python -m unittest discover -s tests -q -b
```
