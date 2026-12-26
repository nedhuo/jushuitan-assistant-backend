# REST API 与 MCP 接口契约（API_CONTRACT）

> 本文档是 `jushuitan-assistant-backend` 与 `jushuitan-assistant-android` 之间的**唯一接口契约**。所有字段名、枚举值、错误码与分页格式严格以本文档为准。

---

## 一、通用约定

- **Base Path**：`/api/v1`
- **编码与格式**：`Content-Type: application/json; charset=utf-8`，时间字段统一 ISO 8601（带时区偏移，如 `2026-12-26T19:30:00+08:00`）。
- **鉴权头**：除 `/api/v1/auth/login`、`/api/v1/auth/refresh`、`/healthz` 外，所有 App 接口均需携带：
  ```http
  Authorization: Bearer <access_token>
  ```
- **统一错误响应体**（HTTP 4xx / 5xx）：
  ```json
  {
    "code": "ORDER_ALREADY_RELEASED",
    "message": "该订单已打上放行标签，无需重复操作",
    "detail": null
  }
  ```
- **常用错误码**：
  - `UNAUTHORIZED` (401)：未登录或 Token 失效
  - `FORBIDDEN` (403)：当前角色无操作权限
  - `NOT_FOUND` (404)：订单或 SKU 不存在
  - `INVALID_STATE` (409)：当前订单状态不允许执行该操作
  - `ORDER_ALREADY_RELEASED` (409)：已含放行标签（幂等提示）
  - `SHORTAGE_CONFIRM_REQUIRED` (409)：订单含缺货 SKU，放行推单需显式传 `confirm_shortage: true`
  - `JST_API_ERROR` (502)：聚水潭开放平台返回业务错误（`message` 透传聚水潭原始原因）
  - `JST_RATE_LIMITED` (429)：触发聚水潭限流保护
- **通用分页结构**：
  ```json
  {
    "items": [],
    "page": 1,
    "page_size": 20,
    "total": 128,
    "has_more": true
  }
  ```

---

## 二、Android App REST API

### 1. 健康检查与认证 (`/api/v1/auth`)

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 公开 | 服务健康检查（返回数据库连通性与服务状态） |
| `POST` | `/api/v1/auth/login` | 公开 | 账号密码登录，返回 `access_token`、`refresh_token`、`user` |
| `POST` | `/api/v1/auth/refresh` | 公开 | 使用 `refresh_token` 换取新 `access_token` |
| `GET` | `/api/v1/auth/me` | 已登录 | 获取当前用户信息与角色 |
| `POST` | `/api/v1/auth/change-password` | 已登录 | 修改本人密码（需校验旧密码） |

`POST /api/v1/auth/login` 响应示例：
```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "user": {
    "id": 1,
    "username": "admin",
    "role": "admin"
  }
}
```

### 2. 工作台概览 (`/api/v1/dashboard`)

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/dashboard` | `viewer+` | 返回 4 个核心统计数、最后同步时间、聚水潭 Token 状态 |

响应示例：
```json
{
  "wait_confirm_count": 12,
  "question_count": 3,
  "overdue_supplier_count": 2,
  "out_of_stock_sku_count": 18,
  "wait_confirm_with_shortage_count": 4,
  "inventory_synced_at": "2026-12-26T19:28:00+08:00",
  "order_synced_at": "2026-12-26T19:29:00+08:00",
  "jst_token_expires_at": "2027-01-20T10:00:00+08:00",
  "jst_token_remaining_days": 24,
  "release_label": "APP_PASS",
  "supplier_overdue_hours": 24
}
```

### 3. 货源与库存查询 (`/api/v1/supply`)

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/supply/skus` | `viewer+` | 分页查询货源：`keyword`（搜 `sku_id`/`i_id`/`name`/`barcode`）、`stock_status`（`all`/`in_stock`/`low_stock`/`out_of_stock`）、`page`、`page_size` |
| `GET` | `/api/v1/supply/skus/{sku_id}` | `viewer+` | SKU 详情（含库存明细 + 关联未发订单列表） |
| `POST` | `/api/v1/supply/skus/{sku_id}/refresh` | `viewer+` | 实时直查聚水潭 `/open/inventory/query` 校准单条 SKU 库存并写回镜像 |

`SupplySkuItem` 对象结构：
```json
{
  "sku_id": "SKU-1001-BLK-L",
  "i_id": "STYLE-1001",
  "name": "纯棉重磅短袖",
  "properties_value": "黑色;L",
  "barcode": "6901234567890",
  "enabled": true,
  "pic_url": null,
  "qty": 20,
  "order_lock": 3,
  "available": 17,
  "in_stock": true,
  "low_stock": false,
  "synced_at": "2026-12-26T19:28:00+08:00"
}
```

