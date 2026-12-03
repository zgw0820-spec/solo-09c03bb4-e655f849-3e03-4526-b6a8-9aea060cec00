"""API 响应的 Pydantic 模型（同时用于 OpenAPI 文档）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class RowRef(BaseModel):
    file: str = Field(description="CSV 文件名/逻辑标签，如 devices.csv")
    line: int = Field(description="物理行号（表头=1，首条数据=2）")
    key: str | None = Field(default=None, description="该行的业务键，如设备编码/端口序列号")
    column: str | None = Field(default=None, description="相关列名（规范字段名）")


class Difference(BaseModel):
    field: str
    kind: Literal["device_field_changed", "port_attribute_changed", "port_added", "port_removed"]
    stored: Any = None
    submitted: Any = None
    rows: list[RowRef] = []


class ImportErrorItem(BaseModel):
    code: str = Field(description="机器可读错误码")
    message: str
    rows: list[RowRef] = []
    differences: list[Difference] = []
    existing_owner: str | None = None
    referenced_device: str | None = Field(default=None, description="游离端口引用的、设备表中缺失的设备编码")


class GroupResult(BaseModel):
    device_code: str
    device_line: int
    status: Literal["accepted", "reused", "rejected"]
    inserted_ports: int = 0
    port_count: int = 0
    errors: list[ImportErrorItem] = []


class BatchSummary(BaseModel):
    device_rows: int
    port_rows: int
    groups_total: int
    accepted: int
    reused: int
    rejected: int
    inserted_devices: int
    inserted_ports: int
    file_errors: int


class ImportReport(BaseModel):
    batch_id: str
    generated_at: datetime
    files: list[dict[str, Any]]
    summary: BatchSummary
    groups: list[GroupResult]
    file_errors: list[ImportErrorItem]
    ok: bool = Field(description="所有设备组均 accepted/reused 且无游离端口错误时为 true")


class PortOut(BaseModel):
    port_serial: str
    device_code: str
    port_name: str
    port_type: str
    speed_mbps: int | None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    device_name: str | None = None
    site: str | None = None


class DeviceOut(BaseModel):
    device_code: str
    device_name: str
    site: str
    rack: str
    uplink_port_serial: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    ports: list[dict[str, Any]] = []
    uplink_port: dict[str, Any] | None = None
