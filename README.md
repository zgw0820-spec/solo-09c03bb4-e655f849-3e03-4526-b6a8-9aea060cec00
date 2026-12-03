# 机房设备-端口成套装载服务（FastAPI + PostgreSQL + Docker Compose）

机房迁库后，设备与端口未装齐。本服务接收 **两份 CSV**（设备表、端口表），把
**一台设备与其所属全部端口（含它必须指定的自家上联端口）作为一个成套组**
装入 PostgreSQL：

- 设备的上联端口、端口的所属设备，两条关系都由 **数据库外键约束** 强制；
- 端口序列号 **全库唯一**；同批争用时 **严格按设备表行顺序** 靠前的组先接纳；
- 缺行 / 违反约束 → **整组退回**，报告中给出 **CSV 文件名、物理行号、列名、业务键和原因码**；
- 每个组一个事务，设备与全部端口同提交/同回滚；装载期间查档照常，已提交的组完整可见；
- 坏组修好后可 **整批重送**：已入库且“设备资料 + 端口清单”完全相同的组 **沿用（reused）**，
  有任何变化的已入库组 **整组退回（GROUP_CHANGED）**，不静默覆盖；
- 服务与数据库用 **Docker Compose 一键启动**，并附装载/查档 API 请求与可复跑实测脚本。

---

## 1. 目录结构

```
/workspace
├── app/                      # FastAPI 服务
│   ├── main.py               # 路由：装载 / 查档 / 健康检查 / OpenAPI
│   ├── config.py             # DATABASE_URL 等环境配置
│   ├── database.py           # 连接池 + 建表、两条外键、上联归属触发器
│   ├── csvio.py              # CSV 解析（物理行号、中英文表头别名）
│   ├── importer.py           # 分组、顺序接纳、校验、幂等比对、错误映射
│   ├── queries.py            # 设备/端口查档 SQL
│   └── schemas.py            # 响应模型
├── samples/                  # 四组演示 CSV（见 samples/README.md）
│   ├── normal/               # ① 正常装载（3 设备 / 7 端口）
│   ├── attempt1_bad/         # ② 坏组首送（缺上联行 + 序列号争用 + 游离端口）
│   ├── attempt2_fixed/       # ③ 修正后整批重送（好组沿用、坏组接纳）
│   └── attempt3_changed/      # ④ 改动已入库组后重送（变化被整组退回）
├── scripts/
│   ├── e2e_check.py          # 63 条断言的端到端场景实测（纯标准库）
│   ├── concurrency_check.py  # 装载中持续查档的原子可见性验证
│   └── demo_curl.sh           # 全部 API 的 curl 演示
├── docs/
│   ├── TEST_REPORT.md         # 实测结果报告
│   └── evidence/              # 实测原始日志
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## 2. 用 Docker Compose 启动（推荐）

需要 Docker Engine 24+ 与 Docker Compose v2（`docker compose` 命令）。

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build -d

# 看日志 / 等数据库健康
docker compose logs -f api
curl http://127.0.0.1:8000/api/health
# {"status":"ok","database":"up"}

# 交互式 API 文档
# http://127.0.0.1:8000/docs
```

Compose 会启动：

| 服务 | 镜像 | 端口 | 说明 |
|---|---|---|---|
| `db` | `postgres:16-alpine` | 宿主 `5432` → 容器 `5432` | 库名 `device_port`，用户/密码 `importer/importer_pwd`，数据卷 `dpi_pgdata`，带 `pg_isready` 健康检查 |
| `api` | 本目录 `Dockerfile`（python:3.11-slim） | 宿主 `8000` → 容器 `8000` | 启动时自动建表/建约束；`depends_on: db(condition: service_healthy)` |

停止 / 清理：

```bash
docker compose down          # 停止，保留数据卷
docker compose down -v       # 连同数据库卷一起删除（回到全新库）
```

> 凭据与连接串都在 `docker-compose.yml` 中，生产环境请改用环境变量/密钥管理。
> 宿主 5432/8000 被占用时，改 compose 里的端口映射即可（容器内端口不变）。

### 本地裸机运行（没有 Docker 时）

需要一个 PostgreSQL 14+（实测用 16.16，免 root 解包运行亦可）：

