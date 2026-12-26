# 聚水潭分销助手后端 — 项目开发计划（DEV_PLAN）

- **适用仓库**：`jushuitan-assistant-backend`
- **关联文档**：[PRD](./PRD.md) · [ARCHITECTURE](./ARCHITECTURE.md) · [API_CONTRACT](./API_CONTRACT.md) · [JUSHUITAN_OPEN_API](./JUSHUITAN_OPEN_API.md)
- **编排方式**：按「阶段（Stage 1～4）→ 任务包（Task）→ 依赖顺序 → 验收标准（DoD）」组织，不绑定固定日历日期。

> 说明：本文档中的 **阶段 1～4** 与 `docs/PRD.md` §5.2 中的里程碑 `M1–M4` 一一对应。

---

## 0. 已确认架构与协作决策（ADR 摘要）

以下关键设计决策已评审确认，开发过程中严格遵循：

| 主题 | 确认方案 | 约束与影响 |
| --- | --- | --- |
| **数据库访问层** | **同步 SQLAlchemy 2.0**（默认 `sqlite:///./data/jushuitan_assistant.db`，开启 WAL / `busy_timeout=5000` / `foreign_keys=ON`） | 零额外异步 DB 驱动依赖，与 Alembic 迁移和 APScheduler 兼容；聚水潭外部 HTTP 调用仍使用 `httpx.AsyncClient` 异步执行。 |
| **凭证缺失期的开发策略** | 阶段 1/2 优先使用 `respx` 单元测试 + **仅限 `APP_ENV=dev` 的显式本地模拟/种子数据模式** | 严禁在非模拟模式下伪造库存或吞掉外部错误；待正式/测试凭证到位后执行独立的「真实接口联调门禁」。 |
| **Webhook 归属与鉴权** | 阶段 1 实现 `/webhooks/jushuitan/inventory` | 同时支持聚水潭标准 MD5 签名校验与可选独立 `JST_WEBHOOK_TOKEN` 校验；无公网域名时系统仅靠定时轮询即可完整运行。 |
| **冷启动历史回溯** | 首次空库启动按 **7 天分片**自动回溯 | 订单默认回溯近 14 天，SKU 与库存默认回溯近 30 天（环境变量可配）；游标持久化在 `system_settings`（`sync_cursor.*`），增量查询回拨 60 秒并 `upsert` 幂等；额外提供手动「历史全量回补」入口。 |
| **放行推单安全边界** | 后端硬校验缺货确认 + **先写备注再打放行标签** | 含缺货 SKU 的订单调用 `POST /api/v1/orders/{o_id}/release` 时必须显式传 `confirm_shortage=true`，否则返回 `409 SHORTAGE_CONFIRM_REQUIRED`；若同时传了 `remark`，先调用聚水潭备注接口，失败则中止推单。 |
| **目标部署形态** | 单台自有 Linux 服务器 + Docker Compose | 后端容器 + SQLite WAL 持久化卷 + Caddy/Nginx 自动 HTTPS，保留通过 `DATABASE_URL` 平滑切换 PostgreSQL 的能力。 |
| **Git 协作与门禁** | 按子任务小步提交，每阶段汇总提 **1 个 PR** | 每次合并前必须通过 `.venv/bin/ruff check app tests` 与 `.venv/bin/pytest`（与 `.github/workflows/ci.yml` 一致）。 |

---

## 1. 总体路线图与依赖关系

```mermaid
flowchart LR
    S1["阶段 1：后端底座 + 网关 + 镜像 + 只读 MCP"]
    S2["阶段 2：JWT/RBAC + App 只读 REST API"]
    S3["阶段 3：审单推单写闭环 + 审计 + 管理接口"]
    S4["阶段 4：Linux Docker Compose 部署与运维交付"]
    GATE["真实接口联调门禁（凭证到位即触发）"]

    S1 --> S2 --> S3 --> S4
    S1 -.-> GATE
    S3 -.-> GATE
    GATE -.-> S4
```

