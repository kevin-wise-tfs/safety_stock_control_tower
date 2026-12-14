WITH WOKeys AS
(
    SELECT [SKU Source], [SKU Number], [Branch Code], [WO Number]
    FROM OPENJSON(@WOKeysJson)
    WITH
    (
        [SKU Source] varchar(50) '$."SKU Source"',
        [SKU Number] varchar(50) '$."SKU Number"',
        [Branch Code] varchar(50) '$."Branch Code"',
        [WO Number] varchar(100) '$."WO Number"'
    )
),
ScopeKeys AS
(
    SELECT DISTINCT [SKU Number], [Branch Code] FROM WOKeys
)
SELECT
    k.[SKU Source], k.[SKU Number], k.[Branch Code], k.[WO Number],
    MIN(i.capture_dt_yyyymmdd) AS FirstAnyCaptureKey,
    MIN(CASE WHEN i.lot_status_cd IN ('M', 'none')
        THEN i.capture_dt_yyyymmdd END) AS FirstQualifyingCaptureKey,
    MIN(CASE WHEN i.lot_status_cd IN ('M', 'none') AND i.qty_on_hand > 0
        THEN i.capture_dt_yyyymmdd END) AS FirstPositiveQualifyingCaptureKey,
    COUNT_BIG(*) AS CaptureRows
FROM [Plan].[EDP_f_invntry_bal_dly_hist] AS i
JOIN ScopeKeys AS s
  ON s.[SKU Number] = i.item_nbr AND s.[Branch Code] = i.plant_cd
JOIN WOKeys AS k
  ON k.[SKU Number] = i.item_nbr AND k.[Branch Code] = i.plant_cd
 AND k.[WO Number] = RIGHT(i.lot_nbr, LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr))
WHERE i.src_sys_cd = 'e1lsg'
  AND i.lot_nbr <> 'none'
  AND i.capture_dt_yyyymmdd >= @StartKey
  AND i.capture_dt_yyyymmdd <= @ThroughKey
GROUP BY k.[SKU Source], k.[SKU Number], k.[Branch Code], k.[WO Number]
OPTION (RECOMPILE);
