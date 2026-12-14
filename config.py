from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")


def _csv_env(name: str) -> tuple[str, ...]:
    value = os.getenv(name, "")
    return tuple(x.strip() for x in value.split(",") if x.strip())


@dataclass(frozen=True)
class Settings:
    server: str
    database: str
    driver: str
    trusted_connection: bool
    username: str | None
    password: str | None
    platform: str
    inventory_type: str
    start_date: str
    data_dir: Path
    service_level_z: float
    service_level_99_z: float
    scope_limit: int
    sku_filter: tuple[str, ...]
    branch_filter: tuple[str, ...]
    lead_time_start_date: str = "2025-01-01"
    po_iqr_multiplier: float = 3.0
    po_iqr_min_records: int = 20
    po_iqr_min_buffer_days: float = 7.0
    include_bom: bool = True
    bom_query_timeout_seconds: int = 180
    min_lead_time_records: int = 10

    def __post_init__(self):
        if not isinstance(self.min_lead_time_records, int) or self.min_lead_time_records < 2:
            raise ValueError("ICT_MIN_LEAD_TIME_RECORDS must be an integer of at least 2")

    @classmethod
    def from_env(cls) -> "Settings":
        trusted = os.getenv("MSSQL_TRUSTED_CONNECTION", "yes").lower() in {
            "1", "true", "yes", "y"
        }
        return cls(
            server=os.getenv(
                "MSSQL_SERVER", "awsu1-07wp6d03d.amer.thermo.com"
            ),
            database=os.getenv("MSSQL_DATABASE", "MIDB"),
            driver=os.getenv("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server"),
            trusted_connection=trusted,
            username=os.getenv("MSSQL_USERNAME") or None,
            password=os.getenv("MSSQL_PASSWORD") or None,
            platform=os.getenv("ICT_PLATFORM", "Genetic Sciences"),
            inventory_type=os.getenv("ICT_INVENTORY_TYPE", "FG"),
            start_date=os.getenv("ICT_START_DATE", "2025-11-29"),
            lead_time_start_date=os.getenv("ICT_LEAD_TIME_START_DATE", "2025-01-01"),
            po_iqr_multiplier=float(os.getenv("ICT_PO_IQR_MULTIPLIER", "3.0")),
            po_iqr_min_records=int(os.getenv("ICT_PO_IQR_MIN_RECORDS", "20")),
            po_iqr_min_buffer_days=float(os.getenv("ICT_PO_IQR_MIN_BUFFER_DAYS", "7")),
            include_bom=os.getenv("ICT_INCLUDE_BOM", "yes").lower() in {"1", "true", "yes", "y"},
            bom_query_timeout_seconds=int(os.getenv("ICT_BOM_QUERY_TIMEOUT_SECONDS", "180")),
            min_lead_time_records=int(os.getenv("ICT_MIN_LEAD_TIME_RECORDS", "10")),
            data_dir=Path(os.getenv("ICT_DATA_DIR", str(ROOT / "data"))),
            service_level_z=float(os.getenv("ICT_SERVICE_LEVEL_Z", "1.8808")),
            service_level_99_z=float(
                os.getenv("ICT_SERVICE_LEVEL_99_Z", "2.3263")
            ),
            scope_limit=max(0, int(os.getenv("ICT_SCOPE_LIMIT", "5000"))),
            sku_filter=_csv_env("ICT_SKUS"),
            branch_filter=_csv_env("ICT_BRANCHES"),
        )

    def connection_string(self) -> str:
        parts = [
            f"DRIVER={{{self.driver}}}",
            f"SERVER={self.server}",
            f"DATABASE={self.database}",
            "Encrypt=yes",
            "TrustServerCertificate=yes",
        ]
        if self.trusted_connection:
            parts.append("Trusted_Connection=yes")
        else:
            if not self.username or not self.password:
                raise RuntimeError(
                    "Set MSSQL_USERNAME and MSSQL_PASSWORD when "
                    "MSSQL_TRUSTED_CONNECTION=no."
                )
            parts.extend([f"UID={self.username}", f"PWD={self.password}"])
        return ";".join(parts)