| 阶段 | 对应 PRD | 核心交付目标 | 建议分支名 |
| --- | --- | --- | --- |
| **阶段 1** | M1 | 配置/DB/Alembic、聚水潭网关与 Token 续期、同步引擎、库存 Webhook、只读货源与订单服务、6 个只读 MCP Tools、Dev 模拟模式与单测 | `feat/stage-1-foundation-mcp` |
| **阶段 2** | M2 | Argon2 密码与 JWT 认证、3 级 RBAC 守卫、工作台/查货源/查订单/基础档案只读 REST API、契约与权限测试 | `feat/stage-2-auth-readonly-api` |
| **阶段 3** | M3 | 订单 6 项写操作（含防呆/幂等/单单回源）、全量不可篡改审计日志、管理员配置/成员/手动同步与历史回补接口 | `feat/stage-3-order-writes-admin` |
| **联调门禁** | PRD §5.1 | 拿到聚水潭凭证后，真接口验证订单字段/密文、放行标签自动审单耗时、供销商接口权限、备注接口与 Webhook 实测 | `chore/live-integration-verify` |
| **阶段 4** | M4 | `Dockerfile`、`docker-compose.yml`、Caddy/Nginx HTTPS 反代模板、SQLite WAL 备份与生产运维手册 | `feat/stage-4-docker-ops` |

---

## 2. 阶段 1（对应 PRD M1）详细任务拆解

> 阶段 1 是整个后端的唯一业务底座，务必严格遵守 `AGENTS.md` 中的 5 条强约束，确保货源口径唯一、MCP 严格只读、签名与限流零缺陷。

### S1-T1：基础配置、统一异常与数据库底座
- **前置依赖**：无
- **产出文件**：
  - `app/config.py`（`pydantic-settings`，补充可选配置：`SYNC_INITIAL_ORDER_DAYS=14`、`SYNC_INITIAL_SKU_DAYS=30`、`JST_WEBHOOK_TOKEN=""`、`DEV_MOCK_MODE=false`）
  - `app/errors.py`（统一领域异常基类 + `API_CONTRACT.md` 规定的全部错误码与 HTTP 状态码映射 + FastAPI 全局异常处理器）
  - `app/db/base.py`（`DeclarativeBase`、同步 `Engine` 创建、SQLite `connect` 事件钩子注入 `PRAGMA journal_mode=WAL; busy_timeout=5000; foreign_keys=ON;`）
  - `app/db/session.py`（`SessionLocal`、上下文管理器、FastAPI `get_db` 依赖）
  - `app/db/models.py`（严格按 `ARCHITECTURE.md` §4 定义 8 张表：`jst_token_state`、`sku_cache`、`inventory_cache`、`order_cache`、`base_archive_cache`、`users`、`audit_logs`、`system_settings`）
  - `alembic.ini`、`alembic/env.py` 与初始迁移脚本 `alembic/versions/0001_initial_schema.py`
  - 更新 `.env.example`（仅补充新增配置项占位，严禁写入任何真实密钥）
- **验收标准（DoD）**：
  - `alembic upgrade head` 在全新 SQLite 文件上一次通过并创建全部 8 张表及索引；
  - 内存/临时 SQLite 测试可验证 WAL 模式与外键约束生效；
  - 统一错误响应体格式严格为 `{"code": "...", "message": "...", "detail": ...}`。

### S1-T2：聚水潭签名算法、限流器与 Token 自动续期
- **前置依赖**：`S1-T1`
- **产出文件**：
  - `app/jushuitan/signer.py`（纯函数 `sign_params(params, app_secret) -> str`，ASCII 升序拼接原始 UTF-8，头部拼接 `app_secret`，32 位小写 MD5，不对中文 URL 编码）
  - `app/jushuitan/rate_limiter.py`（进程级异步令牌桶，默认 `4 req/s`，支持配置调整）
  - `app/jushuitan/token_manager.py`（启动从 `jst_token_state` 读取，空表则从环境变量初始化；内置 `asyncio.Lock` 串行刷新；距过期 `< 3` 天时自动调用 `/openWeb/auth/refreshToken` 并原子落库）
