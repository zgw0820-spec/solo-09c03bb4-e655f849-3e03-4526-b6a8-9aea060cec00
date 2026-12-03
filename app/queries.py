"""查档接口的数据读取。所有查询走连接池的独立连接，与装载线程互不阻塞。"""

from __future__ import annotations

from typing import Any

import psycopg

from .config import settings
from .database import get_pool


def list_devices(q: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    pool = get_pool()
    like = f"%{q.strip()}%" if q and q.strip() else None
    where = ""
    params: list[Any] = []
    if like is not None:
        where = "WHERE d.device_code ILIKE %s OR d.device_name ILIKE %s OR d.site ILIKE %s OR d.rack ILIKE %s"
        params.extend([like, like, like, like])

    with pool.connection() as conn:
        total = conn.execute(f"SELECT count(*) AS c FROM devices d {where}", params).fetchone()["c"]
        rows = conn.execute(
            f"""
            SELECT d.device_code, d.device_name, d.site, d.rack, d.uplink_port_serial,
                   d.created_at, d.updated_at,
                   COALESCE(
                       (SELECT json_agg(p ORDER BY p.port_serial)
                          FROM ports p WHERE p.device_code = d.device_code),
                       '[]'::json
                   ) AS ports
            FROM devices d
            {where}
            ORDER BY d.device_code
            LIMIT %s OFFSET %s
            """,
            [*params, limit, offset],
        ).fetchall()
    return [dict(r) for r in rows], int(total)


def get_device(device_code: str) -> dict[str, Any] | None:
    pool = get_pool()
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT d.device_code, d.device_name, d.site, d.rack, d.uplink_port_serial,
                   d.created_at, d.updated_at,
                   COALESCE(
                       (SELECT json_agg(p ORDER BY p.port_serial)
                          FROM ports p WHERE p.device_code = d.device_code),
                       '[]'::json
                   ) AS ports,
                   (SELECT to_jsonb(u) FROM ports u
                     WHERE u.port_serial = d.uplink_port_serial) AS uplink_port
            FROM devices d
            WHERE d.device_code = %s
            """,
            [device_code],
        ).fetchone()
    return dict(row) if row else None


def list_ports(
    device_code: str | None, serial: str | None, limit: int, offset: int
) -> tuple[list[dict[str, Any]], int]:
    pool = get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if device_code and device_code.strip():
        clauses.append("p.device_code = %s")
        params.append(device_code.strip())
    if serial and serial.strip():
        clauses.append("p.port_serial ILIKE %s")
        params.append(f"%{serial.strip()}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with pool.connection() as conn:
        total = conn.execute(
            f"SELECT count(*) AS c FROM ports p {where}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"""
            SELECT p.port_serial, p.device_code, p.port_name, p.port_type,
                   p.speed_mbps, p.created_at, p.updated_at,
                   d.device_name AS device_name, d.site AS site, d.rack AS rack
            FROM ports p
            JOIN devices d ON d.device_code = p.device_code
            {where}
            ORDER BY p.port_serial
            LIMIT %s OFFSET %s
            """,
            [*params, limit, offset],
        ).fetchall()
    return [dict(r) for r in rows], int(total)


def get_port(port_serial: str) -> dict[str, Any] | None:
    pool = get_pool()
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT p.port_serial, p.device_code, p.port_name, p.port_type,
                   p.speed_mbps, p.created_at, p.updated_at,
                   d.device_name AS device_name, d.site AS site, d.rack AS rack,
                   (SELECT to_jsonb(dv) FROM devices dv
                     WHERE dv.device_code = p.device_code) AS device
            FROM ports p
            JOIN devices d ON d.device_code = p.device_code
            WHERE p.port_serial = %s
            """,
            [port_serial],
        ).fetchone()
    return dict(row) if row else None


def stats() -> dict[str, int]:
    pool = get_pool()
    with pool.connection() as conn:
        d = conn.execute("SELECT count(*) AS c FROM devices").fetchone()["c"]
        p = conn.execute("SELECT count(*) AS c FROM ports").fetchone()["c"]
        uplinks = conn.execute(
            """
            SELECT count(*) AS c FROM devices d
            JOIN ports p ON p.port_serial = d.uplink_port_serial
                        AND p.device_code = d.device_code
            """
        ).fetchone()["c"]
    return {"devices": int(d), "ports": int(p), "self_owned_uplinks": int(uplinks)}


def clamp_limit(limit: int | None) -> int:
    if limit is None or limit <= 0:
        return min(100, settings.query_limit_max)
    return min(limit, settings.query_limit_max)
