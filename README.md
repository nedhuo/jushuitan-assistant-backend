# jushuitan-assistant-backend

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

聚水潭分销助手后端服务：面向**聚水潭 ERP 分销端**的轻量级自研开放平台网关、本地库存与订单镜像缓存、安卓客户端 REST API 以及**远程只读 MCP Server**。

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

## 当前状态

目前处于**需求与架构设计定稿阶段**，下一步将按 [PRD](./docs/PRD.md) 中的 M1 里程碑搭建后端核心代码与单元测试。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