- **验收标准（DoD）**：
  - `tests/test_signer.py` 通过官方基准向量校验（预期 `sign == "395f5a78b446be465ac03a02491296c7"`），且覆盖含中文 `biz`、缺失/多余 `sign` 字段等边界；
  - 并发调用 Token 刷新时，验证仅发起 1 次上游刷新请求并正确持久化新 `access_token`、`refresh_token`、`expires_at`。

### S1-T3：聚水潭异步客户端与只读网关方法
- **前置依赖**：`S1-T2`
- **产出文件**：
  - `app/jushuitan/client.py`（封装 `httpx.AsyncClient`、公共参数组装、`application/x-www-form-urlencoded;charset=UTF-8` 发送、限流接入、仅对**只读请求**的网络超时 / HTTP 5xx / 聚水潭流控码做最多 2 次指数退避重试、错误映射 `JST_API_ERROR` / `JST_RATE_LIMITED`、日志脱敏）
  - `app/jushuitan/gateway.py`（先实现阶段 1 所需的只读业务封装：店铺 `/open/shops/query`、仓库 `/open/wms/partner/query`、物流 `/open/logisticscompany/query`、供销商 `/open/api/drp/inneropen/partner/channel/querymysupplier`、SKU `/open/sku/query`、汇总库存 `/open/inventory/query`（不传 `wms_co_id`）、订单 `/open/orders/single/query`）
- **验收标准（DoD）**：
  - 使用 `respx` 测试正常响应、分页、业务错误码（透传原始 `msg`）、流控重试与超限失败；
  - 断言日志输出中绝不包含 `app_secret`、`access_token`、`refresh_token`。

### S1-T4：系统参数服务与货源唯一口径服务（Single Source of Truth）
- **前置依赖**：`S1-T1`、`S1-T3`
- **产出文件**：
  - `app/schemas/common.py`（分页结构 `PaginatedResponse`、错误响应模型、统一时区序列化辅助）
  - `app/schemas/supply.py`（`SupplySkuItem`、`SupplySkuDetail`）
  - `app/services/settings_service.py`（`system_settings` 读写：默认回落至环境变量 `release_label`、`low_stock_threshold`、`supplier_overdue_hours`，同时提供 `sync_cursor.*` 读写）
  - `app/services/supply_service.py`（**唯一货源判定实现**：`available = qty - order_lock`、`in_stock = available > 0`、`low_stock = 0 < available <= low_stock_threshold`；不含虚拟库存、不含采购在途、不区分分仓；支持关键词检索、状态筛选、批量按 `sku_ids` 映射库存、单批 `<= 20` 个 SKU 实时回源校准并写回 `inventory_cache`）
- **验收标准（DoD）**：
  - `tests/test_supply_service.py` 完整覆盖：`available > threshold`、`0 < available <= threshold`、`available == 0`、`available < 0`（超卖占用）、`sku_cache` 存在但 `inventory_cache` 缺失时不伪造库存（严格契约）、实时校准超过 20 个 SKU 时拒绝请求。

### S1-T5：数据同步引擎（冷启动 7 天分片回溯 + 增量定时任务）
- **前置依赖**：`S1-T3`、`S1-T4`
- **产出文件**：
  - `app/services/sync_service.py`：
    - 基础档案全量覆盖同步（`shops` / `warehouses` / `logistics` / `suppliers` → `base_archive_cache`，其中供销商接口权限不足时记录明确告警日志但不阻断其他档案同步）；
    - SKU / 库存 / 订单增量同步：读取 `sync_cursor.<domain>`，每次回拨 60 秒做重叠查询，主键 `upsert` 幂等；
    - **冷启动自动分片**：当游标为空时，自动按 `<= 7` 天窗口切分时间段回溯（订单默认 14 天，SKU 与库存默认 30 天，均可通过环境变量配置）；
    - 提供可复用的 `backfill_history(domain, days)` 方法，供 CLI 或后续阶段 3 管理员接口触发更长周期的历史全量回补；
    - 并发防重锁，避免同域同步任务重叠执行。
  - `app/scheduler.py`（APScheduler 任务注册：基础档案每 6 小时、SKU 每 10 分钟、库存兜底每 3 分钟、订单每 2 分钟、Token 每日巡检续期；支持测试/开发开关禁用自动调度）
