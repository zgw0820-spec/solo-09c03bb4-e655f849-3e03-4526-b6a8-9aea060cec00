#!/usr/bin/env python3
"""端到端场景实测：正常装载 -> 坏组首送（缺行/争用/游离端口）
-> 修正整批重送（好组沿用、坏组接纳）-> 已入库组被改动后整组退回
-> 再次重送完全相同批次（全部沿用）。

用法：
    python3 scripts/e2e_check.py [API_BASE_URL]

默认 http://127.0.0.1:8000。建议在全新数据库上运行（compose 首次启动的卷即可）。
只依赖 Python 标准库。
"""

from __future__ import annotations

import json
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

failures: list[str] = []
pass_count = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global pass_count
    if cond:
        pass_count += 1
        print(f"  PASS  {name}")
    else:
        failures.append(name)
        print(f"  FAIL  {name}  -> {detail}")


def get_json(path: str):
    # 对 query 中的非 ASCII（如中文搜索词）做百分号编码，保留 URL 结构字符
    url = BASE + quote(path, safe="/?=&%")
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body[:2000]}


def post_csv_dir(scenario: str):
    d = SAMPLES / scenario
    return post_csv_files(d / "devices.csv", d / "ports.csv")


def post_csv_files(dev_path: Path, port_path: Path, dev_name: str | None = None,
                   port_name: str | None = None):
    boundary = "----dpi-e2e-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for field, path, fallback_name in (
        ("devices", dev_path, dev_name or dev_path.name),
        ("ports", port_path, port_name or port_path.name),
    ):
        content = path.read_bytes()
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{field}"; filename="{fallback_name}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: text/csv; charset=utf-8\r\n\r\n")
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    req = urllib.request.Request(
        BASE + "/api/imports/device-ports",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:2000]}


