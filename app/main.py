"""FastAPI 入口：两份 CSV 的成套装载 + 设备/端口查档。

启动：
    docker compose up --build
或本地：
    DATABASE_URL=postgresql://... uvicorn app.main:app --host 0.0.0.0 --port 8000

交互式文档：http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import __version__
from .csvio import (
    DEVICE_HEADER_ALIASES,
    DEVICE_REQUIRED,
    PORT_HEADER_ALIASES,
    PORT_REQUIRED,
    CsvFormatError,
    parse_csv_bytes,
)
from .database import close_pool, db_ping, init_pool
from .importer import run_import
from .queries import clamp_limit, get_device, get_port, list_devices, list_ports, stats
from .schemas import DeviceOut, ImportReport, PortOut

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("dpi.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_pool()
    logger.info("device-port import service v%s started", __version__)
    try:
        yield
    finally:
        close_pool()


app = FastAPI(
    title="机房设备-端口成套装载服务",
    description=(
        "接收 devices.csv 与 ports.csv 两份 CSV，按设备表顺序把"
        "“设备 + 其全部端口（含自己的上联端口）”以数据库外键约束成套装入 PostgreSQL；"
        "坏组整组退回并标注 CSV 行号与原因；支持整批修正重送与幂等沿用；提供查档接口。"
    ),
    version=__version__,
    lifespan=lifespan,
)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "device-port-import",
        "version": __version__,
        "endpoints": {
            "health": "GET /api/health",
            "import_csv": "POST /api/imports/device-ports (multipart: devices, ports)",
            "stats": "GET /api/stats",
            "list_devices": "GET /api/devices?q=&limit=&offset=",
            "get_device": "GET /api/devices/{device_code}",
            "list_ports": "GET /api/ports?device_code=&serial=&limit=&offset=",
            "get_port": "GET /api/ports/{port_serial}",
            "docs": "/docs",
        },
    }


@app.get("/api/health", tags=["meta"])
def health() -> dict:
    if db_ping():
        return {"status": "ok", "database": "up"}
    return JSONResponse(status_code=503, content={"status": "error", "database": "down"})


@app.get("/api/stats", tags=["query"])
def get_stats() -> dict:
    try:
        return stats()
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"数据库不可用：{exc}") from exc


@app.post(
    "/api/imports/device-ports",
    response_model=ImportReport,
    tags=["import"],
    summary="上传两份 CSV 成套装载（multipart 字段名：devices、ports）",
)
async def import_device_ports(
    devices: UploadFile = File(..., description="设备 CSV，须含 device_code, device_name, uplink_port_serial"),
    ports: UploadFile = File(..., description="端口 CSV，须含 port_serial, device_code, port_name"),
) -> ImportReport:
    device_bytes = await devices.read()
    port_bytes = await ports.read()
    if not device_bytes:
        raise HTTPException(status_code=400, detail={"code": "EMPTY_FILE", "message": "devices 上传内容为空"})
    if not port_bytes:
        raise HTTPException(status_code=400, detail={"code": "EMPTY_FILE", "message": "ports 上传内容为空"})

    try:
        device_csv = parse_csv_bytes(
            device_bytes,
            "devices.csv",
            DEVICE_REQUIRED,
            DEVICE_HEADER_ALIASES,
            original_name=devices.filename or "devices.csv",
        )
        port_csv = parse_csv_bytes(
            port_bytes,
            "ports.csv",
            PORT_REQUIRED,
            PORT_HEADER_ALIASES,
            original_name=ports.filename or "ports.csv",
        )
    except CsvFormatError as exc:
        # 表头缺失/编码错误等请求级问题：400 + 结构化原因
        raise HTTPException(
            status_code=400,
            detail={"code": "CSV_FORMAT_ERROR", "message": exc.message, "details": exc.details},
        ) from exc

    try:
        report = await run_in_threadpool(run_import, device_csv, port_csv)
    except psycopg.OperationalError as exc:
        logger.exception("database unavailable during import")
        raise HTTPException(status_code=503, detail={"code": "DB_UNAVAILABLE", "message": str(exc)}) from exc

    return ImportReport(**report)


@app.get("/api/devices", response_model=dict, tags=["query"], summary="设备列表（含每台设备的端口清单）")
def api_list_devices(
    q: str | None = Query(default=None, description="按设备编码/名称/机房/机柜模糊搜索"),
    limit: int | None = Query(default=None, ge=1),
    offset: int = Query(default=0, ge=0),
) -> dict:
    try:
        rows, total = list_devices(q, clamp_limit(limit), offset)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"数据库查询失败：{exc}") from exc
    return {"total": total, "limit": clamp_limit(limit), "offset": offset, "items": rows}


@app.get(
    "/api/devices/{device_code}",
    response_model=DeviceOut,
    tags=["query"],
    summary="设备详情：设备资料 + 全部端口 + 上联端口对象",
)
def api_get_device(device_code: str) -> DeviceOut:
    try:
        row = get_device(device_code)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"数据库查询失败：{exc}") from exc
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "DEVICE_NOT_FOUND", "device_code": device_code})
    return DeviceOut(**row)


@app.get("/api/ports", response_model=dict, tags=["query"], summary="端口列表（可按设备/序列号过滤）")
def api_list_ports(
    device_code: str | None = Query(default=None, description="按所属设备编码精确过滤"),
    serial: str | None = Query(default=None, description="按端口序列号模糊过滤"),
    limit: int | None = Query(default=None, ge=1),
    offset: int = Query(default=0, ge=0),
) -> dict:
    try:
        rows, total = list_ports(device_code, serial, clamp_limit(limit), offset)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"数据库查询失败：{exc}") from exc
    return {"total": total, "limit": clamp_limit(limit), "offset": offset, "items": rows}


@app.get(
    "/api/ports/{port_serial}",
    response_model=PortOut,
    tags=["query"],
    summary="端口详情：端口资料 + 所属设备",
)
def api_get_port(port_serial: str) -> PortOut:
    try:
        row = get_port(port_serial)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"数据库查询失败：{exc}") from exc
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "PORT_NOT_FOUND", "port_serial": port_serial})
    # PortOut 没有嵌套 device 字段，剔除查询附加的 device 键
    row.pop("device", None)
    return PortOut(**row)