```bash
createdb device_port          # 或 CREATE DATABASE device_port;
pip install -r requirements.txt
export DATABASE_URL=postgresql://importer:importer_pwd@127.0.0.1:5432/device_port
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

表结构、外键、触发器在应用启动时自动创建，无需手动迁移。

## 3. 两份 CSV 的格式

上传为 `multipart/form-data`，两个文件字段名固定为 **`devices`** 与 **`ports`**。
编码 UTF-8（带 BOM 也可）；表头支持下列规范英文名，也兼容括号内的中文别名。

### `devices.csv`（设备表，顺序即同批接纳顺序）

| 列名（规范） | 中文别名 | 必填 | 说明 |
|---|---|---|---|
| `device_code` | 设备编码 / 设备编号 / 设备ID | ✅ | 设备业务主键，全库唯一 |
| `device_name` | 设备名称 / 主机名 | ✅ | 设备资料 |
| `uplink_port_serial` | 上联端口序列号 / 上联端口 / 上联口 | ✅ | **必须是本机 `ports.csv` 中属于同一设备的端口序列号** |
| `site` | 机房 / 站点 / 数据中心 | 可选 | 机房位置 |
| `rack` | 机柜 / 机架 | 可选 | 机柜编号 |

### `ports.csv`（端口表）

| 列名（规范） | 中文别名 | 必填 | 说明 |
|---|---|---|---|
| `port_serial` | 端口序列号 / 端口SN / 序列号 | ✅ | **全库唯一**（数据库主键 + 唯一约束） |
| `device_code` | 所属设备 / 设备编码 / 设备编号 | ✅ | 必须引用 `devices.csv` 中存在的设备，且数据库外键强制 |
| `port_name` | 端口名称 / 端口名 / 接口名 | ✅ | 如 `GE0/0/1` |
| `port_type` | 端口类型 / 接口类型 | 可选 | 如 `GE`、`SFP+`、`QSFP28` |
| `speed_mbps` | 速率 / 带宽 / 速度 | 可选 | 正整数，单位 Mbps |

行号约定：**CSV 物理行号**，表头是第 1 行，第一条数据是第 2 行；完全空白行跳过。
错误对象里的 `rows[].line` 即该物理行号，`column` 是规范列名，`key` 是该行业务键。

最小示例：

```csv
# devices.csv
device_code,device_name,site,rack,uplink_port_serial
DEV-01,核心交换机-01,北京亦庄机房,RACK-A1,SN-DEV01-UPL
```
```csv
# ports.csv
port_serial,device_code,port_name,port_type,speed_mbps
SN-DEV01-UPL,DEV-01,Uplink-1,QSFP28,100000
SN-DEV01-GE1,DEV-01,GE0/0/1,GE,1000
```

## 4. 装载语义（关键规则）

1. **组（group）**：`devices.csv` 一行设备 + `ports.csv` 中所有 `device_code` 等于它的端口行。
   设备的上联端口必须落在本组端口清单内——即“设备指定属于自己的上联端口”。
2. **顺序接纳**：按 `devices.csv` 行顺序逐组处理；每组一个独立事务提交。
   同批出现相同 `port_serial`（组内重复或跨设备争用）时，靠前的设备组先提交占用，
   靠后的组在唯一约束处失败、整组回滚，错误里给出冲突行号与已占用设备。
3. **两条数据库外键**（`app/database.py`）：
   - `ports.device_code → devices.device_code`，即时校验；
   - `devices.uplink_port_serial → ports.port_serial`，`DEFERRABLE INITIALLY DEFERRED`，
     以支持组内“先插设备、后插端口”的写入顺序，提交时仍由外键强制；
   - 另有延迟约束触发器 `devices_uplink_owner_trg`，在提交时校验
     “上联端口的 `device_code` 必须等于本设备编码”，把成套一致性也落到数据库。
4. **失败退回**：必填缺失、速率非法、设备编码表内重复、组内序列号重复、
   上联缺行、游离端口（端口引用了设备表中不存在的设备）、唯一/外键/触发器冲突，
   都会把对应组标记为 `rejected` 并附 `code + message + rows`；该组事务回滚，不留半成品。
   其他组不受影响，已提交组立即可查。
5. **整批重送与幂等沿用**：每次都收完整两份 CSV。对已存在的设备组，
   逐字段比对设备资料（名称/机房/机柜/上联序列号）与端口清单
   （序列号集合 + 名称/类型/速率）：
   - 完全一致 → `status=reused`，不写库；
   - 有任何差异 → `status=rejected`、`code=GROUP_CHANGED`，`differences` 列出
     字段级新旧值与行号，**不覆盖**库中资料。
6. **响应形态**：请求能被解析就返回 HTTP 200 + 结构化批次报告
   （`summary` + 每 `groups[]` 结果 + `file_errors[]` + 总标志 `ok`）；
   仅当 CSV 缺必需列、编码错误、文件为空、表单缺失等请求级问题才返回 400/422。

错误码表：

| code | 含义 |
|---|---|
| `MISSING_FIELD` | 必需列值为空 |
| `INVALID_SPEED` | `speed_mbps` 不是正整数 |
| `DUPLICATE_DEVICE_CODE_IN_FILE` | 设备编码在 devices.csv 内重复（顺序上只接纳首次） |
| `DUPLICATE_PORT_SERIAL_IN_GROUP` | 同组端口清单内序列号重复 |
| `UPLINK_PORT_MISSING` | 设备指定的上联序列号在本组端口行中不存在（缺行） |
| `ORPHAN_PORT_DEVICE` | 端口引用的设备在 devices.csv 中没有对应行 |
| `GROUP_CHANGED` | 已入库组的资料/端口清单与提交不一致，整组退回 |
| `PORT_SERIAL_CONFLICT` | 端口序列号全库唯一冲突（含 `existing_owner`） |
| `DEVICE_CODE_CONFLICT` | 设备编码已存在（并发等） |
| `FOREIGN_KEY_VIOLATION` / `UPLINK_NOT_OWNED` / `CONSTRAINT_VIOLATION` / `DATABASE_ERROR` / `INTERNAL_ERROR` | 数据库约束/兜底错误 |
| `CSV_FORMAT_ERROR`（HTTP 400 detail.code） | 表头/编码/语法问题 |

## 5. API 请求示例

服务启动后基址 `http://127.0.0.1:8000`（容器内 api 监听 8000）。
以下命令也可直接运行 `bash scripts/demo_curl.sh` 一键走完全流程。