def group_map(report: dict) -> dict[str, dict]:
    return {g["device_code"]: g for g in report.get("groups", [])}


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    print(f"API BASE: {BASE}")

    # 0. 健康检查
    section("0. 健康检查")
    status, health = get_json("/api/health")
    check("GET /api/health -> 200 db=up", status == 200 and health.get("database") == "up", health)

    # 1. 正常装载
    section("1. 正常装载 samples/normal（3 设备 / 7 端口，全部成套）")
    status, rep = post_csv_dir("normal")
    check("POST 返回 200", status == 200, f"status={status} body={str(rep)[:300]}")
    s = rep.get("summary", {})
    check("report.ok == true", rep.get("ok") is True, rep.get("ok"))
    check("summary: groups_total=3 accepted=3 rejected=0",
          (s.get("groups_total"), s.get("accepted"), s.get("rejected"), s.get("reused"))
          == (3, 3, 0, 0), s)
    check("summary: inserted_devices=3 inserted_ports=7",
          (s.get("inserted_devices"), s.get("inserted_ports")) == (3, 7), s)
    gm = group_map(rep)
    check("DEV-A01 accepted 且装入 3 端口",
          gm.get("DEV-A01", {}).get("status") == "accepted"
          and gm["DEV-A01"].get("inserted_ports") == 3, gm.get("DEV-A01"))
    check("DEV-A02 accepted 且装入 2 端口",
          gm.get("DEV-A02", {}).get("status") == "accepted"
          and gm["DEV-A02"].get("inserted_ports") == 2, gm.get("DEV-A02"))
    check("DEV-A03 accepted 且装入 2 端口",
          gm.get("DEV-A03", {}).get("status") == "accepted"
          and gm["DEV-A03"].get("inserted_ports") == 2, gm.get("DEV-A03"))

    status, stats = get_json("/api/stats")
    check("stats: devices=3 ports=7 self_owned_uplinks=3",
          status == 200 and stats == {"devices": 3, "ports": 7, "self_owned_uplinks": 3}, stats)

    status, dev = get_json("/api/devices/DEV-A01")
    serials = {p["port_serial"] for p in dev.get("ports", [])}
    check("DEV-A01 详情含 3 个端口", status == 200 and len(dev.get("ports", [])) == 3, dev)
    check("DEV-A01 上联端口 SN-A01-UPL 在自己端口清单内",
          dev.get("uplink_port", {}).get("port_serial") == "SN-A01-UPL"
          and "SN-A01-UPL" in serials, dev.get("uplink_port"))
    check("DEV-A01 所有端口都引用 DEV-A01",
          all(p["device_code"] == "DEV-A01" for p in dev.get("ports", [])), dev.get("ports"))

    status, port = get_json("/api/ports/SN-A01-UPL")
    check("端口详情 SN-A01-UPL 属于 DEV-A01 且带设备名",
          status == 200 and port.get("device_code") == "DEV-A01"
          and port.get("device_name") == "核心交换机-A01", port)

    status, lst = get_json("/api/ports?device_code=DEV-A02")
    check("按设备过滤端口 DEV-A02 -> total=2", status == 200 and lst.get("total") == 2, lst)

    status, lst = get_json("/api/devices?q=北京")
    check("设备模糊搜索 q=北京 -> total=2", status == 200 and lst.get("total") == 2, lst)

    status, missing = get_json("/api/devices/NO-SUCH-DEVICE")
    check("不存在设备 -> 404 DEVICE_NOT_FOUND",
          status == 404 and missing.get("detail", {}).get("code") == "DEVICE_NOT_FOUND", (status, missing))

    # 2. 坏组首送
    section("2. 坏组首送 samples/attempt1_bad（缺上联行 + 序列号争用 + 游离端口）")
    status, rep = post_csv_dir("attempt1_bad")
    check("POST 仍返回 200（报告式处理结果）", status == 200, f"status={status}")
    s = rep.get("summary", {})
    check("report.ok == false（有组被退回）", rep.get("ok") is False, rep.get("ok"))
    check("summary: 5 组 -> accepted=3 reused=0 rejected=2 file_errors=1",
          (s.get("groups_total"), s.get("accepted"), s.get("reused"),
           s.get("rejected"), s.get("file_errors")) == (5, 3, 0, 2, 1), s)
    check("已接纳组落库 3 设备 / 6 端口（B100+B200+B400 各 2）",
          (s.get("inserted_devices"), s.get("inserted_ports")) == (3, 6), s)
    gm = group_map(rep)
    check("DEV-B100 第2行 accepted", gm.get("DEV-B100", {}).get("status") == "accepted"
          and gm["DEV-B100"].get("device_line") == 2, gm.get("DEV-B100"))
    check("DEV-B200 第3行 accepted", gm.get("DEV-B200", {}).get("status") == "accepted"
          and gm["DEV-B200"].get("device_line") == 3, gm.get("DEV-B200"))
    b300 = gm.get("DEV-B300", {})
    b300_errs = b300.get("errors", [])
    check("DEV-B300 第4行 rejected", b300.get("status") == "rejected"
          and b300.get("device_line") == 4, b300)
    check("B300 原因码 UPLINK_PORT_MISSING 且指出 SN-B300-UPL",
          any(e.get("code") == "UPLINK_PORT_MISSING" and "SN-B300-UPL" in e.get("message", "")
              for e in b300_errs), b300_errs)
    check("B300 错误行号指向 devices.csv 第 4 行 uplink_port_serial 列",
          any(r.get("file") == "devices.csv" and r.get("line") == 4
              and r.get("column") == "uplink_port_serial" and r.get("key") == "DEV-B300"
              for e in b300_errs for r in e.get("rows", [])), b300_errs)

    b400 = gm.get("DEV-B400", {})
    check("DEV-B400 第5行（设备表顺序靠前）accepted 赢得 SN-SHARED-9",
          b400.get("status") == "accepted" and b400.get("device_line") == 5
          and b400.get("inserted_ports") == 2, b400)

    b500 = gm.get("DEV-B500", {})
    b500_errs = b500.get("errors", [])
    check("DEV-B500 第6行 rejected（争用落败）", b500.get("status") == "rejected"
          and b500.get("device_line") == 6, b500)
    conflict = next((e for e in b500_errs if e.get("code") == "PORT_SERIAL_CONFLICT"), None)
    check("B500 原因码 PORT_SERIAL_CONFLICT 且 existing_owner=DEV-B400",
          conflict is not None and conflict.get("existing_owner") == "DEV-B400", b500_errs)
    b500_rows_ok = conflict is not None and (
        any(r.get("file") == "ports.csv" and r.get("line") == 9 and r.get("key") == "SN-SHARED-9"
            for r in conflict.get("rows", []))
        and any(r.get("file") == "devices.csv" and r.get("line") == 6
                for r in conflict.get("rows", []))
    )
    check("B500 冲突标注 ports.csv 第 9 行 SN-SHARED-9 与 devices.csv 第 6 行",
          b500_rows_ok, conflict)

    fe = rep.get("file_errors", [])
    check("游离端口 1 条：ORPHAN_PORT_DEVICE @ ports.csv 第 11 行 SN-ORPHAN-1 -> DEV-NOPE",
          len(fe) == 1 and fe[0].get("code") == "ORPHAN_PORT_DEVICE"
          and fe[0].get("referenced_device") == "DEV-NOPE"
          and any(r.get("file") == "ports.csv" and r.get("line") == 11
                  and r.get("key") == "SN-ORPHAN-1" for r in fe[0].get("rows", [])), fe)

    status, stats = get_json("/api/stats")
    check("部分装载后 stats: devices=6 ports=13（坏组未落库，好组已可见）",
          stats == {"devices": 6, "ports": 13, "self_owned_uplinks": 6}, stats)
    status, _ = get_json("/api/devices/DEV-B300")
    check("坏组 DEV-B300 整组回滚 -> 404", status == 404, status)
    status, _ = get_json("/api/devices/DEV-B500")
    check("坏组 DEV-B500 整组回滚 -> 404", status == 404, status)
    status, shared = get_json("/api/ports/SN-SHARED-9")
    check("争用序列号 SN-SHARED-9 归靠前设备 DEV-B400",
          status == 200 and shared.get("device_code") == "DEV-B400", shared)

    # 装载期间/之后的可见性不变量：所有已提交设备的端口完整且归属一致
    status, lst = get_json("/api/devices?limit=500")
    invariant_ok = all(
        p["device_code"] == d["device_code"]
        and d["uplink_port_serial"] in {x["port_serial"] for x in d.get("ports", [])}
        for d in lst.get("items", []) for p in d.get("ports", [])
    )
    check("查档不变量：每个可见设备的全部端口归属正确且上联在清单内", invariant_ok,
          f"devices={lst.get('total')}")

    # 3. 修正后整批重送
    section("3. 修正后整批重送 samples/attempt2_fixed（补上行行、换掉冲突序列号、删除游离行）")
    status, rep = post_csv_dir("attempt2_fixed")
    check("POST 返回 200", status == 200, f"status={status}")
    s = rep.get("summary", {})
    check("report.ok == true", rep.get("ok") is True, rep.get("groups"))
    check("summary: 5 组 -> accepted=2 reused=3 rejected=0 file_errors=0",
          (s.get("groups_total"), s.get("accepted"), s.get("reused"),
           s.get("rejected"), s.get("file_errors")) == (5, 2, 3, 0, 0), s)
    check("新接纳 2 设备 / 4 端口（B300+B500）",
          (s.get("inserted_devices"), s.get("inserted_ports")) == (2, 4), s)
    gm = group_map(rep)
    check("DEV-B100 -> reused（资料与清单相同，沿用）",
          gm.get("DEV-B100", {}).get("status") == "reused"
          and gm["DEV-B100"].get("port_count") == 2, gm.get("DEV-B100"))
    check("DEV-B200 -> reused", gm.get("DEV-B200", {}).get("status") == "reused", gm.get("DEV-B200"))
    check("DEV-B300 -> accepted（补上 SN-B300-UPL 行）",
          gm.get("DEV-B300", {}).get("status") == "accepted"
          and gm["DEV-B300"].get("inserted_ports") == 2, gm.get("DEV-B300"))
    check("DEV-B400 -> reused（争用赢家保持不变）",
          gm.get("DEV-B400", {}).get("status") == "reused", gm.get("DEV-B400"))
    check("DEV-B500 -> accepted（冲突序列号改为 SN-B500-UPL）",
          gm.get("DEV-B500", {}).get("status") == "accepted"
          and gm["DEV-B500"].get("inserted_ports") == 2, gm.get("DEV-B500"))

    status, stats = get_json("/api/stats")
    check("最终 stats: devices=8 ports=17 self_owned_uplinks=8",
          stats == {"devices": 8, "ports": 17, "self_owned_uplinks": 8}, stats)
    status, b300 = get_json("/api/devices/DEV-B300")
    check("DEV-B300 现可见且端口为 SN-B300-UPL + SN-B300-GE1",
          status == 200
          and {p["port_serial"] for p in b300.get("ports", [])} == {"SN-B300-UPL", "SN-B300-GE1"}
          and b300.get("uplink_port_serial") == "SN-B300-UPL", b300)
    status, b500 = get_json("/api/devices/DEV-B500")
    check("DEV-B500 现可见且上联为自有 SN-B500-UPL",
          status == 200 and b500.get("uplink_port_serial") == "SN-B500-UPL"
          and {p["port_serial"] for p in b500.get("ports", [])} == {"SN-B500-UPL", "SN-B500-GE1"}, b500)
    status, p = get_json("/api/ports/SN-B500-UPL")
    check("新序列号 SN-B500-UPL 属于 DEV-B500", status == 200 and p.get("device_code") == "DEV-B500", p)
    status, lst = get_json("/api/ports?serial=SHARED")
    check("模糊查 serial=SHARED 仅余 SN-SHARED-9 一条", status == 200 and lst.get("total") == 1
          and lst["items"][0]["port_serial"] == "SN-SHARED-9", lst)

    # 4. 有变化的已入库组 -> 整组退回
    section("4. 改动已入库组后重送 samples/attempt3_changed（仅 B200 设备名变化）")
    status, rep = post_csv_dir("attempt3_changed")
    check("POST 返回 200", status == 200, f"status={status}")
    s = rep.get("summary", {})
    check("summary: reused=4 rejected=1 accepted=0",
          (s.get("accepted"), s.get("reused"), s.get("rejected")) == (0, 4, 1), s)
    gm = group_map(rep)
    b200 = gm.get("DEV-B200", {})
    changed = next((e for e in b200.get("errors", []) if e.get("code") == "GROUP_CHANGED"), None)
    check("DEV-B200 rejected / GROUP_CHANGED", b200.get("status") == "rejected" and changed is not None, b200)
    diff = next((d for d in changed.get("differences", []) if d.get("field") == "device_name"), None) if changed else None
    check("差异定位 device_name: agg-sw-200 -> agg-sw-200-renamed，行号 devices.csv 第 3 行",
          diff is not None and diff.get("stored") == "agg-sw-200"
          and diff.get("submitted") == "agg-sw-200-renamed"
          and any(r.get("line") == 3 and r.get("column") == "device_name" for r in diff.get("rows", [])),
          changed)
    for code in ("DEV-B100", "DEV-B300", "DEV-B400", "DEV-B500"):
        check(f"{code} 仍为 reused", gm.get(code, {}).get("status") == "reused", gm.get(code))
    status, b200db = get_json("/api/devices/DEV-B200")
    check("库中 DEV-B200 名称保持 agg-sw-200（变化未被覆盖）",
          status == 200 and b200db.get("device_name") == "agg-sw-200"
          and len(b200db.get("ports", [])) == 2, b200db)
    status, stats = get_json("/api/stats")
    check("退回变化组后总量不变 devices=8 ports=17", stats == {"devices": 8, "ports": 17, "self_owned_uplinks": 8}, stats)

    # 5. 完全相同批次再次重送 -> 全部沿用
    section("5. 再次重送 attempt2_fixed（幂等）")
    status, rep = post_csv_dir("attempt2_fixed")
    s = rep.get("summary", {})
    check("summary: accepted=0 reused=5 rejected=0",
          (s.get("accepted"), s.get("reused"), s.get("rejected")) == (0, 5, 0), s)
    status, stats = get_json("/api/stats")
    check("总量仍为 devices=8 ports=17", stats == {"devices": 8, "ports": 17, "self_owned_uplinks": 8}, stats)

    # 6. 请求级错误：缺少必需表头 -> 400
    section("6. 畸形 CSV / 请求错误")
    with tempfile.TemporaryDirectory() as td:
        bad_dev = Path(td) / "devices_bad_header.csv"
        bad_port = Path(td) / "ports.csv"
        bad_dev.write_text("code,name\nX1,测试\n", encoding="utf-8")  # 缺少 device_code/uplink... 规范列
        bad_port.write_text(
            "port_serial,device_code,port_name\nP1,X1,p1\n", encoding="utf-8"
        )
        status, body = post_csv_files(bad_dev, bad_port, dev_name="devices.csv", port_name="ports.csv")
        check("缺必需列 -> HTTP 400 CSV_FORMAT_ERROR",
              status == 400 and body.get("detail", {}).get("code") == "CSV_FORMAT_ERROR", (status, body))

    # 缺少 ports 表单字段 -> FastAPI 422
    req = urllib.request.Request(BASE + "/api/imports/device-ports", data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            code_status = resp.status
            code_body = resp.read().decode()
    except urllib.error.HTTPError as exc:
        code_status, code_body = exc.code, exc.read().decode("utf-8", "replace")
    check("空请求（无 multipart 文件）-> 422", code_status == 422, (code_status, code_body[:200]))

    print(f"\n================ 结果 ================")
    print(f"通过断言 {pass_count} 条；失败 {len(failures)} 条")
    if failures:
        print("失败项：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("全部场景断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
