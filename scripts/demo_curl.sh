#!/usr/bin/env bash
# 装载与查档 API 的 curl 演示（配合 samples/ 下的四组 CSV）。
# 用法：bash scripts/demo_curl.sh [API_BASE]
set -u
BASE="${1:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

pp() { python3 -m json.tool 2>/dev/null || cat; }
line() { printf '\n%s\n' "======================================================================"; echo "$*"; printf '%s\n' "======================================================================"; }

line "0. 健康检查"
curl -sS "$BASE/api/health" | pp

line "1. 正常装载 samples/normal（3 设备 7 端口）"
curl -sS -X POST "$BASE/api/imports/device-ports" \
  -F "devices=@$ROOT/samples/normal/devices.csv;type=text/csv" \
  -F "ports=@$ROOT/samples/normal/ports.csv;type=text/csv" | pp

line "2. 查档：总览统计"
curl -sS "$BASE/api/stats" | pp

line "3. 查档：设备 DEV-A01 详情（含全部端口与上联端口对象）"
curl -sS "$BASE/api/devices/DEV-A01" | pp

line "4. 查档：端口 SN-A01-UPL 详情（含所属设备）"
curl -sS "$BASE/api/ports/SN-A01-UPL" | pp

line "5. 查档：按设备过滤端口 / 模糊搜设备（中文参数用 --data-urlencode 编码）"
curl -sS "$BASE/api/ports?device_code=DEV-A02" | pp
curl -sS -G "$BASE/api/devices" --data-urlencode "q=北京" | pp

line "6. 坏组首送 samples/attempt1_bad（观察 rejected 组与行号原因）"
curl -sS -X POST "$BASE/api/imports/device-ports" \
  -F "devices=@$ROOT/samples/attempt1_bad/devices.csv;type=text/csv" \
  -F "ports=@$ROOT/samples/attempt1_bad/ports.csv;type=text/csv" | pp

line "7. 修正后整批重送 samples/attempt2_fixed（好组 reused，坏组 accepted）"
curl -sS -X POST "$BASE/api/imports/device-ports" \
  -F "devices=@$ROOT/samples/attempt2_fixed/devices.csv;type=text/csv" \
  -F "ports=@$ROOT/samples/attempt2_fixed/ports.csv;type=text/csv" | pp

line "8. 改动已入库组后重送 samples/attempt3_changed（DEV-B200 被 GROUP_CHANGED 退回）"
curl -sS -X POST "$BASE/api/imports/device-ports" \
  -F "devices=@$ROOT/samples/attempt3_changed/devices.csv;type=text/csv" \
  -F "ports=@$ROOT/samples/attempt3_changed/ports.csv;type=text/csv" | pp

line "9. 最终查档：8 设备 17 端口；DEV-B200 名称仍为旧值"
curl -sS "$BASE/api/stats" | pp
curl -sS "$BASE/api/devices/DEV-B200" | pp

echo
echo "演示完成。交互式文档：$BASE/docs"
