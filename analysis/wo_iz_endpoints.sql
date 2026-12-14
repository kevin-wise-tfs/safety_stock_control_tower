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
    MIN(w.transaction_dt_yyyymmdd) AS FirstIZKey,
    COUNT_BIG(*) AS IZRows
FROM [Plan].[EDP_f_invntry_txn] AS w
JOIN ScopeKeys AS s
  ON s.[SKU Number] = w.item_nbr AND s.[Branch Code] = w.plant_cd
JOIN WOKeys AS k
  ON k.[SKU Number] = w.item_nbr AND k.[Branch Code] = w.plant_cd
 AND k.[WO Number] = RIGHT(w.lot_nbr, LEN(w.lot_nbr) - CHARINDEX('*', w.lot_nbr))
WHERE w.src_sys_cd = 'e1lsg'
  AND w.transaction_type_cd = 'IZ'
  AND w.transaction_dt_yyyymmdd >= @StartKey
  AND w.transaction_dt_yyyymmdd <= @ThroughKey
GROUP BY k.[SKU Source], k.[SKU Number], k.[Branch Code], k.[WO Number]
OPTION (RECOMPILE);
