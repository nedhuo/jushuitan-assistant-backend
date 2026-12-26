# 极空间 NAS（ZSpace）Docker 部署指南

本文档针对**极空间 NAS Docker** 与目标域名 **`jsterp.ggbangs.com`** 编写，采用 GitHub Actions 自动构建的多架构镜像（同时支持 Intel `amd64` 如 Z4Pro/Z4S/Q4，以及 ARM `arm64` 如 Z2Pro/Q2C）。

---

## 1. 确认 GHCR 镜像已构建且可拉取

本仓库已配置 `.github/workflows/docker.yml`，每次推送到 `main` 会自动构建并发布多架构镜像：

```text
ghcr.io/nedhuo/jushuitan-assistant-backend:latest
```

> **重要提示（首次必看）**：GitHub 个人账号新建的 GHCR 镜像包默认可能是 **Private（私有）**。
> - **方案 A（推荐，最省事）**：打开 GitHub → `nedhuo` 个人主页 → **Packages** → 点击 `jushuitan-assistant-backend` → **Package settings** → **Change visibility** 改为 **Public**（镜像内不含任何密钥，安全可公开），极空间即可直接免密拉取。
> - **方案 B（保持私有）**：在 GitHub 生成带 `read:packages` 权限的 PAT，在极空间 Docker → **仓库设置** 中添加 `ghcr.io` 登录凭据。

---

## 2. 在极空间准备目录与 `.env` 文件

1. 在极空间文件管理中新建目录：
   ```text
   /Docker/jushuitan-assistant/
   ├── data/                  # 持久化 SQLite WAL 数据库（必建）
   ├── .env                   # 环境变量与密钥（参考仓库 .env.example）
   ├── docker-compose.yml     # 复制仓库 deploy/docker-compose.zspace.yml
   └── Caddyfile.zspace       # 若启用内置 Caddy HTTPS 时需要
   ```
2. 创建 `.env`（复制根目录 `.env.example` 内容并修改以下必填项，**切勿使用默认弱密钥**）：
   ```env
   APP_ENV=prod
   APP_HOST=0.0.0.0
   APP_PORT=8000
   DATABASE_URL=sqlite:///./data/jushuitan_assistant.db

   # 强烈建议使用随机 64 位十六进制字符串（可用 `openssl rand -hex 32` 生成）
   JWT_SECRET_KEY=<替换为随机高强度密钥>
   MCP_API_KEY=<替换为独立的只读MCP密钥>
   JST_WEBHOOK_TOKEN=<替换为随机Webhook校验Token>

   # 初始管理员账号（APP_ENV=prod 下若仍为 change-me-admin-password 会拒绝启动！）
   BOOTSTRAP_ADMIN_USERNAME=admin
   BOOTSTRAP_ADMIN_PASSWORD=<替换为12位以上强密码>

   # 聚水潭开放平台凭证（正式环境用 openapi.jushuitan.com，测试用 dev-api.jushuitan.com）
   JST_BASE_URL=https://openapi.jushuitan.com
   JST_APP_KEY=<你的app_key>
   JST_APP_SECRET=<你的app_secret>
   JST_ACCESS_TOKEN=<你的access_token>
   JST_REFRESH_TOKEN=<你的refresh_token>
   JST_RATE_LIMIT_QPS=4

   DEFAULT_RELEASE_LABEL=APP_PASS
   DEFAULT_LOW_STOCK_THRESHOLD=5
   DEFAULT_SUPPLIER_OVERDUE_HOURS=24
   ```

> **若尚未拿到聚水潭凭证、想先在极空间跑通联调与 MCP 演示**：可暂时将 `APP_ENV=dev` 且 `DEV_MOCK_MODE=true` 启动（仅用于测试演示，正式上线前务必切回 `APP_ENV=prod` 与 `DEV_MOCK_MODE=false` 并清理 `data/`）。

---

## 3. 在极空间 Docker Compose 中部署