### 4. 订单查询与分销审单推单 (`/api/v1/orders`)

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/orders` | `viewer+` | 分页查询订单：`status`（`WaitConfirm`/`Question`/`WaitOuterSent`/`Sent`）、`keyword`（搜 `so_id`/`o_id`/`sku_id`）、`only_overdue` (`bool`)、`only_shortage` (`bool`)、`page`、`page_size` |
| `GET` | `/api/v1/orders/{o_id}` | `viewer+` | 查询单笔订单详情（含逐行 SKU 实时货源核验状态） |
| `POST` | `/api/v1/orders/{o_id}/refresh` | `viewer+` | 实时回源聚水潭刷新单笔订单最新状态 |
| `POST` | `/api/v1/orders/{o_id}/release` | `operator+` | **审核放行推单**：Body `{"remark": null, "confirm_shortage": false}`；含缺货 SKU 时必须 `confirm_shortage=true` 否则返回 `409 SHORTAGE_CONFIRM_REQUIRED`；若带 `remark`，先写备注成功再打放行标签（备注失败则中止推单） |
| `POST` | `/api/v1/orders/{o_id}/exception` | `operator+` | **转异常拦截**：Body `{"reason": "缺货暂缓"}` |
| `POST` | `/api/v1/orders/{o_id}/remark` | `operator+` | **修改卖家备注**：Body `{"remark": "..."}` |
| `POST` | `/api/v1/orders/{o_id}/warehouse` | `operator+` | **切换发货仓/供销仓**：Body `{"wms_co_id": 10023}` |
| `POST` | `/api/v1/orders/{o_id}/logistics` | `operator+` | **修改快递公司**：Body `{"lc_id": "SF"}` |
| `POST` | `/api/v1/orders/{o_id}/cancel` | `operator+` | **取消订单**：Body `{"reason": "客户申请取消"}` |

`OrderSummary` / `OrderDetail` 核心结构：
```json
{
  "o_id": 987654321,
  "so_id": "202612260001999",
  "shop_id": 101,
  "shop_name": "官方旗舰店",
  "order_type": "分销Plus",
  "order_from": "drp-d",
  "status": "WaitConfirm",
  "pay_date": "2026-12-26T15:10:00+08:00",
  "waiting_hours": 4.3,
  "is_overdue": false,
  "labels": [],
  "is_released": false,
  "has_out_of_stock": false,
  "buyer_message": "麻烦尽快发",
  "remark": "",
  "wms_co_id": 10023,
  "lc_id": "YTO",
  "logistics_company": "圆通速递",
  "l_id": null,
  "items": [
    {
      "sku_id": "SKU-1001-BLK-L",
      "name": "纯棉重磅短袖",
      "properties_value": "黑色;L",
      "qty": 2,
      "inventory_qty": 20,
      "inventory_order_lock": 3,
      "available": 17,
      "in_stock": true,
      "low_stock": false
    }
  ],
  "synced_at": "2026-12-26T19:29:00+08:00"
}
```

### 5. 基础档案与管理接口 (`/api/v1/archives`, `/api/v1/admin`)

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/archives/warehouses` | `viewer+` | 获取仓库/分仓列表（切仓下拉使用） |
| `GET` | `/api/v1/archives/logistics` | `viewer+` | 获取物流公司列表（改快递下拉使用） |
| `GET` | `/api/v1/archives/suppliers` | `viewer+` | 获取上游供销商列表 |
| `GET` | `/api/v1/admin/settings` | `admin` | 获取系统配置（`release_label`、`low_stock_threshold`、`supplier_overdue_hours`） |
| `PUT` | `/api/v1/admin/settings` | `admin` | 更新系统配置（写审计日志） |
| `POST` | `/api/v1/admin/sync` | `admin` | 手动触发同步：Body `{"scope": "all" \| "inventory" \| "orders" \| "skus" \| "archives"}` |
| `POST` | `/api/v1/admin/jst-token/refresh` | `admin` | 手动触发聚水潭 Token 续期 |
| `GET` | `/api/v1/admin/audit-logs` | `operator+` | 查询操作审计日志（`operator` 仅看本人，`admin` 看全员） |
| `GET` | `/api/v1/admin/users` | `admin` | 成员列表 |
| `POST` | `/api/v1/admin/users` | `admin` | 创建内部成员（用户名、初始密码、角色） |
| `PATCH` | `/api/v1/admin/users/{user_id}` | `admin` | 修改角色或启用/禁用成员 |

---

## 三、远程只读 MCP 契约 (`/mcp`)

- **协议**：MCP Streamable HTTP
- **鉴权**：HTTP Header `Authorization: Bearer <MCP_API_KEY>`
- **写操作**：**无**（严格只读）

### 6 个标准 Tool 定义

1. **`check_supply`**
   - 参数：`sku_ids: list[str] | None`、`keyword: str | None`、`realtime: bool = False`（`realtime=True` 仅允许指定 `sku_ids` 且数量 `<= 20`）
   - 返回：`{ "items": [SupplySkuItem], "checked_at": "..." }`
2. **`list_out_of_stock`**
   - 参数：`mode: Literal["out_of_stock", "low_stock"] = "out_of_stock"`、`limit: int = 50`（上限 200）
   - 返回：`{ "mode": "...", "total": 18, "items": [SupplySkuItem] }`
3. **`list_orders`**
   - 参数：`status: Literal["WaitConfirm", "Question", "WaitOuterSent", "Sent"] | None`、`sku_id: str | None`、`hours: int | None`、`limit: int = 30`（上限 100）
   - 返回：`{ "total": 12, "items": [OrderSummary] }`
4. **`get_order_detail`**
   - 参数：`o_id: int | None`、`so_id: str | None`（二选一必填）
   - 返回：`OrderDetail`
5. **`list_overdue_supplier_orders`**
   - 参数：`overdue_hours: int | None`（省略则取系统配置默认值）、`limit: int = 50`
   - 返回：`{ "overdue_hours": 24, "total": 2, "items": [OrderSummary] }`
6. **`list_suppliers_and_warehouses`**
   - 参数：无
   - 返回：`{ "suppliers": [...], "warehouses": [...], "synced_at": "..." }`
