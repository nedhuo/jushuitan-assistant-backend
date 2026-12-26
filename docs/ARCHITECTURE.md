# 后端系统架构与设计文档（ARCHITECTURE）

本文档定义 `jushuitan-assistant-backend` 的分层架构、数据模型、同步与限流策略、安全设计及代码规范。

---

## 1. 总体架构

后端采用**单体模块化分层架构**，同一进程内同时承载三类入口：
1. **Android App REST API**（`/api/v1/*`，JWT + RBAC 鉴权）
2. **远程只读 MCP Server**（`/mcp`，Streamable HTTP + 独立 Bearer API Key 鉴权）
3. **聚水潭 Webhook 回调入口**（`/webhooks/jushuitan/*`，签名/来源校验）

```text
           [Android App]                 [AI Agent / Dify / Cursor]
                 │ HTTPS (JWT)                      │ HTTPS (MCP Bearer Key)
                 ▼                                  ▼
      ┌─────────────────────┐            ┌──────────────────────┐
      │  api/ (FastAPI REST)│            │ mcp_server/ (FastMCP)│
      └──────────┬──────────┘            └──────────┬───────────┘
                 │           只读/读写分流           │ (严格只读)
                 └────────────────┬─────────────────┘
                                  ▼
                 ┌──────────────────────────────────┐
                 │         services/ (业务层)        │
                 │  - supply_service (货源唯一口径)  │
                 │  - order_service  (审单推单+审计) │
                 │  - sync_service   (增量+Webhook) │
                 │  - auth_service   (JWT + RBAC)   │
                 └────────┬───────────────┬─────────┘
                          │               │
                          ▼               ▼
             ┌──────────────────┐  ┌──────────────────────────┐
             │  db/ (SQLAlchemy)│  │ jushuitan/ (开放平台网关) │
             │  SQLite WAL / PG │  │ 签名 · 4QPS限流 · 自动续期│
             └──────────────────┘  └─────────────┬────────────┘
                                                 │ HTTPS POST
                                                 ▼
                                         [聚水潭开放平台]
```

### 架构原则
- **单一真相源**：`available = qty - order_lock` 与 `in_stock = available > 0` 的判断逻辑只存在于 `services/supply_service.py`，REST API、订单明细库存挂标、MCP Tool 全部复用同一业务方法，杜绝口径漂移。
- **线性可读、浅层控制流**：主流程自上而下线性编写，使用早返回（Guard Clauses）避免深层嵌套；不做多余抽象层（不硬塞无意义 Interface/AbstractFactory）；单调用方辅助逻辑保持简洁清晰。
- **严格契约（无静默兜底）**：不伪造缺失库存、不把聚水潭错误吞掉返回假成功；外部接口失败时明确记录日志并返回结构化错误码。
- **数据模型独立归档**：ORM 模型、Pydantic 请求/响应 Schema、聚水潭原始 DTO 分别放在独立文件中，避免业务 Service 膨胀。

---

## 2. 目录与模块划分