- **验收标准（DoD）**：
  - `tests/test_sync_service.py` 验证 7 天时间窗切分边界、60 秒回拨重叠去重、`upsert` 幂等性、以及 `available = qty - order_lock` 落库一致性。

### S1-T6：库存 Webhook 回调入口
- **前置依赖**：`S1-T2`、`S1-T5`
- **产出文件**：
  - `app/api/webhook.py`（`POST /webhooks/jushuitan/inventory`）：
    - 鉴权策略：若配置了 `JST_WEBHOOK_TOKEN`，校验请求查询参数/Header 中的 Token（常量时间比对）；若请求携带聚水潭 `sign` 参数，复用 `signer.py` 校验签名；
    - 解析 `business_sku_syn` 推送载荷，原子更新 `inventory_cache`（重算 `available = qty - order_lock` 与 `synced_at`）；
    - 成功严格返回 `{"code": "0", "msg": "执行成功"}`；校验失败或入库异常返回非 0 响应码，触发聚水潭重试。
- **验收标准（DoD）**：
  - `tests/test_webhook.py` 覆盖正常推送入库、签名错误拒绝、Token 校验失败拒绝、异常入库返回非 0。

### S1-T7：订单只读服务（逐行库存挂标 + 供销商超时计算）
- **前置依赖**：`S1-T4`、`S1-T5`
- **产出文件**：
  - `app/schemas/order.py`（`OrderItemWithSupply`、`OrderSummary`、`OrderDetail`）
  - `app/services/order_service.py`（阶段 1 先实现只读查询与单单回源刷新）：
    - 按 `status`、`keyword`（`so_id`/`o_id`/`sku_id`）、`sku_id`、`hours`、`only_overdue`、`only_shortage` 查询；
    - 批量复用 `supply_service` 为订单每个明细行注入 `inventory_qty`、`inventory_order_lock`、`available`、`in_stock`、`low_stock`，并计算订单级 `has_out_of_stock`、`is_released`、`waiting_hours`、`is_overdue`；
    - 提供 `list_overdue_supplier_orders`（筛选 `status == "WaitOuterSent"` 且 `waiting_hours > overdue_hours`，按等待时长倒序）与 `get_order_detail(o_id / so_id)`。
- **验收标准（DoD）**：
  - 单元测试验证逐行库存挂标、`has_out_of_stock` 聚合、`WaitOuterSent` 超时排序以及与 `supply_service` 口径完全一致。

### S1-T8：远程只读 MCP Server 与 FastAPI 主入口装配
- **前置依赖**：`S1-T4`、`S1-T6`、`S1-T7`
- **产出文件**：
  - `app/mcp_server/auth.py`（Streamable HTTP ASGI 中间件，强制校验 `Authorization: Bearer <MCP_API_KEY>`，使用 `hmac.compare_digest` 常量时间比对，拒绝未携带或错误的 Key 返回 `401`）
  - `app/mcp_server/server.py`（`FastMCP` 实例，**严格且仅注册** `API_CONTRACT.md` §三定义的 6 个只读 Tool：`check_supply`、`list_out_of_stock`、`list_orders`、`get_order_detail`、`list_overdue_supplier_orders`、`list_suppliers_and_warehouses`）
  - `app/main.py`（FastAPI 应用工厂 `create_app()`、lifespan 生命周期管理、挂载 `/mcp`、注册 `/healthz` 与 `/webhooks/jushuitan/inventory`）
- **验收标准（DoD）**：
  - `tests/test_mcp_tools.py` 断言：
    1. 未携带或错误 `MCP_API_KEY` 返回 `401`；
    2. 已注册 Tool 集合**精确等于**上述 6 个只读 Tool（防误注册写操作回归测试）；
    3. 6 个 Tool 的参数边界（如 `check_supply(realtime=True)` 超过 20 个 SKU、`limit` 上限、`get_order_detail` 二选一必填）与返回结构完全符合 `API_CONTRACT.md`。

