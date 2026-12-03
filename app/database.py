"""PostgreSQL 连接池与表结构初始化。

关系模型（两条关系都由数据库外键约束保证）：

* ``ports.device_code`` -> ``devices.device_code``：端口必须引用所属设备，
  即时校验；
* ``devices.uplink_port_serial`` -> ``ports.port_serial``：设备必须指定
  自己的上联端口。由于“设备行 + 端口行”在同一个组事务里按“先设备后端口”
  的顺序写入，这条外键声明为 ``DEFERRABLE INITIALLY DEFERRED``，
  在事务提交时统一校验——它仍然是一条真正的数据库外键约束。

另外用一个延迟的约束触发器保证“设备的上联端口确实归属于该设备”
（成套语义），应用层校验之外再兜一层数据库防线。
"""

from __future__ import annotations

import logging

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings

logger = logging.getLogger("dpi.db")

pool: ConnectionPool | None = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS devices (
    device_code          TEXT PRIMARY KEY,
    device_name          TEXT NOT NULL,
    site                 TEXT NOT NULL DEFAULT '',
    rack                 TEXT NOT NULL DEFAULT '',
    uplink_port_serial   TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ports (
    port_serial   TEXT PRIMARY KEY,
    device_code   TEXT NOT NULL,
    port_name     TEXT NOT NULL,
    port_type     TEXT NOT NULL DEFAULT '',
    speed_mbps    INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ports_device_fkey
        FOREIGN KEY (device_code) REFERENCES devices (device_code)
);

CREATE INDEX IF NOT EXISTS idx_ports_device_code ON ports (device_code);

-- 设备 -> 上联端口 的外键（延迟到提交时校验，以支持组内先插设备、后插端口）
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'devices_uplink_port_fkey'
    ) THEN
        ALTER TABLE devices
            ADD CONSTRAINT devices_uplink_port_fkey
            FOREIGN KEY (uplink_port_serial) REFERENCES ports (port_serial)
            DEFERRABLE INITIALLY DEFERRED;
    END IF;
END $$;

-- 上联端口必须属于本设备：数据库层面的成套一致性约束（延迟触发器）
CREATE OR REPLACE FUNCTION check_device_uplink_owner()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM ports p
        WHERE p.port_serial = NEW.uplink_port_serial
          AND p.device_code = NEW.device_code
    ) THEN
        RAISE EXCEPTION 'device % uplink port % is not owned by this device',
            NEW.device_code, NEW.uplink_port_serial
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS devices_uplink_owner_trg ON devices;

CREATE CONSTRAINT TRIGGER devices_uplink_owner_trg
    AFTER INSERT OR UPDATE OF uplink_port_serial, device_code
    ON devices
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION check_device_uplink_owner();
"""


def init_pool() -> ConnectionPool:
    """创建连接池并确保 schema 就绪（应用启动时调用一次）。"""
    global pool
    if pool is not None:
        return pool

    pool = ConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        open=True,
        kwargs={"row_factory": dict_row},
    )
    # 等待连接池建立，数据库未就绪时快速失败而不是静默退化为不可用
    pool.wait(timeout=30)

    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(SCHEMA_SQL)
    logger.info("database schema ready at %s", _mask_url(settings.database_url))
    return pool


def close_pool() -> None:
    global pool
    if pool is not None:
        pool.close()
        pool = None


def get_pool() -> ConnectionPool:
    if pool is None:
        return init_pool()
    return pool


def _mask_url(url: str) -> str:
    """日志里隐藏密码。"""
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest:
        cred, host = rest.rsplit("@", 1)
        if ":" in cred:
            user = cred.split(":", 1)[0]
            cred = f"{user}:***"
        return f"{scheme}://{cred}@{host}"
    return url


def db_ping() -> bool:
    try:
        with get_pool().connection() as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.Error:
        logger.exception("database ping failed")
        return False