```text
jushuitan-assistant-backend/
├── pyproject.toml                  # 依赖、ruff、pytest 配置
├── Dockerfile                      # 多阶段非 root 生产镜像
├── docker-compose.yml              # 后端 + SQLite WAL 卷 + 可选 Caddy HTTPS
├── deploy/                         # entrypoint.sh / Caddyfile.example / backup_sqlite.sh
├── alembic.ini
├── alembic/                        # 数据库迁移脚本
├── app/
│   ├── main.py                     # FastAPI 应用装配、挂载 /mcp、启停调度器
│   ├── config.py                   # Pydantic Settings 环境变量配置
│   ├── errors.py                   # 统一领域异常与 HTTP 错误码映射
│   ├── scheduler.py                # APScheduler 定时任务注册（同步 + Token 续期）
│   ├── db/
│   │   ├── base.py                 # DeclarativeBase、Engine（SQLite WAL / PG）
│   │   ├── session.py              # SessionLocal 与 FastAPI 依赖注入
│   │   └── models.py               # 8 张核心 ORM 表定义
│   ├── schemas/                    # 独立 Pydantic 契约模型（按域分文件）
│   │   ├── common.py               # 分页、统一响应、时区序列化、错误体
│   │   ├── auth.py
│   │   ├── dashboard.py
│   │   ├── supply.py
│   │   ├── order.py
│   │   └── admin.py
│   ├── jushuitan/                  # 聚水潭开放平台网关与统一解析层
│   │   ├── signer.py               # MD5 签名算法（纯函数，易于单测）
│   │   ├── rate_limiter.py         # 进程级异步令牌桶（默认 4 req/s）
│   │   ├── token_manager.py        # Token 持久化读取、并发加锁刷新、30 天续期
│   │   ├── client.py               # httpx 异步客户端（组包、签名、限流、读重试/写禁重试）
│   │   ├── gateway.py              # 按业务命名的聚水潭读写 API 方法封装
│   │   └── parsers.py              # 统一的聚水潭时间/订单/库存报文解析与落库辅助
│   ├── services/                   # 领域业务层（单一真相源 + CQRS 分包）
│   │   ├── orders/                 # 订单读写分离（query.py 只读查询 / commands.py 6 项写操作）
│   │   ├── sync/                   # 同步引擎（windows.py 7 天分片 / engine.py 分域同步）
│   │   ├── supply_service.py       # 货源唯一判定口径（available = qty - order_lock）
│   │   ├── auth_service.py         # 密码哈希（Argon2id）、JWT 签发与校验
│   │   ├── user_service.py         # 成员 CRUD 与最后活跃管理员保护
│   │   ├── archive_service.py      # 店铺/分仓/物流/供销商基础档案只读查询
│   │   ├── dashboard_service.py    # 工作台概览聚合
│   │   ├── webhook_service.py      # Webhook 鉴权、报文解析与原子入库
│   │   ├── settings_service.py     # system_settings 与同步游标读写
│   │   └── audit_service.py        # 脱敏写操作审计记录落库与行级权限查询
│   ├── api/                        # 薄 REST / Webhook 协议适配层（不直接写业务逻辑）
│   │   ├── deps.py                 # 当前用户解析、require_roles(...) 权限守卫
│   │   ├── auth.py                 # /api/v1/auth/*
│   │   ├── dashboard.py            # /api/v1/dashboard
│   │   ├── supply.py               # /api/v1/supply/*
│   │   ├── orders.py               # /api/v1/orders/*
│   │   ├── archives.py             # /api/v1/archives/*
│   │   ├── admin.py                # /api/v1/admin/*
│   │   └── webhook.py              # /webhooks/jushuitan/*
│   ├── mcp_server/                 # 薄只读 MCP 协议层（仅依赖只读 Service）
│   │   ├── auth.py                 # Streamable HTTP Bearer API Key 中间件
│   │   └── server.py               # FastMCP 实例与 6 个只读 Tool 定义
│   └── cli/                        # 独立命令行工具子包（保留根目录兼容入口）
│       ├── dev_seed.py             # APP_ENV=dev 本地模拟数据种子
│       ├── live_verify_checks.py   # 真实接口联调 5 项检查逻辑
│       └── live_verify.py          # 联调自检报告与 CLI 入口
└── tests/                          # 覆盖签名、网关、同步、货源、订单、RBAC、MCP、Webhook 与联调工具
```

---

## 3. 核心模块关键设计

### 3.1 聚水潭网关（`app/jushuitan/`）

1. **签名（`signer.py`）**：
   - 输入全部非 `sign` 参数字典与 `app_secret`；
   - 按 Key 的 ASCII 升序拼接 `key + value`（原始 UTF-8 字符串，**禁止预先 URL 编码**，`biz` 保持完整 JSON 字符串）；
   - 仅在头部拼接 `app_secret`，计算 32 位小写 MD5；
   - 单元测试固化聚水潭官方样例向量（预期值 `395f5a78b446be465ac03a02491296c7`）作为回归基准。
2. **限流与重试（`rate_limiter.py` + `client.py`）**：
   - 异步令牌桶默认限制 `4 req/s`（低于聚水潭常见 `5 QPS` 上限）；
   - 仅对网络超时、HTTP 5xx 或聚水潭流控错误码执行指数退避重试（最多 2 次）；
   - **写接口禁止在超时未知结果时盲目重试**，避免重复打标或重复取消。