### S1-T9：开发态本地模拟数据模式与阶段 1 验收门禁
- **前置依赖**：`S1-T8`
- **产出文件**：
  - `app/dev_seed.py`（仅当 `APP_ENV=dev` 且显式调用/启用时生效，向本地 SQLite 写入逼真的店铺、仓库、物流、供销商、SKU、有货/低库存/缺货库存、待审/异常/等供销商超时/已发货订单样本，方便无凭证时直接调试 MCP 与后续安卓 App；生产环境拒绝执行）
  - 补齐阶段 1 集成测试（`GET /healthz` + MCP 端到端调用）
- **阶段 1 总体验收（PR 合并条件）**：
  - `.venv/bin/ruff check app tests` 0 警告 0 错误；
  - `.venv/bin/pytest` 全绿；
  - 可用任意 MCP 客户端（或 `curl` Streamable HTTP）携带 `MCP_API_KEY` 查通全部 6 个只读 Tool；
  - 汇总提交 PR：`feat/stage-1-foundation-mcp`。

---

## 3. 阶段 2（对应 PRD M2）：认证鉴权与 App 只读 REST API

> 目标：在不开放写操作的前提下，为安卓端提供完整的只读接口闭环，支撑 Android 端并行开发工作台、查货源与订单浏览页面。

### 任务拆解
1. **S2-T1：用户认证与 RBAC 守卫**
   - `app/schemas/auth.py`、`app/services/auth_service.py`（`pwdlib` Argon2id 哈希、`pyjwt` 签发与校验 `access_token` / `refresh_token`，区分 token `type` 防混用；启动时若 `users` 表为空则按 `BOOTSTRAP_ADMIN_*` 初始化首个管理员，且禁止在生产使用默认弱密码）
   - `app/api/deps.py`（`get_current_user`、禁用账号拦截、`require_roles("viewer" | "operator" | "admin")`）
   - `app/api/auth.py`（`/api/v1/auth/login`、`/refresh`、`/me`、`/change-password`）
2. **S2-T2：工作台概览接口**
   - `app/schemas/dashboard.py`、`app/api/dashboard.py`（`GET /api/v1/dashboard`：聚合 4 张核心计数 + `wait_confirm_with_shortage_count` + 同步时间 + Token 剩余天数与系统阈值）
3. **S2-T3：货源与库存 REST 接口**
   - `app/api/supply.py`（`GET /api/v1/supply/skus`、`GET /api/v1/supply/skus/{sku_id}` 含关联未发订单、`POST /api/v1/supply/skus/{sku_id}/refresh` 单条实时回源）
4. **S2-T4：订单只读与基础档案 REST 接口**
   - `app/api/orders.py`（只读部分：`GET /api/v1/orders`、`GET /api/v1/orders/{o_id}`、`POST /api/v1/orders/{o_id}/refresh`）
   - `app/api/archives.py`（或在 `admin.py` 分路由挂载 `/api/v1/archives/warehouses`、`/logistics`、`/suppliers`）
5. **S2-T5：阶段 2 权限与契约验收测试**
   - `tests/test_auth_rbac.py`（登录、refresh、改密、过期/伪造 JWT、`viewer` / `operator` / `admin` 越权矩阵、MCP Key 与 App JWT 互相隔离验证）
   - REST 接口字段与 `API_CONTRACT.md` 逐项比对测试

### 阶段 2 验收标准（PR 合并条件）
- Android 端可基于本阶段接口 + Dev 模拟数据跑通「登录 → 工作台 → 查货源 → 订单列表/详情」全只读链路；
- `ruff` 与 `pytest` 全绿，提 PR `feat/stage-2-auth-readonly-api`。

---

## 4. 阶段 3（对应 PRD M3）：审单推单写闭环 + 审计日志 + 管理后台

> 目标：打通授权员工在 App 内的审单推单写操作、不可篡改审计与系统运维配置接口。

