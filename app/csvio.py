"""两份 CSV 的解析。

* 保留每条数据的**物理行号**（表头为第 1 行，第一条数据为第 2 行），
  出错时直接把行号返回给调用方；
* 表头按规范英文名匹配，同时兼容常见中文列名；
* 完全空白的行跳过；字段缺失/非法由装载器逐条记录。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

# 规范字段 -> 可接受的表头别名（全部做 strip + 小写后比较；中文不受 lower 影响）
DEVICE_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "device_code": (
        "device_code", "device_id", "device", "code",
        "设备编码", "设备编号", "设备id", "设备ID", "设备代码",
    ),
    "device_name": (
        "device_name", "name", "hostname",
        "设备名称", "设备名", "主机名",
    ),
    "uplink_port_serial": (
        "uplink_port_serial", "uplink_serial", "uplink_sn",
        "uplink_port", "uplink", "uplink_port_sn",
        "上联端口序列号", "上联端口sn", "上联端口SN", "上联端口",
        "上行端口序列号", "上联口序列号", "上联口",
    ),
    "site": ("site", "location", "datacenter", "dc", "room", "机房", "站点", "数据中心"),
    "rack": ("rack", "rack_code", "rack_id", "cabinet", "机柜", "机架", "机柜编号"),
}

PORT_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "port_serial": (
        "port_serial", "serial", "serial_number", "sn", "port_sn",
        "端口序列号", "端口SN", "端口sn", "序列号", "端口序列",
    ),
    "device_code": (
        "device_code", "device_id", "device", "owner_device",
        "所属设备", "设备编码", "设备编号", "设备id", "设备ID",
    ),
    "port_name": (
        "port_name", "name", "interface", "ifname", "port",
        "端口名称", "端口名", "端口", "接口名称", "接口名",
    ),
    "port_type": ("port_type", "type", "media", "端口类型", "接口类型", "类型"),
    "speed_mbps": (
        "speed_mbps", "speed", "bandwidth_mbps", "bandwidth", "rate",
        "速率", "带宽", "速度", "端口速率", "速率mbps",
    ),
}

DEVICE_REQUIRED = ("device_code", "device_name", "uplink_port_serial")
PORT_REQUIRED = ("port_serial", "device_code", "port_name")


class CsvFormatError(Exception):
    """CSV 本身无法按约定解析（缺列、空文件、编码错误等）——对应 HTTP 400。"""

    def __init__(self, message: str, details: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or []


@dataclass
class CsvRow:
    file_label: str
    line: int  # 物理行号（含表头），从 1 开始
    values: dict[str, str] = field(default_factory=dict)


@dataclass
class ParsedCsv:
    file_label: str
    original_name: str
    headers: list[str]
    columns: dict[str, int]  # 规范字段 -> 原始表头列索引
    rows: list[CsvRow]


def _normalize(header: str) -> str:
    return header.strip().replace("﻿", "").lower()


def _resolve_columns(headers: list[str], aliases: dict[str, tuple[str, ...]]) -> dict[str, int]:
    normalized = [_normalize(h) for h in headers]
    columns: dict[str, int] = {}
    for canonical, names in aliases.items():
        wanted = {_normalize(n) for n in names}
        for idx, norm in enumerate(normalized):
            if norm in wanted:
                columns[canonical] = idx
                break
    return columns


def parse_csv_bytes(
    data: bytes,
    file_label: str,
    required: tuple[str, ...],
    aliases: dict[str, tuple[str, ...]],
    original_name: str | None = None,
) -> ParsedCsv:
    if not data or not data.strip():
        raise CsvFormatError(f"{file_label} 为空文件，需要上传 CSV 内容")

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvFormatError(
            f"{file_label} 不是合法的 UTF-8 文本（请另存为 UTF-8 CSV）：{exc.reason}",
        ) from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        all_rows = list(reader)
    except csv.Error as exc:
        raise CsvFormatError(f"{file_label} 的 CSV 语法无法解析：{exc}") from exc

    if not all_rows:
        raise CsvFormatError(f"{file_label} 没有任何内容")

    headers = [h.strip() for h in all_rows[0]]
    if not any(headers):
        raise CsvFormatError(f"{file_label} 缺少表头行")

    columns = _resolve_columns(headers, aliases)
    missing = [c for c in required if c not in columns]
    if missing:
        accepted = sorted({a for c in missing for a in aliases.get(c, (c,))})
        raise CsvFormatError(
            f"{file_label} 缺少必需列：{', '.join(missing)}；"
            f"表头需包含以下列名之一：{', '.join(accepted)}",
            details=[
                {"file": file_label, "missing_columns": missing, "headers": headers}
            ],
        )

    rows: list[CsvRow] = []
    for offset, raw in enumerate(all_rows[1:], start=2):
        # 完全空白的行（含只有分隔符/空格的行）跳过，不占用错误行号
        if not raw or not any((cell or "").strip() for cell in raw):
            continue
        values: dict[str, str] = {}
        for canonical, idx in columns.items():
            values[canonical] = raw[idx].strip() if idx < len(raw) and raw[idx] is not None else ""
        rows.append(CsvRow(file_label=file_label, line=offset, values=values))

    return ParsedCsv(
        file_label=file_label,
        original_name=original_name or file_label,
        headers=headers,
        columns=columns,
        rows=rows,
    )