3. **Token 自动续期（`token_manager.py`）**：
   - 启动时优先从 `jst_token_state` 表加载；若表为空且环境变量配置了初始 Token，则写入表作为初始态；
   - 续期任务每天定时巡检，当距离过期不足 3 天时调用 `/openWeb/auth/refreshToken` 并以进程锁串行执行，防止并发重复刷新导致旧 Token 失效；
   - 续期结果立即原子更新数据库，并在工作台与管理员页面展示 `expires_at` 与剩余天数。

### 3.2 数据同步与本地镜像（`sync_service.py`）

| 数据域 | 同步方式 | 频率 / 触发 | 说明 |
| --- | --- | --- | --- |
| 基础档案（店铺/分仓/物流/供销商） | 全量拉取覆盖 | 启动时 + 每 6 小时 | 数据量小，用于切仓/改快递下拉选项与 MCP 查询 |
| 商品 SKU (`sku_cache`) | 增量游标 (`modified_begin/end`) | 每 10 分钟 | 单次时间窗严格 `<= 7` 天，分页 `page_size=100` |
| 汇总库存 (`inventory_cache`) | Webhook 实时写库 + 增量对账 | Webhook 实时 + 每 3 分钟兜底 | `wms_co_id` 不传（查汇总）；单条详情页可触发即时回源 |
| 订单 (`order_cache`) | 增量拉取近期订单 | 每 2 分钟 | 覆盖 `WaitConfirm`、`Question`、`WaitOuterSent`、`Sent`；App 执行写操作后立即单单回源刷新 |

- **Webhook 响应契约**：处理完成后严格返回 `{"code": "0", "msg": "执行成功"}`；若入库失败返回非 0 以便聚水潭触发重试。
- **时间窗防漏单**：增量游标回拨 60 秒做重叠查询，并以主键 `upsert` 保证幂等。

### 3.3 订单审单推单与幂等防重（`order_service.py`）

- **单据货源自动挂标**：读取订单明细 `items_json` 后，批量查询 `inventory_cache` 注入每个明细行的 `qty`、`order_lock`、`available`、`in_stock`、`low_stock`，并聚合生成订单级 `has_out_of_stock` 布尔标记。
- **写操作统一前置守卫**：
  1. 校验用户角色为 `operator` 或 `admin`；
  2. 校验目标订单当前状态合法性（例如：`releaseOrder` 仅允许 `WaitConfirm` 且未包含放行标签；已含放行标签直接返回幂等提示，不重复请求聚水潭）；
  3. 调用聚水潭对应写接口；
  4. **无论成功或失败，均写入 `audit_logs`**（记录 `user_id`、动作、单号、请求摘要、结果状态、聚水潭错误码/消息）；
  5. 写成功后立即回源查询该订单刷新 `order_cache`，返回最新订单快照给 App。

---

## 4. 数据库表设计（SQLite WAL / PostgreSQL 兼容）

1. **`jst_token_state`**
   - `id` (PK, 固定 1)
   - `access_token` (TEXT, NOT NULL)
   - `refresh_token` (TEXT, NOT NULL)
   - `expires_at` (DATETIME, NOT NULL)
   - `updated_at` (DATETIME, NOT NULL)
2. **`sku_cache`**
   - `sku_id` (VARCHAR(64), PK)
   - `i_id` (VARCHAR(64), INDEX)
   - `name` (VARCHAR(255), INDEX)
   - `properties_value` (VARCHAR(255))
   - `barcode` (VARCHAR(64), INDEX)
   - `enabled` (BOOLEAN, DEFAULT TRUE)
   - `pic_url` (TEXT)
   - `jst_modified` (DATETIME, INDEX)
   - `synced_at` (DATETIME, NOT NULL)
3. **`inventory_cache`**
   - `sku_id` (VARCHAR(64), PK)
   - `qty` (INTEGER, NOT NULL)
   - `order_lock` (INTEGER, NOT NULL)
   - `available` (INTEGER, NOT NULL, INDEX) — 始终等于 `qty - order_lock`
   - `jst_modified` (DATETIME, INDEX)
   - `synced_at` (DATETIME, NOT NULL)
