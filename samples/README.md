# 演示 CSV 场景说明

四组数据构成一条完整的验收故事线。行号均为 CSV 物理行号（表头=第 1 行）。

## `normal/` —— ① 正常装载

| 文件 | 数据行 | 内容 | 预期 |
|---|---|---|---|
| `devices.csv` | 3 | DEV-A01（第2行）、DEV-A02（第3行）、DEV-A03（第4行），各指自家上联 | 3 组全 `accepted` |
| `ports.csv` | 7 | A01 3 口（含 `SN-A01-UPL`）、A02 2 口、A03 2 口 | 插入 7 端口，`ok=true` |

## `attempt1_bad/` —— ② 坏组首送（同批争用按设备表顺序）

`devices.csv`（5 行设备）：

| 行 | 设备 | 上联序列号 | 设计缺陷/角色 |
|---|---|---|---|
| 2 | DEV-B100 | SN-B100-UPL | 正常组 |
| 3 | DEV-B200 | SN-B200-UPL | 正常组 |
| 4 | DEV-B300 | **SN-B300-UPL** | 缺行：ports.csv 只有它的 GE1（第6行），没有上联行 → `UPLINK_PORT_MISSING` |
| 5 | DEV-B400 | **SN-SHARED-9** | 争用赢家：ports.csv 第7行持有 `SN-SHARED-9` |
| 6 | DEV-B500 | **SN-SHARED-9** | 争用落败：ports.csv 第9行重复同一序列号，且在设备表顺序中更靠后 → `PORT_SERIAL_CONFLICT`，`existing_owner=DEV-B400` |

`ports.csv` 共 10 个数据行（第 2–11 行），其中：

- 第 6 行 `SN-B300-GE1,DEV-B300`：B300 唯一端口，反衬上联缺失；
- 第 7 行 `SN-SHARED-9,DEV-B400` 与第 9 行 `SN-SHARED-9,DEV-B500`：同批序列号争用；
- 第 11 行 `SN-ORPHAN-1,DEV-NOPE,...`：游离端口，`DEV-NOPE` 不在设备表 → `ORPHAN_PORT_DEVICE`。

预期报告：`accepted=3`（B100/B200/B400，落 6 端口）、`rejected=2`（B300/B500）、
`file_errors=1`，`ok=false`；库中仅有 6 设备 / 13 端口，坏组查询 404。

## `attempt2_fixed/` —— ③ 修好后整批重送

相对 ② 的修改（整批重送，不是只发坏组）：

1. 补上 `SN-B300-UPL,DEV-B300,Uplink-1,...` 端口行（ports.csv 第 6 行）；
2. B500 的争用序列号 `SN-SHARED-9` 改为唯一的 `SN-B500-UPL`
   （devices.csv 第 6 行与 ports.csv 第 10 行同步改）；
3. 删除游离行 `SN-ORPHAN-1/DEV-NOPE`。

预期：B100/B200/B400 与库中完全一致 → `reused`；
B300/B500 现在成套合法 → `accepted`（各 2 端口）；
`accepted=2 reused=3 rejected=0 file_errors=0`，`ok=true`；
累计 8 设备 / 17 端口。

## `attempt3_changed/` —— ④ 已入库组有变化 → 整组退回

`ports.csv` 与 ③ 完全相同；`devices.csv` 仅把第 3 行 DEV-B200 的
`device_name` 从 `agg-sw-200` 改为 `agg-sw-200-renamed`。

预期：B200 `rejected / GROUP_CHANGED`，`differences` 给出
`device_name: 'agg-sw-200' -> 'agg-sw-200-renamed'` 及行号 `devices.csv:3`；
其余 4 组 `reused`；数据库中 B200 名称保持旧值，总量不变。

## 复跑

```bash
docker compose up --build -d            # 或本地 uvicorn（见 README）
python3 scripts/e2e_check.py             # 自动按 ①→②→③→④→幂等→错误请求 顺序断言
```

`e2e_check.py` 设计为在**全新数据库**上首跑（断言的是首次接纳/退回行为）；
重复运行可先 `docker compose down -v` 或清空两张表。