打开极空间客户端 → **Docker** → **Compose** → **新建项目**：
- 项目路径选择 `/Docker/jushuitan-assistant`
- 导入 [deploy/docker-compose.zspace.yml](../deploy/docker-compose.zspace.yml)

根据你家里宽带的端口情况选择对应方式：

### 方式一：路由器可映射 80 / 443 端口（内置 Caddy 自动 HTTPS）
1. 确保 `jsterp.ggbangs.com` 的 DDNS 已解析到你的公网 IP；
2. 路由器将外网 `80`、`443` 端口转发到极空间 NAS；
3. 在极空间 Compose 中启用 `caddy` 服务（或直接去掉 `docker-compose.zspace.yml` 中 `caddy` 下的 `profiles: [https]` 两行），放入 [deploy/Caddyfile.zspace](../deploy/Caddyfile.zspace)；
4. 启动 Compose，Caddy 会自动为 `jsterp.ggbangs.com` 申请并续期 Let's Encrypt HTTPS 证书。

### 方式二：家宽 80 / 443 被运营商封锁（配合 Lucky 或极空间自带反向代理）
国内家庭宽带常见封锁 80/443，此时只需启动 `backend` 容器（映射极空间 `8000` 端口）：
1. 在极空间 Compose 直接启动 `backend`（`caddy` 因配置了 `profiles: [https]` 默认不会启动）；
2. 在 **Lucky**（推荐，支持阿里云/腾讯云/Cloudflare DNS-01 自动申请 `jsterp.ggbangs.com` 证书）或 **极空间反向代理** 中新建规则：
   - **前端域名**：`jsterp.ggbangs.com`（监听自定义公网 HTTPS 端口，如 `8443` 或路由器映射端口）
   - **后端目标**：`http://<极空间局域网IP>:8000`
   - **关键配置（针对 `/mcp`）**：务必在反向代理高级选项中**关闭响应缓冲**（Nginx 为 `proxy_buffering off;`，Lucky 中开启支持流式/关闭缓冲），避免 AI 客户端调用 `/mcp` Streamable HTTP 时超时。

---

## 4. 部署后冒烟验证

将命令中的 URL 替换为实际地址（如带非标端口则加上 `:端口`）：

```bash
# 1. 健康检查（预期返回 status=ok, database=ok）
curl -sS https://jsterp.ggbangs.com/healthz

# 2. 登录换取 JWT
curl -sS -X POST https://jsterp.ggbangs.com/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<你的管理员密码>"}'

# 3. 校验只读 MCP 鉴权（不带 Key 应返回 401）
curl -i -sS -X POST https://jsterp.ggbangs.com/mcp/ \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# 4. 校验只读 MCP（携带 MCP_API_KEY 应返回 200 及 6 个只读 Tool）
curl -sS -X POST https://jsterp.ggbangs.com/mcp/ \
  -H 'Authorization: Bearer <你的MCP_API_KEY>' \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

- **聚水潭库存 Webhook 回调地址**：
  `https://jsterp.ggbangs.com/webhooks/jushuitan/inventory?token=<你的JST_WEBHOOK_TOKEN>`
- **AI 工具（Cursor / Claude / Dify）只读 MCP 地址**：
  `https://jsterp.ggbangs.com/mcp/`，Header 填 `Authorization: Bearer <你的MCP_API_KEY>`

---

## 5. 日常升级与备份

- **一键升级版本**：当仓库 `main` 有新提交且 GitHub Actions 构建完最新镜像后，在极空间 Docker → Compose 中点击 **更新 / 重新拉取镜像并重建** 即可，容器启动时会自动执行 `alembic upgrade head` 迁移数据库。
- **SQLite WAL 安全热备**：严禁在容器运行时直接复制 `data/jushuitan_assistant.db` 文件。可在容器终端内执行内置热备脚本：
  ```bash
  docker exec jushuitan-assistant-backend /app/deploy/backup_sqlite.sh /app/data/jushuitan_assistant.db /app/data/backups
  ```