4. **`order_cache`**
   - `o_id` (BIGINT, PK) — 聚水潭内部单号
   - `so_id` (VARCHAR(64), INDEX) — 线上订单号
   - `shop_id` (BIGINT, INDEX)
   - `shop_name` (VARCHAR(128))
   - `order_type` (VARCHAR(64)) — 如 `普通订单` / `分销Plus`
   - `order_from` (VARCHAR(64))
   - `status` (VARCHAR(32), INDEX) — `WaitPay` / `WaitConfirm` / `Question` / `WaitOuterSent` / `Delivering` / `Sent` / `Cancelled`
   - `pay_date` (DATETIME, INDEX)
   - `labels_json` (TEXT, NOT NULL) — JSON 数组
   - `buyer_message` (TEXT)
   - `remark` (TEXT)
   - `wms_co_id` (BIGINT)
   - `lc_id` (VARCHAR(64))
   - `logistics_company` (VARCHAR(128))
   - `l_id` (VARCHAR(64)) — 快递单号（供销商发货后回传）
   - `items_json` (TEXT, NOT NULL) — 明细 JSON 数组
   - `jst_modified` (DATETIME, INDEX)
   - `synced_at` (DATETIME, NOT NULL)
5. **`base_archive_cache`**
   - `archive_type` (VARCHAR(32), PK) — `shops` / `warehouses` / `logistics` / `suppliers`
   - `payload_json` (TEXT, NOT NULL)
   - `synced_at` (DATETIME, NOT NULL)
6. **`users`**
   - `id` (INTEGER, PK AUTOINCREMENT)
   - `username` (VARCHAR(64), UNIQUE, NOT NULL)
   - `password_hash` (VARCHAR(255), NOT NULL)
   - `role` (VARCHAR(16), NOT NULL) — `viewer` / `operator` / `admin`
   - `is_active` (BOOLEAN, DEFAULT TRUE, NOT NULL)
   - `created_at` (DATETIME, NOT NULL)
7. **`audit_logs`**
   - `id` (INTEGER, PK AUTOINCREMENT)
   - `user_id` (INTEGER, INDEX, NOT NULL)
   - `username` (VARCHAR(64), NOT NULL)
   - `action` (VARCHAR(64), INDEX, NOT NULL) — `order.release` / `order.exception` / `order.remark` / `order.warehouse` / `order.logistics` / `order.cancel` / `admin.settings` / `admin.sync`
   - `target_id` (VARCHAR(64), INDEX)
   - `request_payload` (TEXT, NOT NULL)
   - `result_status` (VARCHAR(16), NOT NULL) — `success` / `failed` / `noop`
   - `error_message` (TEXT)
   - `created_at` (DATETIME, INDEX, NOT NULL)
8. **`system_settings`**
   - `key` (VARCHAR(64), PK)
   - `value` (TEXT, NOT NULL)
   - `updated_at` (DATETIME, NOT NULL)

---

## 5. 安全与运维设计

- **鉴权隔离**：App 用户 JWT 与 MCP `MCP_API_KEY` 完全独立；MCP 中间件校验 `Authorization: Bearer <MCP_API_KEY>`（常量时间比对 `hmac.compare_digest`），且 `/mcp` 挂载的 Server 仅注册只读 Tool，在代码层杜绝越权写入。
- **密码与密钥安全**：用户密码使用 Argon2id（或 bcrypt）哈希；任何日志输出均脱敏 `app_secret`、`access_token`、`refresh_token`、`password`、`MCP_API_KEY`。
- **SQLite 并发配置**：启用 `PRAGMA journal_mode=WAL;`、`PRAGMA busy_timeout=5000;`、`PRAGMA foreign_keys=ON;`，满足小团队多端读取 + 后台同步写入并发；如需多副本横向扩展，直接将 `DATABASE_URL` 切换为 PostgreSQL 即可。
- **容器化部署**：单镜像启动 `uvicorn`，通过 Volume 挂载 `./data` 持久化 SQLite 文件（或连接外部 PostgreSQL）；通过 Nginx / Caddy 终止 HTTPS 证书。