### 任务拆解
1. **S3-T1：聚水潭写接口封装（严禁超时盲目重试）**
   - 在 `app/jushuitan/client.py` 明确区分 `retryable=False` 路径：写接口遇网络超时绝不自动重试，直接抛出明确错误并落审计日志；
   - 在 `app/jushuitan/gateway.py` 封装 6 个写接口：
     - 放行打标：`/open/jushuitan/order/label/upload`
     - 转异常：`/open/webapi/orderapi/questionorder/questions`
     - 改卖家备注：主调 `/open/jushuitan/order/remark/upload`（保留 `saveremark` 兼容切换位，待联调门禁确认）
     - 切仓：`/open/orders/modifywms/upload`
     - 改快递：`/open/webapi/orderapi/modifyorder/modifyorderlc`
     - 取消订单：`/open/jushuitan/orderbyoid/cancel`
2. **S3-T2：审计日志服务**
   - `app/services/audit_service.py`（统一记录 `user_id`、`username`、`action`、`target_id`、脱敏后的 `request_payload`、`result_status`：`success`/`failed`/`noop`、`error_message`；按角色控制查询范围：`operator` 仅看本人，`admin` 看全员）
3. **S3-T3：订单审单推单写业务逻辑与接口**
   - 完善 `app/services/order_service.py` 与 `app/api/orders.py`（`operator+`）：
     - `POST /api/v1/orders/{o_id}/release`：
       1. 校验状态为 `WaitConfirm`（否则 `409 INVALID_STATE`）；
       2. 若已包含放行标签，记 `noop` 审计并返回 `409 ORDER_ALREADY_RELEASED`（不重复调聚水潭）；
       3. 重新基于 `supply_service` 核验缺货：若 `has_out_of_stock == True` 且 `confirm_shortage != True`，返回 `409 SHORTAGE_CONFIRM_REQUIRED`；
       4. 若传入非空 `remark`，**先调用备注接口**；备注失败则记 `failed` 审计并立即中止，不打放行标签；
       5. 调用打标接口添加放行标签；成功后立即单单回源刷新 `order_cache` 并返回最新 `OrderDetail`。
     - `exception`、`remark`、`warehouse`、`logistics`、`cancel`：均执行前置状态校验 → 调用聚水潭 → 无论成功/失败必写 `audit_logs` → 成功后单单回源刷新缓存。
4. **S3-T4：管理员接口（系统参数 / 手动同步 / Token 续期 / 成员管理 / 审计查询）**
   - `app/schemas/admin.py`、`app/api/admin.py`：
     - `GET/PUT /api/v1/admin/settings`（更新写审计日志）
     - `POST /api/v1/admin/sync`（支持 `all`/`inventory`/`orders`/`skus`/`archives`，并支持可选历史回补参数 `backfill_days` 写审计日志）
     - `POST /api/v1/admin/jst-token/refresh`
     - `GET /api/v1/admin/audit-logs`（`operator+`，行级权限隔离）
     - `GET/POST /api/v1/admin/users`、`PATCH /api/v1/admin/users/{user_id}`（防最后一个活跃 `admin` 误禁用/降权）
5. **S3-T5：阶段 3 写操作与审计验收测试**
   - `tests/test_order_service.py`（覆盖放行幂等、缺货未确认拦截、缺货二次确认放行、备注失败中止推单、写接口超时不重试、全量成功/失败审计落库）
   - `tests/test_admin_api.py`（管理员接口权限、配置热更新生效、成员管理边界）

### 阶段 3 验收标准（PR 合并条件）
- 所有 6 个写接口均有前置状态守卫、失败/成功全量审计日志、写后单单回源刷新；
- `viewer` 调用任意写接口返回 `403 FORBIDDEN`；`operator` 查审计日志无法看到他人记录；
- `ruff` 与 `pytest` 全绿，提 PR `feat/stage-3-order-writes-admin`。

---

## 5. 真实接口联调门禁（Live Integration Gate）

> 触发时机：拿到聚水潭开放平台测试或正式凭证后执行（可穿插在阶段 1～3 之后、阶段 4 上线之前）。**严禁将任何凭证写入代码仓库**，统一通过环境变量/Secrets 注入。

