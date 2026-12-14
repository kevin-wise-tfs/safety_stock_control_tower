SCOPE_CTE = r"""
WITH CandidateScope AS
(
SELECT DISTINCT
    m.[SKU Source],
    m.[SKU Number],
    LEFT(m.[Branch Code], 4) AS [Branch Code],
    m.[Source System ID],
    m.[Product Line Code],
    m.[Inventory Type],
    m.[Item Status Code],
    TRY_CONVERT(float, m.[Safety Stock])
        * TRY_CONVERT(float, m.[Unit Cost PMAR Amount])
        AS [Current Safety Stock Value PMAR]
FROM [Plan].[EDW_Master_Branch_Table] AS m
JOIN [Plan].[SPoT_DSR_Hierarchy_Table] AS h
  ON h.productlinecode = m.[Product Line Code]
WHERE h.[platform] = ?
  AND m.[inventory type] = ?
  AND m.[Item Status Code] IN ('ACT', '01', '02')
  AND m.[SKU Source] = 'EDW-Agile'
  AND m.[Safety Stock] <> 0
),
FilteredCandidateScope AS
(
SELECT
    CandidateScope.*
FROM CandidateScope
WHERE 1 = 1
/*SKU_FILTER*/
/*BRANCH_FILTER*/
),
ScopeKeyValues AS
(
SELECT
    [SKU Source],
    [Source System ID],
    [SKU Number],
    [Branch Code],
    MAX(COALESCE([Current Safety Stock Value PMAR], 0.0))
        AS [Current Safety Stock Value PMAR]
FROM FilteredCandidateScope
GROUP BY
    [SKU Source],
    [Source System ID],
    [SKU Number],
    [Branch Code]
),
RankedScopeKeys AS
(
SELECT
    ScopeKeyValues.*,
    ROW_NUMBER() OVER
    (
        ORDER BY
            [Current Safety Stock Value PMAR] DESC,
            [SKU Source],
            [Source System ID],
            [SKU Number],
            [Branch Code]
    ) AS [Scope Rank]
FROM ScopeKeyValues
),
TopScopeKeys AS
(
SELECT
    [SKU Source],
    [Source System ID],
    [SKU Number],
    [Branch Code]
FROM RankedScopeKeys
WHERE 1 = 1
/*SCOPE_LIMIT*/
),
ScopeBase AS
(
SELECT DISTINCT
    m.[SKU Source],
    m.[SKU Number],
    m.[SKU Name],
    m.[Planner Label],
    LEFT(m.[Branch Code], 4) AS [Branch Code],
    m.[Source System ID],
    m.[Item Pool Code],
    m.[Leadtime Level Number],
    TRY_CONVERT(float, m.[Safety Stock]) AS [Master Safety Stock],
    TRY_CONVERT(float, m.[Unit Cost PMAR Amount]) AS [Unit Cost],
    TRY_CONVERT(float, m.[Safety Stock])
        * TRY_CONVERT(float, m.[Unit Cost PMAR Amount])
        AS [Current Safety Stock Value PMAR],
    e.[Supplier] AS [Supplier ID],
    sup.[Alternate Supplier ID],
    CASE
        WHEN m.[Source System ID] = 'E1'
         AND LEN(CONVERT(varchar(50), e.[Supplier])) = 4
         AND LEN(CONVERT(varchar(50), sup.[Alternate Supplier ID])) = 4 THEN 1
        ELSE 0
    END AS [Internal Supplier],
    sup.[Primary Branch Code],
    COALESCE(
        TRY_CONVERT(float, transit.[Ship To Receipt (Ave)]),
        fallback.[Fallback Transit Days]
    ) AS [Transit Avg Days],
    COALESCE(
        TRY_CONVERT(float, transit.[95p]),
        fallback.[Fallback Transit Days]
    ) AS [Transit 95p Days],
    COALESCE(
        TRY_CONVERT(float, transit.[StDev]),
        CASE
            WHEN fallback.[Fallback Transit Days] IS NOT NULL
                THEN fallback.[Fallback Transit Days] * 0.30
        END
    ) AS [Transit StdDev Days],
    CASE
        WHEN m.[Source System ID] = 'E1'
         AND e.[Stocking Type] IN ('G','P','2','3','4') THEN 'hub'
        WHEN m.[Source System ID] = 'E1'
         AND e.[Stocking Type] IN ('H','L','T','1','S')
         AND e.[Supply Branch] in ( 'UT4','USB') THEN 'hub'
        WHEN m.[Source System ID] = 'E1'
         AND e.[Stocking Type] IN ('H','L','T','1','S')
         AND e.[Supply Branch] in ( 'UXX') 
         AND e.[Branch Code] not in ('AU02','AU03','AU06','NZ06','NZ03') THEN 'hub'
        WHEN m.[Source System ID] = 'E1'
         AND e.[Stocking Type] IN ('A','Q','W','Y','M')
         AND e.[Line Type] = 'S'
         AND (e.[Supply Branch] IN ('UT4','','UXX')
              OR e.[Supply Branch] IS NULL) THEN 'hub'
		WHEN m.[Source System ID] = 'E1'
         AND e.[Stocking Type] IN ('L')
         AND e.[Line Type] = 'S'
         AND (e.[Supply Branch] IN ('U03')
              OR e.[Supply Branch] IS NULL) THEN 'hub'
        ELSE 'spoke'
    END AS hub_spoke
FROM [Plan].[EDW_Master_Branch_Table] AS m
--JOIN FilteredCandidateScope AS c
--  ON c.[SKU Source] = m.[SKU Source]
--  AND c.[SKU Number] = m.[SKU Number]
--  AND c.[Branch Code] = LEFT(m.[Branch Code], 4)
--  AND c.[Source System ID] = m.[Source System ID]
--  AND c.[Product Line Code] = m.[Product Line Code]
--  AND c.[Inventory Type] = m.[Inventory Type]
--  AND c.[Item Status Code] = m.[Item Status Code]
JOIN TopScopeKeys AS k
  ON k.[SKU Source] = m.[SKU Source]
 AND k.[SKU Number] = m.[SKU Number]
 AND k.[Branch Code] = m.[Branch Code]
LEFT JOIN [Plan].[E1_Item_Branch] AS e
  ON e.[SKU Number] = m.[SKU Number]
 AND LEFT(e.[Branch Code], 4) = LEFT(m.[Branch Code], 4)
 AND e.[SKU Source] = m.[SKU Source]
LEFT JOIN [Plan].[CDW_Supplier_Table] AS sup
  ON sup.[SKU Source] = m.[SKU Source]
 AND sup.[Source System ID] = m.[Source System ID]
 AND sup.[Supplier ID] = CONVERT(varchar(50), e.[Supplier])
LEFT JOIN [Plan].[SVC_Transit_Std_Table] AS transit
  ON transit.[Origin Branch] = LEFT(sup.[Alternate Supplier ID], 4)
 AND transit.[Destination Branch] = LEFT(m.[Branch Code], 4)
 AND m.[Source System ID] = 'E1'
 AND UPPER(LTRIM(RTRIM(sup.[Alternate Supplier ID])))
       = UPPER(LTRIM(RTRIM(sup.[Primary Branch Code])))
CROSS APPLY
(
    SELECT CASE
        WHEN m.[Source System ID] = 'E1'
         AND LEN(CONVERT(varchar(50), e.[Supplier])) = 4
         AND ISNULL(UPPER(LTRIM(RTRIM(sup.[Alternate Supplier ID]))), '')
             <> ISNULL(UPPER(LTRIM(RTRIM(sup.[Primary Branch Code]))), '')
        THEN CASE
            WHEN LEFT(UPPER(LTRIM(RTRIM(sup.[Primary Branch Code]))), 2)
                 = LEFT(UPPER(LTRIM(RTRIM(m.[Branch Code]))), 2)
                THEN 9.0
            ELSE 30.0
        END
    END AS [Fallback Transit Days]
) AS fallback
),
ScopeFiltered AS
(
SELECT
    ScopeBase.*
FROM ScopeBase
),
Scope AS
(
SELECT
    b.*,
    CASE
        WHEN hub_spoke = 'hub' THEN 'Hub'
        WHEN [Internal Supplier] = 1 THEN 'Internal Transfer'
        ELSE 'Unconfirmed Spoke'
    END AS [Supply Type]
FROM ScopeFiltered AS b
)
"""


