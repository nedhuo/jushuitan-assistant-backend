# 云端开发接入指南（Antigravity Remote Agent）

本仓库已内置 Antigravity 云端环境配置（`.agents/environment.json`）与仓库级约束（`AGENTS.md`）。

## 1. 在 Antigravity 创建云端项目

1. 打开 Antigravity（桌面 App 或网页版 [antigravity.google.com](https://antigravity.google.com)）。
2. 在左侧 **Projects** 点击新建项目，选择 **Cloud / Remote** 并连接 GitHub。
3. 勾选 `nedhuohuo/jushuitan-assistant-backend`（可同时勾选 `nedhuohuo/jushuitan-assistant-android` 放在同一个云端项目里协同开发）。
4. 进入新会话后，容器启动时会自动按 `.agents/environment.json` 安装 Python 依赖；如需进一步自定义环境（如安装额外系统工具），可在对话中运行 `/env-setup`。

## 2. 安全配置凭证（重要）

- **切勿**把 `JST_APP_KEY`、`JST_APP_SECRET`、`JST_ACCESS_TOKEN`、`JWT_SECRET_KEY` 或 `MCP_API_KEY` 写进代码、`.agents/environment.json` 或 `env-setup.sh`。
- 如需在云端进行真实接口测试，请通过 Antigravity Project Settings 中的 **Environment Variables / Secrets** 注入（环境变量名见根目录 `.env.example`）。
- 未拿到聚水潭开放平台正式凭证前，可直接使用本地 Mock + `pytest` 完成 M1 全部开发与验收。

## 3. 推荐的云端开发指令

在新云端会话中可直接输入：

> 请阅读 `AGENTS.md`、`docs/PRD.md`、`docs/ARCHITECTURE.md` 和 `docs/API_CONTRACT.md`，按 M1 里程碑实现后端基础框架、聚水潭签名客户端、Token 自动续期、SQLite 镜像同步、6 个只读 MCP Tools 及完整单元测试，并确保 `ruff check` 与 `pytest` 全部通过。
