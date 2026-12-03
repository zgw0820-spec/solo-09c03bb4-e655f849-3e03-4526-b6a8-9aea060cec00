# 实测报告

日期：2026-12-03　对象：`/workspace` 设备-端口成套装载服务（最终代码）

## 1. 测试环境与限制（如实说明）

本次构建沙箱为 **Debian 12 (bookworm)**，当前用户 `node`(uid 1000)，
**没有安装 Docker / Docker daemon，也没有 sudo/root**，因此无法在沙箱内
真正执行 `docker compose up`。为完成“对照改动试跑”，采用与容器内**完全相同的
应用代码和依赖版本**，在用户态搭起等价运行栈做真实验证：

- PostgreSQL **16.16**：从 PGDG 官方 `.deb` 解包到 `/tmp/pgroot`，
  以普通用户 `initdb` 初始化 `/tmp/pgdata`，监听 `127.0.0.1:5432`，
  角色/库名 `importer / device_port`（与 `docker-compose.yml` 对齐）；
- Python 虚拟环境 `/tmp/toolchain/venv`，按 `requirements.txt` 锁定版本安装：
  fastapi 0.165.0、uvicorn 0.55.0（standard）、psycopg[binary] 3.3.9、
  psycopg-pool 3.3.3、python-multipart 0.0.34、pydantic 2.14.4；
- 服务以 `uvicorn app.main:app --host 127.0.0.1 --port 8000` 启动，
  启动时自动建表并创建两条外键与归属触发器。

容器化路径的替代验证：

- `docker-compose.yml` 用 PyYAML 解析并断言了服务/镜像/构建上下文/健康检查/
  `depends_on: service_healthy`/连接串/端口/数据卷，全部通过；
- 另建**全新空 venv** 执行 `pip install -r requirements.txt` 成功，
  所有模块可导入（等价验证 Dockerfile 的依赖安装层）；
- Dockerfile 为标准 `python:3.11-slim` + 拷贝代码 + uvicorn 启动，
  未使用任何需要 root/系统包的步骤（psycopg 用 binary wheel 自带 libpq）。

> 待在有 Docker 的环境执行的最终验收命令：
> `docker compose up --build -d && python3 scripts/e2e_check.py http://127.0.0.1:8000`

## 2. 数据库约束核验（直接查 catalog + 直接 SQL 反证）

`pg_constraint` 实际对象：

| 约束/触发器 | 类型 | 可延迟 | 定义 |
|---|---|---|---|
| `ports_device_fkey` | FK | 否（即时） | `FOREIGN KEY (device_code) REFERENCES devices(device_code)` |
| `devices_uplink_port_fkey` | FK | 是，`INITIALLY DEFERRED` | `FOREIGN KEY (uplink_port_serial) REFERENCES ports(port_serial)` |
| `devices_uplink_owner_trg` | CONSTRAINT TRIGGER | 是，`INITIALLY DEFERRED` | 提交时校验上联端口归属本设备 |
| `ports_pkey` / `devices_pkey` | PK | — | `port_serial` / `device_code` 唯一 |

三条负向 SQL 直接打数据库，均被拒绝且数据未变（计数保持 128 设备 / 497 端口）：

```text
INSERT INTO ports ... ('FK-BAD-1','DEV-NOPE',...)
ERROR: violates foreign key constraint "ports_device_fkey"
DETAIL: Key (device_code)=(DEV-NOPE) is not present in table "devices".

INSERT INTO devices ... ('FK-BAD-2', ..., 'NO-SUCH-SN')
ERROR: violates foreign key constraint "devices_uplink_port_fkey"
DETAIL: Key (uplink_port_serial)=(NO-SUCH-SN) is not present in table "ports".

BEGIN; INSERT INTO devices ... ('FK-OWN', ..., 'SN-A01-UPL'); COMMIT;
ERROR: device FK-OWN uplink port SN-A01-UPL is not owned by this device
CONTEXT: PL/pgSQL function check_device_uplink_owner() line 9 at RAISE
```

## 3. 端到端场景实测（`scripts/e2e_check.py`）

命令：`python3 scripts/e2e_check.py http://127.0.0.1:8000`（全新库起跑）
原始日志：[`evidence/e2e_check.log`](evidence/e2e_check.log)

**结果：通过断言 63 条，失败 0 条，退出码 0。** 场景与结果对照：

