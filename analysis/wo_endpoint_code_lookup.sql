SELECT TOP (80) [Code Name], [Source System ID], [Code], [Description]
FROM [Plan].[EDW_Decode_Table]
WHERE [Source System ID] = 'E1'
  AND (
      ([Code] IN ('IZ','IC','IT','RT','IA')
       AND ([Code Name] LIKE '%Transaction%' OR [Code Name] LIKE '%Document%'))
      OR ([Code] IN ('M','none') AND [Code Name] LIKE '%Lot%')
  )
ORDER BY [Code Name], [Code];
