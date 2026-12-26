# AGENTS.md — jushuitan-assistant-backend

在修改或新增任何代码前，请先阅读：
- `docs/PRD.md` — 产品范围、权限矩阵与里程碑
- `docs/ARCHITECTURE.md` — 分层架构、数据表与同步/限流策略
- `docs/API_CONTRACT.md` — REST API 与只读 MCP 唯一契约
- `docs/JUSHUITAN_OPEN_API.md` — 聚水潭开放平台签名与接口速查

## 强约束规则

1. **单一业务口径**：
   - 货源判定严格为 `available = qty - order_lock`，`available > 0` 即为有货；不区分分仓、不计虚拟库存、不计采购在途。
   - 逻辑集中在 `app/services/supply_service.py`，REST API、订单挂标与 MCP 全部复用。
2. **MCP 严格只读**：
   - `/mcp` 仅暴露 `docs/API_CONTRACT.md` 定义的 6 个只读 Tool，禁止注册任何写操作 Tool。
   - MCP 使用独立 `MCP_API_KEY` 鉴权，与 App 用户 JWT 隔离。
3. **聚水潭网关规范**：
   - 签名算法为 `md5(app_secret + sorted_kv_utf8)`（32 位小写，头部拼接 `app_secret`，`biz` 保持完整 JSON 字符串，签名时不对中文做 URL 编码）。
   - 写接口超时时禁止盲目自动重试；所有订单写操作（无论成功或失败）必须写入 `audit_logs`。
4. **严格契约与可读性**：
   - 不添加未确认的兜底默认值、静默忽略或伪造库存数据；外部错误明确记录日志并返回 `API_CONTRACT.md` 规定的错误结构。
   - 保持主流程线性可读、控制流浅层嵌套；ORM 模型、Pydantic Schema 与业务逻辑分文件存放。
5. **密钥安全**：
   - 严禁将 `.env`、`JST_APP_SECRET`、`JST_ACCESS_TOKEN`、`JWT_SECRET_KEY`、`MCP_API_KEY` 写入代码、`.agents/environment.json` 或 `env-setup.sh`。云端开发请使用 Antigravity 项目环境变量 / Secrets 注入。

## 常用验证命令

```bash
.venv/bin/ruff check app tests
.venv/bin/pytest
```
