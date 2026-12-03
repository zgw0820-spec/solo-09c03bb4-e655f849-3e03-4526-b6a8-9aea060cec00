#!/usr/bin/env python3
"""验证“装载期间照常查档、已提交设备连同全部端口一起可见”。

做法：
1. 生成一个较大的全新批次（默认 120 台设备 × 4 端口，编码带时间戳后缀，
   可反复运行）；
2. 后台线程 POST 装载；
3. 主线程以约 10ms 间隔轮询 GET /api/devices，对每个已出现的设备校验：
   - 其 uplink_port_serial 一定在自己的 ports 清单内；
   - 每个端口的 device_code 都等于该设备编码；
   - 设备端口数在任何快照中要么为 0/不存在（未提交），要么等于 4（组事务原子）。
4. 装载结束后核对 120 组全部 accepted、总数正确。

只依赖 Python 标准库。用法：python3 scripts/concurrency_check.py [BASE_URL] [设备数]
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
N_DEVICES = int(sys.argv[2]) if len(sys.argv) > 2 else 120
PORTS_PER_DEVICE = 4

violations: list[str] = []
snapshots = 0
max_seen_devices = 0
stop_poll = threading.Event()


def get_json(path: str):
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_batch(prefix: str) -> tuple[bytes, bytes]:
    dev_lines = ["device_code,device_name,site,rack,uplink_port_serial"]
    port_lines = ["port_serial,device_code,port_name,port_type,speed_mbps"]
    for i in range(1, N_DEVICES + 1):
        code = f"{prefix}-D{i:04d}"
        uplink = f"{prefix}-P{i:04d}-UPL"
        dev_lines.append(f"{code},并发设备{i},并发机房,RACK-CC-{i:03d},{uplink}")
        for j in range(1, PORTS_PER_DEVICE + 1):
            serial = uplink if j == 1 else f"{prefix}-P{i:04d}-G{j}"
            ptype = "QSFP28" if j == 1 else "GE"
            speed = 100000 if j == 1 else 1000
            pname = f"Uplink-1" if j == 1 else f"GE0/0/{j}"
            port_lines.append(f"{serial},{code},{pname},{ptype},{speed}")
    return ("\n".join(dev_lines) + "\n").encode(), ("\n".join(port_lines) + "\n").encode()


def post_batch(dev_bytes: bytes, port_bytes: bytes) -> dict:
    boundary = "----dpi-cc-" + uuid.uuid4().hex
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="devices"; filename="devices.csv"\r\n',
        b"Content-Type: text/csv\r\n\r\n", dev_bytes, b"\r\n",
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="ports"; filename="ports.csv"\r\n',
        b"Content-Type: text/csv\r\n\r\n", port_bytes, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(
        BASE + "/api/imports/device-ports", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode())


def poller(prefix: str) -> None:
    global snapshots, max_seen_devices
    while not stop_poll.is_set():
        try:
            data = get_json(f"/api/devices?q={prefix}&limit=500")
        except Exception as exc:  # 轮询期间的瞬时异常不应杀死校验
            print(f"  poll warning: {exc}")
            time.sleep(0.01)
            continue
        snapshots += 1
        items = data.get("items", [])
        max_seen_devices = max(max_seen_devices, len(items))
        for d in items:
            code = d["device_code"]
            ports = d.get("ports", [])
            serials = {p["port_serial"] for p in ports}
            if len(ports) != PORTS_PER_DEVICE:
                violations.append(f"{code}: 快照中端口数={len(ports)}，期望 {PORTS_PER_DEVICE}（组事务应原子可见）")
            if d.get("uplink_port_serial") not in serials:
                violations.append(f"{code}: 上联 {d.get('uplink_port_serial')} 不在已提交端口清单 {serials}")
            for p in ports:
                if p["device_code"] != code:
                    violations.append(f"{code}: 端口 {p['port_serial']} 错误归属 {p['device_code']}")
        time.sleep(0.01)


def main() -> int:
    print(f"BASE={BASE} devices={N_DEVICES} ports/device={PORTS_PER_DEVICE}")
    try:
        health = get_json("/api/health")
        print("health:", health)
        if health.get("database") != "up":
            print("数据库不可用，终止")
            return 2
    except Exception as exc:
        print(f"无法连接 API：{exc}\n请先启动服务（docker compose up --build 或 uvicorn app.main:app）")
        return 2

    prefix = "CC" + time.strftime("%m%d%H%M%S")
    dev_bytes, port_bytes = build_batch(prefix)
    print(f"批次前缀 {prefix}：{N_DEVICES} 设备 / {N_DEVICES * PORTS_PER_DEVICE} 端口")

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        load_future = pool.submit(post_batch, dev_bytes, port_bytes)
        poll_thread = threading.Thread(target=poller, args=(prefix,), daemon=True)
        poll_thread.start()
        report = load_future.result()
        elapsed = time.monotonic() - t0
        stop_poll.set()
        poll_thread.join(timeout=2)

    s = report.get("summary", {})
    print(f"装载耗时 {elapsed:.2f}s；轮询快照 {snapshots} 次；观察到最大已提交设备数 {max_seen_devices}")
    print("装载摘要:", json.dumps(s, ensure_ascii=False))
    bad_groups = [g for g in report.get("groups", []) if g["status"] != "accepted"]
    print("非 accepted 组:", len(bad_groups))
    for g in bad_groups[:5]:
        print("  ", g["device_code"], g["status"], [e["code"] for e in g.get("errors", [])])

    ok = (
        report.get("ok") is True
        and s.get("accepted") == N_DEVICES
        and s.get("rejected") == 0
        and s.get("inserted_ports") == N_DEVICES * PORTS_PER_DEVICE
        and max_seen_devices > 0
        and not violations
    )
    if violations:
        print(f"\n发现 {len(violations)} 条可见性违例（前 10 条）：")
        for v in violations[:10]:
            print("  VIOLATION", v)
    print("\n并发可见性校验:", "通过 ✅ 装载期间查询始终看到成套设备" if ok else "失败 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