### 5.1 装载两份 CSV

```bash
# 正常装载（samples/normal）
curl -sS -X POST http://127.0.0.1:8000/api/imports/device-ports \
  -F "devices=@samples/normal/devices.csv;type=text/csv" \
  -F "ports=@samples/normal/ports.csv;type=text/csv" | python3 -m json.tool
```

坏组首送（报告中可看到 `DEV-B300` 的 `UPLINK_PORT_MISSING` @ `devices.csv:4`、
`DEV-B500` 的 `PORT_SERIAL_CONFLICT` @ `ports.csv:9` 且 `existing_owner=DEV-B400`、
游离端口 @ `ports.csv:11`）：

```bash
curl -sS -X POST http://127.0.0.1:8000/api/imports/device-ports \
  -F "devices=@samples/attempt1_bad/devices.csv;type=text/csv" \
  -F "ports=@samples/attempt1_bad/ports.csv;type=text/csv" | python3 -m json.tool
```

修好后**整批重送**（`attempt2_fixed`：补上 `SN-B300-UPL` 行、把争用的
`SN-SHARED-9` 改为 `SN-B500-UPL`、删除游离行）：原好组 `reused`，两个坏组 `accepted`：

```bash
curl -sS -X POST http://127.0.0.1:8000/api/imports/device-ports \
  -F "devices=@samples/attempt2_fixed/devices.csv;type=text/csv" \
  -F "ports=@samples/attempt2_fixed/ports.csv;type=text/csv" | python3 -m json.tool
```

改动已入库组后重送（`attempt3_changed` 把 `DEV-B200` 名称改成
`agg-sw-200-renamed`）：该组 `GROUP_CHANGED` 退回并给出第 3 行字段差异，库中旧值不变：

```bash
curl -sS -X POST http://127.0.0.1:8000/api/imports/device-ports \
  -F "devices=@samples/attempt3_changed/devices.csv;type=text/csv" \
  -F "ports=@samples/attempt3_changed/ports.csv;type=text/csv" | python3 -m json.tool
```