INVENTORY_SQL = SCOPE_CTE + r"""
SELECT
    i.item_nbr,
    i.plant_cd,
    CONVERT(date, CONVERT(varchar(8), i.capture_dt_yyyymmdd)) AS [Date],
    s.[SKU Source],
    s.[SKU Name],
    s.[Planner Label],
    s.[Source System ID],
    s.[Supply Type],
    s.[Item Pool Code],
    s.[Leadtime Level Number],
    s.[Master Safety Stock],
    s.[Unit Cost],
    s.[Current Safety Stock Value PMAR],
    s.[Supplier ID],
    s.[Alternate Supplier ID],
    s.[Primary Branch Code],
    s.[Internal Supplier],
    s.[Transit Avg Days],
    s.[Transit 95p Days],
    s.[Transit StdDev Days],
    s.hub_spoke,
    SUM(i.qty_on_hand) AS qty_on_hand,
    SUM(i.qty_available) AS qty_available,
    SUM(i.qty_in_transit) AS qty_in_transit
FROM [Plan].[EDP_f_invntry_bal_dly_hist] AS i
JOIN Scope AS s
  ON s.[SKU Number] = i.item_nbr
 AND s.[Branch Code] = i.plant_cd
 AND s.[Source System ID] =
        CASE
            WHEN i.src_sys_cd = 'e1lsg' THEN 'E1'
            WHEN i.src_sys_cd = 'saplsg' THEN 'ABI'
        END
WHERE i.capture_dt_yyyymmdd >= ?
GROUP BY
    i.item_nbr,
    i.plant_cd,
    CONVERT(date, CONVERT(varchar(8), i.capture_dt_yyyymmdd)),
    s.[SKU Source],
    s.[SKU Name],
    s.[Planner Label],
    s.[Source System ID],
    s.[Supply Type],
    s.[Item Pool Code],
    s.[Leadtime Level Number],
    s.[Master Safety Stock],
    s.[Unit Cost],
    s.[Current Safety Stock Value PMAR],
    s.[Supplier ID],
    s.[Alternate Supplier ID],
    s.[Primary Branch Code],
    s.[Internal Supplier],
    s.[Transit Avg Days],
    s.[Transit 95p Days],
    s.[Transit StdDev Days],
    s.hub_spoke;
"""


