"""BOM and component-history queries, scoped independently of FG attributes."""

from queries import CAPTURE_END_SQL, PO_ORDER_SQL, PO_RECEIPT_SQL, SCOPE_CTE, WO_START_SQL


# One deduplicated JSON key list is passed to each extract. No temporary table
# or repeat expansion of the FG master/supplier/transit scope is required.
KEY_SCOPE_CTE = r"""
WITH TopScopeKeys AS
(
    SELECT DISTINCT [SKU Source], [Source System ID], [SKU Number], [Branch Code]
    FROM OPENJSON(CAST(? AS nvarchar(max)))
    WITH
    (
        [SKU Source] varchar(50) '$."SKU Source"',
        [Source System ID] varchar(50) '$."Source System ID"',
        [SKU Number] varchar(50) '$."SKU Number"',
        [Branch Code] varchar(50) '$."Branch Code"'
    )
)
"""


BOM_SQL = KEY_SCOPE_CTE + r"""
SELECT
    b.[SKU Source], b.[Source System ID],
    LEFT(b.[Branch Code], 4) AS [Branch Code],
    b.[Top Level SKU Number], b.[Parent SKU Number], b.[Component SKU Number],
    b.[Variable Standard Quantity], b.[Fixed Standard Quantity], b.[BOM Level]
FROM [Plan].[SVC_Multi_Level_BOM] AS b
WHERE EXISTS
(
    SELECT 1 FROM TopScopeKeys AS f
    WHERE f.[SKU Source] = b.[SKU Source]
      AND f.[SKU Number] = b.[Top Level SKU Number]
)
OPTION (RECOMPILE);
"""


COMPONENT_MASTER_SQL = KEY_SCOPE_CTE + r"""
SELECT DISTINCT
    m.[SKU Source], m.[Source System ID], m.[SKU Number],
    LEFT(m.[Branch Code], 4) AS [Branch Code],
    m.[SKU Name], m.[Inventory Type],
    TRY_CONVERT(float, m.[Safety Stock]) AS [Safety Stock]
FROM [Plan].[EDW_Master_Branch_Table] AS m
JOIN TopScopeKeys AS s
  ON s.[SKU Source] = m.[SKU Source]
 AND s.[Source System ID] = m.[Source System ID]
 AND s.[SKU Number] = m.[SKU Number]
 AND s.[Branch Code] = LEFT(m.[Branch Code], 4)
OPTION (RECOMPILE);
"""


def _component_query(template: str) -> str:
    if not template.startswith(SCOPE_CTE):
        raise ValueError("Expected an existing scoped lead-time query")
    return KEY_SCOPE_CTE + template[len(SCOPE_CTE):].rstrip().removesuffix(";") + "\nOPTION (RECOMPILE);"


COMPONENT_WO_START_SQL = _component_query(WO_START_SQL).replace(
    "AND s.[Branch Code] = w.[Branch Code]",
    "AND s.[Branch Code] = w.[Branch Code]\n AND s.[Source System ID] = w.[Source System ID]",
)
COMPONENT_CAPTURE_END_SQL = _component_query(CAPTURE_END_SQL)
COMPONENT_PO_ORDER_SQL = _component_query(PO_ORDER_SQL)
COMPONENT_PO_RECEIPT_SQL = _component_query(PO_RECEIPT_SQL).replace(
    "AND s.[Branch Code] = p.[Branch Code]",
    "AND s.[Branch Code] = p.[Branch Code]\n AND s.[Source System ID] = p.[Source System ID]",
)