### 5.2 查档

```bash
# 健康 / 总量
curl -sS http://127.0.0.1:8000/api/health
curl -sS http://127.0.0.1:8000/api/stats
# {"devices":8,"ports":17,"self_owned_uplinks":8}   # 走完样例四阶段后

# 设备列表（内嵌每台设备的 ports 清单），支持 q 模糊 + 分页
curl -sS "http://127.0.0.1:8000/api/devices?limit=100" | python3 -m json.tool
curl -sS -G "http://127.0.0.1:8000/api/devices" --data-urlencode "q=北京"

# 单台设备详情：资料 + 全部端口 + uplink_port 对象
curl -sS http://127.0.0.1:8000/api/devices/DEV-A01 | python3 -m json.tool

# 端口列表：按设备精确过滤 / 按序列号模糊
curl -sS "http://127.0.0.1:8000/api/ports?device_code=DEV-A02"
curl -sS "http://127.0.0.1:8000/api/ports?serial=SHARED"

# 单个端口详情（含所属设备名称/机房/机柜）
curl -sS http://127.0.0.1:8000/api/ports/SN-A01-UPL | python3 -m json.tool
```

自动生成的 OpenAPI 文档：`http://127.0.0.1:8000/docs`（可直接在页面上上传 CSV 试跑）。

### 5.3 一键复跑实测脚本

```bash
# 先 docker compose up --build 启动；脚本只依赖 Python 标准库，建议在全新库上跑
python3 scripts/e2e_check.py http://127.0.0.1:8000        # 63 条断言
python3 scripts/concurrency_check.py http://127.0.0.1:8000 120
bash scripts/demo_curl.sh http://127.0.0.1:8000          # 完整 curl 流程
```

## 6. 实测结果（摘要）

完整报告见 **[`docs/TEST_REPORT.md`](docs/TEST_REPORT.md)**，原始日志在
[`docs/evidence/`](docs/evidence/)。本轮在与容器内相同的 FastAPI 代码 +
真实 PostgreSQL 16.16 上实测：

- `e2e_check.py`：**63/63 断言通过**，覆盖正常装载、坏组首送三类缺陷、
  修正重送（沿用/接纳）、改动退回、幂等再送、400/422；
- `concurrency_check.py`：120 设备 / 480 端口 0.30s 装完，装载期间 19 次查档轮询
  （抓到最大 119 台已提交设备），**未出现任何“设备可见但端口不全/归属错误”**；
- 直接 SQL 反证三条数据库约束均生效（孤儿端口、缺失上联外键、跨设备上联触发器）；
- 全新虚拟环境按 `requirements.txt` 安装成功；`docker-compose.yml` 结构校验通过；
- 本构建沙箱无 Docker 守护进程/root，因此未能在沙箱内实际执行 `docker compose up`；
  容器启动路径（Dockerfile 依赖层、compose 编排、健康检查、连接串）已逐项核对，
  在带 Docker 的环境中按第 2 节即可启动。

## 7. 还没完成 / 可继续的工作

1. **Docker Compose 端到端实跑**：当前环境无 Docker daemon，compose 未在本机实际拉起；
   需在有 Docker 的环境执行 `docker compose up --build` 并跑 `scripts/e2e_check.py` 做最终验收。
2. **变更流程 API**：目前已入库组“有变化即退回、不覆盖”；后续可加
   `PUT /api/devices/{code}` 或带审批/版本号的变更接口，支持合法的资料/端口变更与审计。
3. **导入历史持久化**：批次报告当前同步返回、不落库；可加 `import_batches/import_errors`
   表与 `GET /api/imports/{batch_id}`，支持事后追溯与 Webhook 通知。
4. **大文件/流式与性能**：现在整份 CSV 读入内存、逐组事务提交；超大批次可改流式解析、
   批量 COPY 与分组 savepoint，并加并发装载（注意序列号争用顺序语义）。
5. **认证与多租户**：接口暂无鉴权；生产前应加 API Token/OAuth、操作审计与限流。
6. **更多校验**：端口速率与类型字典、设备-端口数量配额、CSV 行数上限、
   重复提交幂等键（`Idempotency-Key`）等可按机房规范补充。