USAGE_SQL = SCOPE_CTE + r"""
SELECT
    u.[SKU Source],
    u.[SKU Number],
    u.[Branch Code],
    CONVERT(date, CONVERT(varchar(8), u.[Transaction Week (YYYYMMDD)]))
        AS UsageWeek,
    SUM(CASE
            WHEN u.[Primary UOM Quantity] < 0
                THEN -u.[Primary UOM Quantity]
            ELSE 0
        END) AS UsageQty
FROM [Plan].[EDW_Usage_by_Type] AS u
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = u.[SKU Source]
 AND s.[SKU Number] = u.[SKU Number]
 AND s.[Branch Code] = u.[Branch Code]
WHERE u.[Company Usage Flag] = 1
  AND u.[Transaction Week (YYYYMMDD)] >= ?
GROUP BY
    u.[SKU Source],
    u.[SKU Number],
    u.[Branch Code],
    CONVERT(date, CONVERT(varchar(8), u.[Transaction Week (YYYYMMDD)]));
"""


SAFETY_STOCK_SQL = SCOPE_CTE + r"""
SELECT
    c.[SKU Source],
    c.[SKU Number],
    LEFT(c.[Branch Code], 4) AS [Branch Code],
    TRY_CONVERT(int, c.[Capture Date (YYYYMMDD)]) AS CaptureDateKey,
    TRY_CONVERT(float, c.[Prior Value]) AS PriorValue,
    TRY_CONVERT(float, c.[New Value]) AS NewValue
FROM [Plan].[EDW_Master_Branch_Change_Table] AS c
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = c.[SKU Source]
 AND s.[SKU Number] = c.[SKU Number]
 AND s.[Branch Code] = LEFT(c.[Branch Code], 4)
WHERE c.[Field] = 'Safety Stock';
"""


LIFR_SCOPE_CTE = r"""
WITH LIFRScopeBase AS
(
SELECT DISTINCT
    m.[SKU Source],
    m.[SKU Number],
    LEFT(m.[Branch Code], 4) AS [Branch Code],
    TRY_CONVERT(float, m.[Safety Stock])
        * TRY_CONVERT(float, m.[Unit Cost PMAR Amount])
        AS [Current Safety Stock Value PMAR]
FROM [Plan].[EDW_Master_Branch_Table] AS m
JOIN [Plan].[SPoT_DSR_Hierarchy_Table] AS h
  ON h.productlinecode = m.[Product Line Code]
WHERE h.[platform] = ?
  AND m.[inventory type] = ?
  AND m.[Item Status Code] IN ('ACT', '01', '02')
  AND m.[SKU Source] = 'EDW-Agile'
  AND m.[Safety Stock] <> 0
),
LIFRScopeFiltered AS
(
SELECT
    LIFRScopeBase.*
FROM LIFRScopeBase
WHERE 1 = 1
/*SKU_FILTER*/
/*BRANCH_FILTER*/
),
LIFRScopeKeyValues AS
(
SELECT
    [SKU Source],
    [SKU Number],
    [Branch Code],
    MAX(COALESCE([Current Safety Stock Value PMAR], 0.0))
        AS [Current Safety Stock Value PMAR]
FROM LIFRScopeFiltered
GROUP BY
    [SKU Source],
    [SKU Number],
    [Branch Code]
),
LIFRRankedScopeKeys AS
(
SELECT
    LIFRScopeKeyValues.*,
    ROW_NUMBER() OVER
    (
        ORDER BY
            [Current Safety Stock Value PMAR] DESC,
            [SKU Source],
            [SKU Number],
            [Branch Code]
    ) AS [Scope Rank]
FROM LIFRScopeKeyValues
),
LIFRScope AS
(
SELECT
    [SKU Source],
    [SKU Number],
    [Branch Code]
FROM LIFRRankedScopeKeys
WHERE 1 = 1
/*SCOPE_LIMIT*/
)
"""


