SELECT
    'Inventory Capture' AS RecordType, i.src_sys_cd AS SourceCode,
    i.plant_cd AS BranchCode, i.lot_nbr AS LotNumber,
    i.lot_status_cd AS LotStatus, i.location_cd AS LocationCode,
    CAST(NULL AS varchar(50)) AS TransactionType,
    MIN(i.capture_dt_yyyymmdd) AS FirstDateKey,
    MAX(i.capture_dt_yyyymmdd) AS LastDateKey,
    COUNT_BIG(*) AS RecordCount, MAX(i.qty_on_hand) AS MaxQtyOnHand
FROM [Plan].[EDP_f_invntry_bal_dly_hist] AS i
WHERE i.item_nbr = @TargetItem AND i.plant_cd = @TargetBranch
  AND RIGHT(i.lot_nbr, LEN(i.lot_nbr) - CHARINDEX('*', i.lot_nbr)) = @TargetWO
  AND i.capture_dt_yyyymmdd >= @StartKey
  AND i.capture_dt_yyyymmdd <= @ThroughKey
GROUP BY i.src_sys_cd, i.plant_cd, i.lot_nbr, i.lot_status_cd, i.location_cd
UNION ALL
SELECT
    'Inventory Transaction', w.src_sys_cd, w.plant_cd, w.lot_nbr,
    CAST(NULL AS varchar(50)), w.location_cd, w.transaction_type_cd,
    MIN(w.transaction_dt_yyyymmdd), MAX(w.transaction_dt_yyyymmdd),
    COUNT_BIG(*), CAST(NULL AS float)
FROM [Plan].[EDP_f_invntry_txn] AS w
WHERE w.item_nbr = @TargetItem AND w.plant_cd = @TargetBranch
  AND RIGHT(w.lot_nbr, LEN(w.lot_nbr) - CHARINDEX('*', w.lot_nbr)) = @TargetWO
  AND w.transaction_dt_yyyymmdd >= @StartKey
  AND w.transaction_dt_yyyymmdd <= @ThroughKey
GROUP BY w.src_sys_cd, w.plant_cd, w.lot_nbr, w.location_cd, w.transaction_type_cd
OPTION (RECOMPILE);
