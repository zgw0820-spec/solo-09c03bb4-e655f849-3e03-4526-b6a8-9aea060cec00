"""成套装载的业务编排。

语义约定（与 README 一致）：

* 一个“组” = devices.csv 中的一行设备 + ports.csv 中 ``device_code``
  等于该设备编码的全部端口行（含它自己的上联端口）。
* 严格按 devices.csv 的行顺序处理各组；每组一个独立数据库事务，
  设备与其全部端口要么一起提交、要么一起回滚。因此装载进行中，
  已提交的组立即可查，且任何时刻都不会出现“设备可见但端口不全”。
* 同批内端口序列号争用（重复行 / 跨设备组共用）时，靠前的设备组先提交
  占用序列号，靠后的组触发唯一约束并被整组退回，错误中标注相关行号。
* 已入库的设备组：提交内容与库中“设备资料 + 端口清单”完全一致则
  ``reused``（沿用，不写库）；任一字段或端口清单有变化则整组
  ``rejected``（GROUP_CHANGED），不覆盖既有资料。
* ports.csv 中引用了 devices.csv 不存在设备的行属于“游离端口”，
  记入 ``file_errors`` 并使整批 ``ok=false``。
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import psycopg

from .csvio import (
    DEVICE_REQUIRED,
    PORT_REQUIRED,
    ParsedCsv,
    CsvRow,
)
from .database import get_pool

logger = logging.getLogger("dpi.importer")

# 错误码
E_MISSING_FIELD = "MISSING_FIELD"
E_INVALID_SPEED = "INVALID_SPEED"
E_DUP_DEVICE_IN_FILE = "DUPLICATE_DEVICE_CODE_IN_FILE"
E_DUP_PORT_IN_GROUP = "DUPLICATE_PORT_SERIAL_IN_GROUP"
E_UPLINK_MISSING = "UPLINK_PORT_MISSING"
E_ORPHAN_PORT = "ORPHAN_PORT_DEVICE"
E_GROUP_CHANGED = "GROUP_CHANGED"
E_PORT_CONFLICT = "PORT_SERIAL_CONFLICT"
E_DEVICE_CONFLICT = "DEVICE_CODE_CONFLICT"
E_FK = "FOREIGN_KEY_VIOLATION"
E_UPLINK_OWNER = "UPLINK_NOT_OWNED"
E_CONSTRAINT = "CONSTRAINT_VIOLATION"
E_DB = "DATABASE_ERROR"


def ref(file: str, line: int, key: str | None = None, column: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"file": file, "line": line}
    if key is not None:
        item["key"] = key
    if column is not None:
        item["column"] = column
    return item


def error(code: str, message: str, rows: list[dict] | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message, "rows": rows or []}
    out.update(extra)
    return out


# --------------------------------------------------------------------------- #
# 数据库读写
# --------------------------------------------------------------------------- #

def _fetch_existing_group(device_code: str) -> dict[str, Any] | None:
    """读取已入库设备及其端口清单；不存在返回 None。"""
    pool = get_pool()
    with pool.connection() as conn:
        device = conn.execute(
            """
            SELECT device_code, device_name, site, rack, uplink_port_serial
            FROM devices WHERE device_code = %s
            """,
            [device_code],
        ).fetchone()
        if device is None:
            return None
        port_rows = conn.execute(
            """
            SELECT port_serial, device_code, port_name, port_type, speed_mbps
            FROM ports WHERE device_code = %s
            ORDER BY port_serial
            """,
            [device_code],
        ).fetchall()
    return {"device": dict(device), "ports": [dict(p) for p in port_rows]}


def _find_port_owner(port_serial: str) -> str | None:
    pool = get_pool()
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT device_code FROM ports WHERE port_serial = %s",
            [port_serial],
        ).fetchone()
    return row["device_code"] if row else None


def _insert_group(
    device: CsvRow,
    code: str,
    name: str,
    site: str,
    rack: str,
    uplink: str,
    ports: list[tuple[CsvRow, str, str, str, int | None]],
) -> None:
    """在单个事务内插入“设备 + 全部端口”。失败自动回滚并抛出 psycopg 异常。"""
    pool = get_pool()
    conn = pool.getconn()
    try:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO devices
                    (device_code, device_name, site, rack, uplink_port_serial)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [code, name, site, rack, uplink],
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO ports
                        (port_serial, device_code, port_name, port_type, speed_mbps)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    [
                        [serial, code, pname, ptype, speed]
                        for _, serial, pname, ptype, speed in ports
                    ],
                )
    finally:
        pool.putconn(conn)


# --------------------------------------------------------------------------- #
# 比对（幂等重送）
# --------------------------------------------------------------------------- #

def _compare_with_existing(
    existing: dict[str, Any],
    device_row: CsvRow,
    name: str,
    site: str,
    rack: str,
    uplink: str,
    submitted_ports: list[tuple[CsvRow, str, str, str, int | None]],
) -> list[dict[str, Any]]:
    """返回差异列表；空列表表示“设备资料 + 端口清单完全相同”。"""
    diffs: list[dict[str, Any]] = []
    dev = existing["device"]
    dlabel = device_row.file_label

    device_fields = (
        ("device_name", "设备名称", name, dev["device_name"]),
        ("site", "机房/站点", site, dev["site"] or ""),
        ("rack", "机柜/机架", rack, dev["rack"] or ""),
        ("uplink_port_serial", "上联端口序列号", uplink, dev["uplink_port_serial"]),
    )
    for field, label_cn, submitted_val, stored_val in device_fields:
        if submitted_val != (stored_val or ""):
            diffs.append(
                {
                    "field": field,
                    "kind": "device_field_changed",
                    "stored": stored_val,
                    "submitted": submitted_val,
                    "rows": [ref(dlabel, device_row.line, device_row.values.get("device_code"), field)],
                    "message": f"{label_cn}不一致：库中为 {stored_val!r}，提交为 {submitted_val!r}",
                }
            )

    stored_ports = {p["port_serial"]: p for p in existing["ports"]}
    submitted_map: dict[str, tuple[CsvRow, str, str, str, int | None]] = {
        serial: item for item in submitted_ports for serial in [item[1]]
    }

    # 新增 / 属性变化
    for serial, (prow, _s, pname, ptype, speed) in submitted_map.items():
        sp = stored_ports.get(serial)
        if sp is None:
            diffs.append(
                {
                    "field": "ports",
                    "kind": "port_added",
                    "stored": None,
                    "submitted": {"port_serial": serial, "port_name": pname,
                                  "port_type": ptype, "speed_mbps": speed},
                    "rows": [ref(prow.file_label, prow.line, serial, "port_serial")],
                    "message": f"端口清单多出端口 {serial}（第 {prow.line} 行）",
                }
            )
            continue
        attr_changes = []
        if (sp["port_name"] or "") != pname:
            attr_changes.append(("port_name", "端口名称", sp["port_name"], pname, prow.line, prow.file_label))
        if (sp["port_type"] or "") != ptype:
            attr_changes.append(("port_type", "端口类型", sp["port_type"], ptype, prow.line, prow.file_label))
        stored_speed = sp["speed_mbps"]
        if (stored_speed is None and speed is not None) or (
            stored_speed is not None and speed is not None and int(stored_speed) != speed
        ):
            attr_changes.append(("speed_mbps", "速率", stored_speed, speed, prow.line, prow.file_label))
        for field, label_cn, old, new, line, label in attr_changes:
            diffs.append(
                {
                    "field": f"ports.{field}",
                    "kind": "port_attribute_changed",
                    "stored": old,
                    "submitted": new,
                    "rows": [ref(label, line, serial, field)],
                    "message": f"端口 {serial} 的{label_cn}不一致：库中为 {old!r}，提交为 {new!r}",
                }
            )

    # 缺失（库中有、本次清单没有）
    for serial, sp in stored_ports.items():
        if serial not in submitted_map:
            diffs.append(
                {
                    "field": "ports",
                    "kind": "port_removed",
                    "stored": {"port_serial": serial, "port_name": sp["port_name"],
                               "port_type": sp["port_type"], "speed_mbps": sp["speed_mbps"]},
                    "submitted": None,
                    "rows": [],
                    "message": f"端口清单缺少已入库端口 {serial}",
                }
            )
    return diffs


# --------------------------------------------------------------------------- #
# 数据库异常 -> 带行号的原因
# --------------------------------------------------------------------------- #

_PK_DETAIL_RE = re.compile(r"\((?P<col>[^)]+)\)=\((?P<val>[^)]*)\)")


def _map_db_error(
    exc: psycopg.Error,
    device_row: CsvRow,
    code: str,
    uplink: str,
    submitted_ports: list[tuple[CsvRow, str, str, str, int | None]],
) -> list[dict[str, Any]]:
    sqlstate = exc.sqlstate or ""
    constraint = exc.diag.constraint_name or ""
    dev_label = device_row.file_label
    errors: list[dict[str, Any]] = []

    def port_line_ref(serial: str) -> dict[str, Any] | None:
        for prow, s, *_ in submitted_ports:
            if s == serial:
                return ref(prow.file_label, prow.line, serial, "port_serial")
        return None

    if sqlstate == "23505":  # unique_violation
        m = _PK_DETAIL_RE.search(exc.diag.message_detail or "")
        serial = m.group("val") if m and m.group("col") == "port_serial" else None
        if constraint == "ports_pkey" or serial is not None:
            serial = serial or next((s for _, s, *_ in submitted_ports), uplink)
            owner = _find_port_owner(serial) if serial else None
            rows = [ref(dev_label, device_row.line, code, "uplink_port_serial")]
            pr = port_line_ref(serial) if serial else None
            if pr:
                rows.append(pr)
            msg = (
                f"端口序列号 {serial} 全库唯一，争用失败："
                + (f"该序列号已被设备 {owner} 接纳占用" if owner else "该序列号已存在于数据库")
                + f"。按设备表顺序，设备 {code}（{dev_label} 第 {device_row.line} 行）所在组整组退回。"
            )
            errors.append(error(E_PORT_CONFLICT, msg, rows, existing_owner=owner))
            return errors
        if constraint == "devices_pkey":
            errors.append(
                error(
                    E_DEVICE_CONFLICT,
                    f"设备编码 {code} 已存在于数据库（可能有并发批次先提交），本组整组退回。",
                    [ref(dev_label, device_row.line, code, "device_code")],
                )
            )
            return errors

    if sqlstate == "23503":  # foreign_key_violation
        if constraint == "devices_uplink_port_fkey":
            errors.append(
                error(
                    E_UPLINK_MISSING,
                    f"设备 {code} 的上联端口序列号 {uplink} 在端口表中不存在"
                    "（外键 devices_uplink_port_fkey 提交校验失败，通常是 ports.csv 缺该行）。",
                    [ref(dev_label, device_row.line, code, "uplink_port_serial")],
                )
            )
            return errors
        if constraint == "ports_device_fkey":
            errors.append(
                error(
                    E_FK,
                    f"端口引用的设备 {code} 在设备表中不存在（外键 ports_device_fkey 校验失败）。",
                    [ref(dev_label, device_row.line, code, "device_code")],
                )
            )
            return errors
        errors.append(error(E_FK, f"外键约束 {constraint or '未知'} 被违反：{exc}",
                            [ref(dev_label, device_row.line, code)]))
        return errors

    if sqlstate == "23514":  # check_violation（含上联归属触发器主动抛出）
        text = str(exc)
        if "not owned by this device" in text:
            errors.append(
                error(
                    E_UPLINK_OWNER,
                    f"设备 {code} 指定的上联端口 {uplink} 不归属于该设备"
                    "（数据库约束触发器 devices_uplink_owner_trg 拒绝）。",
                    [ref(dev_label, device_row.line, code, "uplink_port_serial"),
                     ref("ports.csv", 0, uplink, "device_code")],
                )
            )
            return errors
        errors.append(error(E_CONSTRAINT, f"CHECK 约束被违反：{exc.diag.message_primary or exc}",
                            [ref(dev_label, device_row.line, code)]))
        return errors

    logger.exception("unmapped database error while loading group %s", code)
    errors.append(
        error(E_DB, f"数据库错误（SQLSTATE {sqlstate or '?'}）：{exc.diag.message_primary or exc}",
              [ref(dev_label, device_row.line, code)])
    )
    return errors


# --------------------------------------------------------------------------- #
# 批处理主流程
# --------------------------------------------------------------------------- #

def _process_group(
    dr: CsvRow,
    ports_by_device: dict[str, list[CsvRow]],
    first_device_line: dict[str, int],
    dev_label: str,
    port_label: str,
) -> dict[str, Any]:
    """处理单个设备组（一行设备 + 其全部端口行），返回组结果 dict。

    任何校验/约束失败都体现在返回的 ``status=rejected`` 与 ``errors`` 中；
    数据库写入在本函数内的单事务完成，失败已回滚。
    """
    dv = dr.values
    code = dv.get("device_code", "")
    group: dict[str, Any] = {
        "device_code": code or f"<第{dr.line}行空编码>",
        "device_line": dr.line,
        "status": "rejected",
        "inserted_ports": 0,
        "port_count": 0,
        "errors": [],
    }
    gerrors: list[dict[str, Any]] = group["errors"]

    # 1) 设备行必填字段
    for col in DEVICE_REQUIRED:
        if not dv.get(col):
            gerrors.append(
                error(
                    E_MISSING_FIELD,
                    f"设备行缺少必填列 {col} 的值。",
                    [ref(dev_label, dr.line, code or None, col)],
                )
            )
    if gerrors:
        return group

    name = dv["device_name"]
    uplink = dv["uplink_port_serial"]
    site = dv.get("site", "")
    rack = dv.get("rack", "")

    # 2) 设备表内重复编码：按顺序只接纳第一次出现
    if code in first_device_line:
        gerrors.append(
            error(
                E_DUP_DEVICE_IN_FILE,
                f"设备编码 {code} 在 {dev_label} 中重复出现：第 {first_device_line[code]} 行"
                f"已按设备表顺序先处理，第 {dr.line} 行所在组整组退回。",
                [ref(dev_label, dr.line, code, "device_code"),
                 ref(dev_label, first_device_line[code], code, "device_code")],
            )
        )
        return group
    first_device_line[code] = dr.line

    # 3) 解析本组全部端口行并做字段/取值校验
    submitted_ports: list[tuple[CsvRow, str, str, str, int | None]] = []
    for pr in ports_by_device.get(code, []):
        pv = pr.values
        serial = pv.get("port_serial", "")
        pname = pv.get("port_name", "")
        ptype = pv.get("port_type", "")
        speed_raw = pv.get("speed_mbps", "")
        speed: int | None = None

        for col in PORT_REQUIRED:
            if not pv.get(col):
                gerrors.append(
                    error(
                        E_MISSING_FIELD,
                        f"端口行缺少必填列 {col} 的值。",
                        [ref(port_label, pr.line, serial or None, col)],
                    )
                )
        if speed_raw:
            try:
                speed = int(speed_raw)
                if speed <= 0 or str(speed) != speed_raw.strip():
                    raise ValueError
            except ValueError:
                gerrors.append(
                    error(
                        E_INVALID_SPEED,
                        f"speed_mbps 必须是正整数，实际值为 {speed_raw!r}。",
                        [ref(port_label, pr.line, serial or None, "speed_mbps")],
                    )
                )
        submitted_ports.append((pr, serial, pname, ptype, speed))

    if gerrors:
        return group

    # 4) 组内端口序列号重复
    seen_serial_line: dict[str, int] = {}
    for prow, serial, *_ in submitted_ports:
        if not serial:
            continue  # 已在必填校验中记录
        if serial in seen_serial_line:
            gerrors.append(
                error(
                    E_DUP_PORT_IN_GROUP,
                    f"端口序列号 {serial} 在本组端口清单内重复：第 {seen_serial_line[serial]} 行"
                    f"与第 {prow.line} 行冲突，整组退回。",
                    [ref(port_label, prow.line, serial, "port_serial"),
                     ref(port_label, seen_serial_line[serial], serial, "port_serial")],
                )
            )
        else:
            seen_serial_line[serial] = prow.line
    if gerrors:
        return group

    # 5) 上联端口必须在本组端口清单中（即“属于自己”的缺行检查）
    if uplink not in seen_serial_line:
        gerrors.append(
            error(
                E_UPLINK_MISSING,
                f"设备 {code}（{dev_label} 第 {dr.line} 行）指定的上联端口序列号 "
                f"{uplink} 在 {port_label} 中没有属于该设备的端口行——缺少上联端口行，整组退回。",
                [ref(dev_label, dr.line, code, "uplink_port_serial")],
            )
        )
        return group

    # 6) 已入库组：完全相同则沿用；有变化则整组退回（不覆盖）
    existing = _fetch_existing_group(code)
    if existing is not None:
        diffs = _compare_with_existing(
            existing, dr, name, site, rack, uplink, submitted_ports
        )
        if diffs:
            rows: list[dict[str, Any]] = []
            for d in diffs:
                rows.extend(d.get("rows", []))
            gerrors.append(
                error(
                    E_GROUP_CHANGED,
                    f"设备组 {code} 已入库，但提交的设备资料或端口清单与库中不一致"
                    f"（{len(diffs)} 处差异）；按规则整组退回，不自动覆盖。",
                    rows=rows,
                    differences=diffs,
                )
            )
            return group
        group["status"] = "reused"
        group["port_count"] = len(submitted_ports)
        logger.info("group %s reused (identical to stored)", code)
        return group

    # 7) 新组：单事务成套接纳；约束争用 -> 回滚并标注行号
    try:
        _insert_group(dr, code, name, site, rack, uplink, submitted_ports)
    except psycopg.Error as exc:
        gerrors.extend(_map_db_error(exc, dr, code, uplink, submitted_ports))
        return group

    group["status"] = "accepted"
    group["inserted_ports"] = len(submitted_ports)
    group["port_count"] = len(submitted_ports)
    logger.info("group %s accepted: 1 device + %d ports", code, len(submitted_ports))
    return group


def run_import(devices: ParsedCsv, ports: ParsedCsv) -> dict[str, Any]:
    batch_id = uuid.uuid4().hex[:12]
    generated_at = datetime.now(timezone.utc).isoformat()

    dev_label = devices.file_label
    port_label = ports.file_label

    # 端口行按 device_code 归集（保持文件顺序）
    ports_by_device: dict[str, list[CsvRow]] = {}
    for pr in ports.rows:
        ports_by_device.setdefault(pr.values.get("device_code", ""), []).append(pr)

    device_codes_in_file = {
        dr.values.get("device_code", "") for dr in devices.rows if dr.values.get("device_code")
    }

    groups: list[dict[str, Any]] = []
    file_errors: list[dict[str, Any]] = []

    # 游离端口：引用了 devices.csv 中根本不存在的设备编码（缺设备行）
    for pr in ports.rows:
        pcode = pr.values.get("device_code", "")
        serial = pr.values.get("port_serial", "")
        if not pcode:
            file_errors.append(
                error(
                    E_MISSING_FIELD,
                    "端口行缺少 device_code（所属设备），无法成套归属。",
                    [ref(port_label, pr.line, serial, "device_code")],
                )
            )
        elif pcode not in device_codes_in_file:
            file_errors.append(
                error(
                    E_ORPHAN_PORT,
                    f"端口 {serial or '(无序列号)'} 引用的设备 {pcode} 在 {dev_label} 中没有对应行，"
                    "缺少设备主档，该行不能装载。",
                    [ref(port_label, pr.line, serial, "device_code")],
                    referenced_device=pcode,
                )
            )

    first_device_line: dict[str, int] = {}

    # 严格按设备表顺序逐组尝试接纳。
    # 单组处理兜底隔离：任何意外异常都只退回该组，不影响同批其他组与已提交组。
    for dr in devices.rows:
        try:
            group = _process_group(
                dr, ports_by_device, first_device_line, dev_label, port_label
            )
        except Exception as exc:  # noqa: BLE001 - 服务层兜底
            logger.exception("unexpected failure while processing device row line %s", dr.line)
            group = {
                "device_code": dr.values.get("device_code") or f"<第{dr.line}行空编码>",
                "device_line": dr.line,
                "status": "rejected",
                "inserted_ports": 0,
                "port_count": 0,
                "errors": [
                    error(
                        "INTERNAL_ERROR",
                        f"处理该设备组时发生未预期错误：{type(exc).__name__}: {exc}",
                        [ref(dev_label, dr.line, dr.values.get("device_code") or None)],
                    )
                ],
            }
        groups.append(group)

    accepted = sum(1 for g in groups if g["status"] == "accepted")
    reused = sum(1 for g in groups if g["status"] == "reused")
    rejected = sum(1 for g in groups if g["status"] == "rejected")
    inserted_devices = accepted
    inserted_ports = sum(g["inserted_ports"] for g in groups)

    report = {
        "batch_id": batch_id,
        "generated_at": generated_at,
        "files": [
            {
                "field": "devices",
                "filename": devices.original_name,
                "rows": len(devices.rows),
                "headers": devices.headers,
            },
            {
                "field": "ports",
                "filename": ports.original_name,
                "rows": len(ports.rows),
                "headers": ports.headers,
            },
        ],
        "summary": {
            "device_rows": len(devices.rows),
            "port_rows": len(ports.rows),
            "groups_total": len(groups),
            "accepted": accepted,
            "reused": reused,
            "rejected": rejected,
            "inserted_devices": inserted_devices,
            "inserted_ports": inserted_ports,
            "file_errors": len(file_errors),
        },
        "groups": groups,
        "file_errors": file_errors,
        "ok": rejected == 0 and not file_errors,
    }
    logger.info(
        "batch %s done: accepted=%d reused=%d rejected=%d file_errors=%d ok=%s",
        batch_id, accepted, reused, rejected, len(file_errors), report["ok"],
    )
    return report