LIFR_SQL = LIFR_SCOPE_CTE + r"""
SELECT
    l.[SKU Source],
    l.[SKU Number],
    s.[Branch Code],
    CONVERT(date, CONVERT(varchar(8), l.[Capture Date (YYYYMMDD)])) AS CaptureDate,
    SUM(l.[Total No Lines]) AS TotalNoLines,
    SUM(l.[Total Filled Lines]) AS TotalFilledLines
FROM [Plan].[EDW_LIFR_History_Table] AS l
JOIN LIFRScope AS s
  ON s.[SKU Source] = l.[SKU Source]
 AND s.[SKU Number] = l.[SKU Number]
 AND s.[Branch Code] = LEFT(l.[Branch Code], 4)
WHERE l.[Capture Date (YYYYMMDD)] >= ?
GROUP BY
    l.[SKU Source],
    l.[SKU Number],
    s.[Branch Code],
    l.[Capture Date (YYYYMMDD)];
"""


WO_START_SQL = SCOPE_CTE + r"""
SELECT
    w.[SKU Source],
    w.[SKU Number],
    w.[Branch Code],
    CONVERT(varchar(100), w.[WO Number]) AS [WO Number],
    MIN(CONVERT(date,
        CONVERT(varchar(8), w.[Transaction Date (YYYYMMDD)])))
        AS [WO Start Date]
FROM [Plan].[fact_WO_Change_Table] AS w
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = w.[SKU Source]
 AND s.[SKU Number] = w.[SKU Number]
 AND s.[Branch Code] = w.[Branch Code]
JOIN [Plan].[EDW_Decode_Table] AS d
  ON d.[Code] = w.[Field Value]
 AND d.[Source System ID] = w.[Source System ID]
 AND d.[Code Name] = 'WO Status Code'
WHERE w.[Field Name] = 'order status'
  AND w.[Field Value] = '40'
  AND w.[Transaction Date (YYYYMMDD)] >= ?
GROUP BY
    w.[SKU Source],
    w.[SKU Number],
    w.[Branch Code],
    CONVERT(varchar(100), w.[WO Number]);
"""


CAPTURE_END_SQL = SCOPE_CTE + r"""
SELECT
    s.[SKU Source],
    i.item_nbr AS [SKU Number],
    i.plant_cd AS [Branch Code],
    RIGHT(i.lot_nbr,
        LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr)) AS lot_nbr,
    MIN(CONVERT(date,
        CONVERT(varchar(8), i.capture_dt_yyyymmdd))) AS EndDate
FROM [Plan].[EDP_f_invntry_bal_dly_hist] AS i
JOIN TopScopeKeys AS s
  ON s.[SKU Number] = i.item_nbr
 AND s.[Branch Code] = i.plant_cd
 AND s.[Source System ID] =
        CASE
            WHEN i.src_sys_cd = 'e1lsg' THEN 'E1'
            WHEN i.src_sys_cd = 'saplsg' THEN 'ABI'
        END
WHERE i.lot_status_cd IN ('M', 'none')
  AND i.lot_nbr <> 'none'
  AND i.src_sys_cd = 'e1lsg'
  AND i.capture_dt_yyyymmdd >= ?
GROUP BY
    s.[SKU Source],
    i.item_nbr,
    i.plant_cd,
    RIGHT(i.lot_nbr,
        LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr));
"""