| 序号 | 联调验证项（对齐 PRD §5.1） | 通过标准 | 若不通过的应对方案 |
| --- | --- | --- | --- |
| 1 | `/open/orders/single/query` 返回范围与密文字段 | 确认淘宝/拼多多/抖店/分销订单均能拉取，解析器兼容字段缺失与密文脱敏原样展示 | 补充字段兼容映射与单测回归样本 |
| 2 | `/open/jushuitan/order/label/upload` 打 `APP_PASS` 触发 ERP 自动审单 | 实测从打标到流转 `WaitOuterSent` 的耗时与幂等表现 | 在文档与 App 提示中明确预期流转延迟与刷新引导 |
| 3 | `/open/api/drp/inneropen/partner/channel/querymysupplier` 接口权限 | 确认当前应用已开通供销商查询权限及返回数据结构 | 若未开通，向聚水潭申请权限并在未开通期间友好降级告警 |
| 4 | 备注接口实测（`remark/upload` vs `saveremark`） | 确认主选接口在分销订单上的可写性与追加/覆盖行为 | 按实测结果切换或固定实现路径 |
| 5 | 库存 Webhook（`business_sku_syn`）真实回调 | 确认公网 HTTPS 回调签名格式与入库更新正常，聚水潭收到 `{"code":"0","msg":"执行成功"}` | 按真实回调请求体补齐签名/字段解析单测 |

---

## 6. 阶段 4（对应 PRD M4）：Linux 单机 Docker Compose 部署与运维交付

> 目标：在单台自有 Linux 服务器上实现一键部署、自动 HTTPS、数据持久化与可恢复备份。

### 任务拆解
1. **S4-T1：生产容器镜像与编排文件**
   - `Dockerfile`（基于 `python:3.12-slim`，多阶段构建、非 root 用户运行、启动前自动执行 `alembic upgrade head` 或提供独立入口脚本、内置 `/healthz` HEALTHCHECK）
   - `docker-compose.yml`（后端服务 + `./data:/app/data` SQLite WAL 持久化卷 + 可选 Caddy 反向代理服务配置自动 HTTPS，注释说明切换外部 PostgreSQL 的方式）
   - `deploy/Caddyfile.example`（转发 `/api/`、`/mcp`、`/webhooks/jushuitan/`、`/healthz`，确保 `/mcp` Streamable HTTP 不被代理缓冲截断）
2. **S4-T2：运维、安全与备份手册**
   - `docs/DEPLOYMENT.md`：
     - 服务器首次初始化步骤（环境变量安全生成：`JWT_SECRET_KEY`、`MCP_API_KEY`、`JST_WEBHOOK_TOKEN`）；
     - SQLite WAL 在线热备份脚本示例（使用 `sqlite3 ... ".backup ..."` 定时备份，避免直接 `cp` 损坏 WAL）；
     - 聚水潭 Token 过期应急续期与重置流程；
     - 历史全量回补操作说明与常见故障排查（限流、Webhook 回调失败、时区偏移）。
3. **S4-T3：端到端容器冒烟验证**
   - 在容器内构建并启动服务，验证 Alembic 迁移、`/healthz`、登录鉴权与 `/mcp` 鉴权均正常；
   - 提 PR `feat/stage-4-docker-ops`。

---

## 7. 全局质量门禁与工程纪律

1. **代码检查（每个 Task / PR 必跑）**：
   ```bash
   .venv/bin/ruff check app tests
   .venv/bin/pytest
   ```
2. **契约一致性**：任何 REST 字段、错误码或 MCP Tool 签名变更，必须**先同步更新 `docs/API_CONTRACT.md`**，再修改代码，确保与安卓端仓库契约一致。
3. **只读隔离红线**：`app/mcp_server/` 绝不导入或调用任何写操作方法，并通过单元测试锁死注册 Tool 清单。
4. **密钥安全红线**：`.env`、真实 Token/Secret 永不入库、永不写入日志、永不写入 `.agents/environment.json`。