| 阶段 | 输入 | 实测摘要 | 关键断言 |
|---|---|---|---|
| 0 健康 | `GET /api/health` | `{"status":"ok","database":"up"}` | ✅ |
| 1 正常装载 | `samples/normal`（3 设备 / 7 端口） | `accepted=3 rejected=0`，插入 3 设备 7 端口，`ok=true` | A01 3 端口、A02/A03 各 2；设备详情含上联对象且上联在自家清单；端口详情带设备名；过滤/中文搜索/404 正确（15 条） |
| 2 坏组首送 | `samples/attempt1_bad`（5 组 + 1 游离行） | `accepted=3`（B100/B200/B400）、`rejected=2`（B300/B500）、`file_errors=1`，插入 6 端口，`ok=false` | B300 `UPLINK_PORT_MISSING` 指向 `devices.csv:4` 列 `uplink_port_serial`、消息含 `SN-B300-UPL`；B500 `PORT_SERIAL_CONFLICT`，`existing_owner=DEV-B400`，行号 `devices.csv:6` + `ports.csv:9`；游离行 `ORPHAN_PORT_DEVICE` @ `ports.csv:11` key `SN-ORPHAN-1`→`DEV-NOPE`；坏组 404 整组回滚；争用序列号归 B400；查档不变量成立（22 条） |
| 3 修正重送 | `samples/attempt2_fixed` | `accepted=2`（B300/B500）、`reused=3`（B100/B200/B400）、`rejected=0`、`file_errors=0`，`ok=true` | 总量 8 设备 / 17 端口 / 8 个自属上联；B300 端口恰为 `SN-B300-UPL+SN-B300-GE1`；B500 上联 `SN-B500-UPL`；`serial=SHARED` 仅余 `SN-SHARED-9`（13 条） |
| 4 改动退回 | `samples/attempt3_changed`（B200 名称改 `agg-sw-200-renamed`） | `reused=4`、`rejected=1`（B200） | `GROUP_CHANGED` 差异 `device_name: 'agg-sw-200' -> 'agg-sw-200-renamed'`，行号 `devices.csv:3` 列 `device_name`；库中 B200 名称仍是旧值、端口仍 2 个；总量不变（10 条） |
| 5 幂等再送 | 再次 `attempt2_fixed` | `accepted=0 reused=5 rejected=0` | 总量仍 8/17（2 条） |
| 6 请求级错误 | 缺必需表头 CSV；空 multipart | 400 `CSV_FORMAT_ERROR`；422 | ✅（2 条） |

curl 全流程（带 JSON 美化输出）另跑一遍并归档：
[`evidence/demo_curl_output.log`](evidence/demo_curl_output.log)（666 行，
四个批次的 summary/group status/错误行号与上表完全一致）。

### 实测中发现并修复的问题（对照改动试跑的价值）

1. 首跑暴露 `Connection` 没有 `executemany`（psycopg3 中在 Cursor 上），
   已改为 `with conn.cursor() as cur: cur.executemany(...)`，修复后全绿；
2. 测试脚本对中文 query 未百分号编码导致 `UnicodeEncodeError`，
   已在脚本侧 `quote()`（服务端对百分号编码中文查询实测返回正确结果，
   裸 UTF-8 路径会被 HTTP 层拒绝，属标准行为）；curl 示例改用 `-G --data-urlencode`；
3. 报告模型补声明 `referenced_device` 字段，使游离端口引用的缺失设备编码
   能随 JSON 响应返回。

## 4. 装载期间照常查档（并发可见性实测）

命令：`python3 scripts/concurrency_check.py http://127.0.0.1:8000 120`
原始日志：[`evidence/concurrency_check.log`](evidence/concurrency_check.log)

```text
批次前缀 CC1203073646：120 设备 / 480 端口
装载耗时 0.30s；轮询快照 19 次；观察到最大已提交设备数 119
装载摘要: accepted=120 rejected=0 inserted_devices=120 inserted_ports=480 file_errors=0
并发可见性校验: 通过 ✅ 装载期间查询始终看到成套设备
```

轮询线程以 10ms 间隔请求 `GET /api/devices?q=<批次前缀>`，对每个已出现设备断言：
端口数恒为 4（组事务原子，不会出现设备先于端口可见）、上联序列号必在自家端口清单、
每个端口 `device_code` 与设备一致。**19 个快照、最多观察到 119/120 台已提交设备
（确实抓到了装载进行中），违例 0 条。** 装载走线程池 + 连接池，查询端点使用独立连接，
期间健康检查与查档请求均正常响应。

## 5. 其他验证

- 中文表头别名：用 `设备编码/设备名称/机房/机柜/上联端口序列号` 与
  `端口序列号/所属设备/端口名称/端口类型/速率` 解析，字段映射全部正确；
- `GET /docs` → 200；`/openapi.json` 列出全部 8 个路径；
- 最终库状态（含并发批次）：`/api/stats` →
  `{"devices":128,"ports":497,"self_owned_uplinks":128}`
  （样例四阶段 8/17 + 并发批 120/480；128 台设备上联全部自属）；
- 全新 venv 安装 `requirements.txt`：`FRESH_REQS_OK 0.165.0 0.55.0 3.3.9 2.14.4`。

## 6. 结论

需求中的功能点均已实现并在真实 PostgreSQL + 真实 HTTP 服务上实测通过：
两份 CSV 接收、成套组模型、双向数据库外键、端口序列号全库唯一与设备表顺序争用接纳、
缺行/约束失败整组退回并标注行号原因、装载中查档与原子可见、坏组修正整批重送、
相同组沿用/变化组退回、Docker Compose 编排与 API 请求齐备。

唯一未在本沙箱完成的是 **Docker daemon 内的 `docker compose up` 实跑**
（环境无 Docker 且无 root）；编排文件与镜像依赖已做静态/等价验证，
在标准 Docker 环境按 README 第 2 节启动后，可直接用 `scripts/e2e_check.py` 复验。
