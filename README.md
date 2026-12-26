# jushuitan-assistant-backend

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

开源通用的**聚水潭 ERP 助手**后端服务：提供开箱即用的开放平台网关、本地库存与订单镜像缓存、移动端 REST API 以及**远程只读 MCP Server**（无任何私有企业硬编码，全部业务参数可动态配置；v1.0 优先完善分销与轻量审单推单闭环，后续按需扩展分仓、采购与仓配等通用 ERP 能力）。

- 配套安卓客户端仓库：[nedhuo/jushuitan-assistant-android](https://github.com/nedhuo/jushuitan-assistant-android)

## 核心能力

- **聚水潭开放平台网关**：统一封装 MD5 签名、4 req/s 令牌桶限流、超时重试及 `access_token` 30 天自动续期。
- **低延迟货源镜像**：基于汇总可用库存公式 `available = qty - order_lock`（`> 0` 即为有货），结合 Webhook 推送与定时增量同步维护本地缓存。
- **分销审单推单协同**：配合聚水潭 ERP 自动审单规则，支持通过打放行标签、转异常、写备注、切换供销仓、修改快递与取消订单完成移动端推单闭环，并记录全量审计日志。
- **远程只读 MCP Server**：挂载在 `/mcp`（Streamable HTTP + Bearer Key），为 AI Agent 提供 6 个严格只读的货源、缺货、待审单及供销商超时追踪工具。
- **轻量 RBAC**：内置 `viewer` / `operator` / `admin` 三级权限控制。

## 技术栈

- Python 3.12 · FastAPI · FastMCP · SQLAlchemy 2.0 · Alembic · httpx · APScheduler
- SQLite（WAL 模式，默认零依赖启动）/ PostgreSQL（可选）
- Docker / Docker Compose

## 项目文档

- [需求文档 (PRD)](./docs/PRD.md)
- [后端架构与数据设计 (ARCHITECTURE)](./docs/ARCHITECTURE.md)
- [REST API 与 MCP 接口契约 (API_CONTRACT)](./docs/API_CONTRACT.md)
- [聚水潭开放平台接口速查 (JUSHUITAN_OPEN_API)](./docs/JUSHUITAN_OPEN_API.md)
- [后端项目开发计划 (DEV_PLAN)](./docs/DEV_PLAN.md)
- [生产部署与运维手册 (DEPLOYMENT)](./docs/DEPLOYMENT.md)
- [极空间 NAS Docker 部署指南 (DEPLOY_ZSPACE)](./docs/DEPLOY_ZSPACE.md)

## 当前状态

后端阶段 1～4（基础底座、聚水潭网关、同步引擎、库存 Webhook、只读 MCP、JWT/RBAC、审单推单写闭环与审计、管理后台、Docker Compose 部署与运维文档）以及阶段 5 真实接口联调自检工具（`python -m app.live_verify`）已全部实现并通过测试；待聚水潭正式/测试凭证到位后即可执行实机联调上线。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