PO_ORDER_SQL = SCOPE_CTE + r"""
SELECT
    p.[SKU Source],
    p.[SKU Number],
    LEFT(p.[Branch Code], 4) AS [Branch Code],
    p.[PO Number],
    p.[PO Line],
    MIN(p.[Date - Created]) AS order_date
FROM [Plan].[CDW_PO_Table] AS p
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = p.[SKU Source]
 AND s.[SKU Number] = p.[SKU Number]
 AND s.[Branch Code] = p.[Branch Code]
WHERE p.[PO Line Status Code] = '999'
  AND p.[SKU Source] = 'EDW-Agile'
  AND p.[Date - Created] >= ?
GROUP BY
    p.[SKU Source],
    p.[SKU Number],
    LEFT(p.[Branch Code], 4),
    p.[PO Number],
    p.[PO Line];
"""


PO_RECEIPT_SQL = SCOPE_CTE + r"""
SELECT
    p.[SKU Source],
    p.[SKU Number],
    LEFT(p.[Branch Code], 4) AS [Branch Code],
    p.[PO Number],
    p.[PO Line Number] AS [PO Line],
    MIN(CONVERT(date,
        CONVERT(varchar(8), p.[Receipt Date (YYYYMMDD)]))) AS receipt_date
FROM [Plan].[CDW_Receipts_Table] AS p
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = p.[SKU Source]
 AND s.[SKU Number] = p.[SKU Number]
 AND s.[Branch Code] = p.[Branch Code]
WHERE p.[SKU Source] = 'EDW-Agile'
GROUP BY
    p.[SKU Source],
    p.[SKU Number],
    LEFT(p.[Branch Code], 4),
    p.[PO Number],
    p.[PO Line Number];
"""


LEAD_TIME_DETAIL_SQL = SCOPE_CTE + r""",
WOStart AS
(
    SELECT
        w.[SKU Source],
        w.[SKU Number],
        w.[Branch Code],
        CONVERT(varchar(100), w.[WO Number]) AS [WO Number],
        MIN(CONVERT(date,
            CONVERT(varchar(8), w.[Transaction Date (YYYYMMDD)])))
            AS [WO Start Date]
    FROM [Plan].[fact_WO_Change_Table] AS w
    JOIN TopScopeKeys AS s
      ON s.[SKU Source] = w.[SKU Source]
     AND s.[SKU Number] = w.[SKU Number]
     AND s.[Branch Code] = w.[Branch Code]
    JOIN [Plan].[EDW_Decode_Table] AS d
      ON d.[Code] = w.[Field Value]
     AND d.[Source System ID] = w.[Source System ID]
     AND d.[Code Name] = 'WO Status Code'
    WHERE w.[Field Name] = 'order status'
      AND w.[Field Value] = '40'
      AND w.[Transaction Date (YYYYMMDD)] >= ?
    GROUP BY
        w.[SKU Source],
        w.[SKU Number],
        w.[Branch Code],
        CONVERT(varchar(100), w.[WO Number])
),
CaptureEnd AS
(
    SELECT
        s.[SKU Source],
        i.item_nbr AS [SKU Number],
        i.plant_cd AS [Branch Code],
        RIGHT(i.lot_nbr,
            LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr)) AS lot_nbr,
        MIN(CONVERT(date,
            CONVERT(varchar(8), i.capture_dt_yyyymmdd))) AS EndDate
    FROM [Plan].[EDP_f_invntry_bal_dly_hist] AS i
    JOIN TopScopeKeys AS s
      ON s.[SKU Number] = i.item_nbr
     AND s.[Branch Code] = i.plant_cd
     AND s.[Source System ID] =
            CASE
                WHEN i.src_sys_cd = 'e1lsg' THEN 'E1'
                WHEN i.src_sys_cd = 'saplsg' THEN 'ABI'
            END
    WHERE i.lot_status_cd IN ('M', 'none')
      AND i.lot_nbr <> 'none'
      AND i.src_sys_cd = 'e1lsg'
      AND i.capture_dt_yyyymmdd >= ?
    GROUP BY
        s.[SKU Source],
        i.item_nbr,
        i.plant_cd,
        RIGHT(i.lot_nbr,
            LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr))
)
SELECT
    s.[SKU Source],
    s.[SKU Number],
    LEFT(s.[Branch Code], 4) AS [Branch Code],
    s.[WO Number],
    s.[WO Start Date],
    e.EndDate AS [WO End Date],
    DATEDIFF(day, s.[WO Start Date], e.EndDate)
        AS [Lead Time Days]
FROM WOStart AS s
JOIN CaptureEnd AS e
  ON e.[SKU Source] = s.[SKU Source]
 AND e.[SKU Number] = s.[SKU Number]
 AND e.[Branch Code] = s.[Branch Code]
 AND e.lot_nbr = s.[WO Number]
WHERE e.EndDate >= s.[WO Start Date];
"""
