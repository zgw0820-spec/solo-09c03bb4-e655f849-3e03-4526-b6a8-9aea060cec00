"""运行配置：全部可通过环境变量覆盖。"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = os.environ.get(
        "DATABASE_URL",
        "postgresql://importer:importer_pwd@127.0.0.1:5432/device_port",
    )
    log_level: str = os.environ.get("LOG_LEVEL", "info").lower()
    db_pool_min: int = int(os.environ.get("DB_POOL_MIN", "1"))
    db_pool_max: int = int(os.environ.get("DB_POOL_MAX", "10"))
    query_limit_max: int = int(os.environ.get("QUERY_LIMIT_MAX", "500"))


settings = Settings()
