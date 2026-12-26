# 聚水潭分销助手后端 — 生产部署与运维手册（DEPLOYMENT）

本文档面向单台 Linux 服务器 + Docker Compose 生产部署场景，涵盖环境初始化、安全密钥配置、自动 HTTPS（Caddy / Nginx）、上线前真实接口联调门禁、SQLite WAL 热备份与恢复、平滑切换 PostgreSQL 及日常故障排查。

- **关联文档**：[PRD](./PRD.md) · [ARCHITECTURE](./ARCHITECTURE.md) · [API_CONTRACT](./API_CONTRACT.md) · [JUSHUITAN_OPEN_API](./JUSHUITAN_OPEN_API.md)

---

## 目录

1. [部署前提与目录准备](#1-部署前提与目录准备)
2. [首次初始化与安全密钥生成](#2-首次初始化与安全密钥生成)
3. [启动服务与自动 HTTPS](#3-启动服务与自动-https)
4. [上线前真实接口联调检查](#4-上线前真实接口联调检查)
5. [SQLite WAL 在线热备份与恢复](#5-sqlite-wal-在线热备份与恢复)
6. [平滑切换 PostgreSQL 指南](#6-平滑切换-postgresql-指南)
7. [日常运维与故障排查](#7-日常运维与故障排查)

---

## 1. 部署前提与目录准备

### 1.1 服务器与基础软件要求

- **操作系统**：推荐 64 位 Linux（Ubuntu 22.04 / 24.04 LTS 或 Debian 12），起步配置 2 vCPU / 2 GB 内存 / 20 GB 磁盘即可满足中小团队单机运行。
- **时钟同步（必须）**：聚水潭开放平台强制校验请求 `timestamp`（允许误差 `<= 10` 分钟）。请确认宿主机已启用 NTP 自动对时：
  ```bash
  timedatectl status
  # 确认 System clock synchronized: yes 且 NTP service: active
  ```
- **Docker 与 Docker Compose v2**：
  ```bash
  docker --version          # 建议 >= 24.0
  docker compose version    # 建议 >= v2.20
  ```
- **域名与端口**：
  - 准备一个已解析到本服务器公网 IP 的域名（DNS `A` / `AAAA` 记录，例如 `erp-assistant.example.com`），用于 Caddy / Nginx 自动签发 Let's Encrypt HTTPS 证书，以及可选接收聚水潭库存 Webhook 推送；
  - 放行入站 TCP `80`（ACME HTTP-01 验证与自动跳转 HTTPS）和 `443`（HTTPS）；
  - `docker-compose.yml` 默认将后端 `8000` 端口仅绑定在 `127.0.0.1:8000:8000`，**请勿将 8000 端口直接暴露到公网**，所有外部流量统一经 HTTPS 反向代理转发。
  - 若暂不接入公网域名/Webhook（纯内网使用），后端仅凭内置定时轮询（库存每 3 分钟、订单每 2 分钟、SKU 每 10 分钟、基础档案每 6 小时）亦可完整运行。

### 1.2 宿主机目录与权限准备

```bash
# 1. 拉取后端仓库到规范目录
sudo mkdir -p /opt/jushuitan-assistant-backend
sudo chown "$USER":"$USER" /opt/jushuitan-assistant-backend
git clone https://github.com/nedhuo/jushuitan-assistant-backend.git /opt/jushuitan-assistant-backend
cd /opt/jushuitan-assistant-backend

# 2. 创建 SQLite 持久化数据目录与备份目录
mkdir -p data/backups

# 3. 容器内默认以非 root 用户 appuser (UID=1000, GID=1000) 运行
#    若当前宿主机用户 UID 不是 1000，请显式授权，避免 SQLite 无法写入
sudo chown -R 1000:1000 data
```

---

## 2. 首次初始化与安全密钥生成

### 2.1 复制环境变量模板

```bash
cp .env.example .env
chmod 600 .env
```

> **安全红线**：`.env` 包含全部生产密钥与聚水潭凭证，已在 `.gitignore` 中忽略，**严禁提交到任何 Git 仓库**，也严禁写入代码、日志或 `.agents/environment.json`。

### 2.2 生成高强度随机密钥与管理员强密码

使用 `openssl` 为以下密钥分别生成独立随机值（切勿复用同一密钥）：

```bash
echo "JWT_SECRET_KEY=$(openssl rand -hex 32)"
echo "MCP_API_KEY=$(openssl rand -hex 32)"
echo "JST_WEBHOOK_TOKEN=$(openssl rand -hex 32)"
echo "BOOTSTRAP_ADMIN_PASSWORD=$(openssl rand -base64 24)"
```

将生成结果写入 `.env` 并注意以下强制安全约束：

- **`APP_ENV=prod` 弱密码启动拦截**：后端在启动阶段检查 `users` 表；当 `users` 表为空需要初始化首个管理员时，若 `APP_ENV=prod` 且 `BOOTSTRAP_ADMIN_PASSWORD` 为空或仍为默认值 `change-me-admin-password`，程序会直接抛出 `ValueError("Refusing to bootstrap admin with weak default password in prod")` 并**拒绝启动**。
- **鉴权完全隔离**：`JWT_SECRET_KEY` 仅用于签发 App 用户登录态，`MCP_API_KEY` 仅用于 `/mcp` 只读接口鉴权，两者在代码层严格隔离，不可混用。
- **首次登录后建议**：完成首次管理员登录后，建议调用 `POST /api/v1/auth/change-password` 修改管理员密码，并妥善保管初始密码。

### 2.3 生产 `.env` 核心配置说明

编辑 `.env`，确认以下关键配置项：

| 配置项 | 生产推荐值 / 说明 |
| --- | --- |
| `APP_ENV` | 必须设为 `prod`（禁用任何开发态种子数据逻辑，启用弱密码拦截） |
| `DATABASE_URL` | 默认 `sqlite:///./data/jushuitan_assistant.db`（WAL 模式；切换 PG 见第 6 节） |
| `JWT_SECRET_KEY` | 由 `openssl rand -hex 32` 生成，严禁留用默认值 |
| `JWT_ACCESS_EXPIRE_MINUTES` | 默认 `120`（2 小时） |
| `JWT_REFRESH_EXPIRE_DAYS` | 默认 `14`（14 天） |
| `MCP_API_KEY` | 由 `openssl rand -hex 32` 生成，分发给受信任的 AI 客户端（严格只读） |
| `BOOTSTRAP_ADMIN_USERNAME` | 初始管理员用户名（默认 `admin`，仅空库首次启动生效） |
| `BOOTSTRAP_ADMIN_PASSWORD` | 强密码（`APP_ENV=prod` 下默认值会被拒绝启动） |
| `JST_BASE_URL` | 正式环境 `https://openapi.jushuitan.com`；沙箱测试环境 `https://dev-api.jushuitan.com` |
| `JST_APP_KEY` | 聚水潭开放平台自研应用 `app_key` |
| `JST_APP_SECRET` | 聚水潭开放平台自研应用 `app_secret`（用于 MD5 签名与 Webhook 验签） |
| `JST_ACCESS_TOKEN` | 聚水潭初始 `access_token`（仅当 `jst_token_state` 表为空时自动引导落库） |
| `JST_REFRESH_TOKEN` | 聚水潭初始 `refresh_token`（用于 30 天有效期自动续期） |
| `JST_RATE_LIMIT_QPS` | 默认 `4`（低于聚水潭常见 `5 QPS` 上限，如共享 `app_key` 可下调至 `2`–`3`） |
| `JST_WEBHOOK_TOKEN` | 可选；由 `openssl rand -hex 32` 生成，配置后 Webhook 请求需携带 `?token=<值>` 或 Header `X-Webhook-Token` |
| `DEFAULT_RELEASE_LABEL` | 放行标签名，默认 `APP_PASS`（须与 ERP 自动审单规则保持一致；可在运行时通过管理接口动态修改） |
| `DEFAULT_LOW_STOCK_THRESHOLD` | 低库存提醒阈值，默认 `5` |
| `DEFAULT_SUPPLIER_OVERDUE_HOURS` | 供销商超时提醒小时数，默认 `24` |
| `SYNC_INITIAL_ORDER_DAYS` | 首次空库自动回溯订单天数，默认 `14`（按 `<= 7` 天窗口自动分片） |
| `SYNC_INITIAL_SKU_DAYS` | 首次空库自动回溯 SKU 与库存天数，默认 `30` |
| `DEV_MOCK_MODE` | 生产必须为 `false` |
| `SCHEDULER_ENABLED` | 单实例部署必须为 `true`（多副本场景见第 6 节） |

### 2.4 聚水潭 ERP 后台前置一次性配置

上线前请在聚水潭 ERP 与开放平台后台完成以下确认（详见 [PRD §3.2](./PRD.md)）：

1. **自动审单策略**：在 ERP 自动审单规则中配置新订单默认停留在 `WaitConfirm`（已付款待审核）；新增放行规则——当订单包含放行标签（默认 `APP_PASS`）且非异常订单时，自动审核通过并按供销关系推送给上游供销商，订单状态流转为 `WaitOuterSent`。
2. **（可选）库存推送 Webhook**：若已配置公网 HTTPS 域名，在聚水潭开放平台订阅 `business_sku_syn` 库存同步推送，回调地址填写：
   ```text
   https://erp-assistant.example.com/webhooks/jushuitan/inventory?token=<你的 JST_WEBHOOK_TOKEN>
   ```
   （若未配置 `JST_WEBHOOK_TOKEN`，则直接填写 `https://erp-assistant.example.com/webhooks/jushuitan/inventory`，后端会在载荷包含 `sign` 时自动使用 `JST_APP_SECRET` 验签。）

---

## 3. 启动服务与自动 HTTPS

### 3.1 启动后端容器（自动执行数据库迁移）

容器入口脚本 `deploy/entrypoint.sh` 会在启动 `uvicorn` 前**自动执行 `alembic upgrade head`** 完成建表与增量迁移。

如果宿主机已有外部反代或仅在内网运行，直接启动后端服务：

```bash
docker compose up -d --build
```

检查容器健康状态与启动日志：

```bash
docker compose ps
docker compose logs -f --tail=100 backend
```

确认输出中出现 `alembic upgrade head` 完成、管理员初始化成功（首次启动）、`Background scheduler started`，并验证本机健康检查：

```bash
curl -sS http://127.0.0.1:8000/healthz
# 预期返回：
# {"status":"ok","database":"ok","app_env":"prod","timestamp":"2026-12-26T20:00:00+08:00"}
```

### 3.2 使用 Caddy 启用自动 HTTPS（推荐）

`docker-compose.yml` 已内置 `caddy` 服务（`profiles: ["https"]`），启动后可自动向 Let's Encrypt 申请并续期 TLS 证书。

1. 复制模板并替换真实域名：
   ```bash
   cp deploy/Caddyfile.example deploy/Caddyfile
   # 将文件中的 erp-assistant.example.com 替换为你的实际域名
   sed -i 's/erp-assistant\.example\.com/your-real-domain.com/g' deploy/Caddyfile
   ```
2. 使用 `--profile https` 一键启动后端与 Caddy：
   ```bash
   docker compose --profile https up -d --build
   ```
3. 查看证书签发与反代日志：
   ```bash
   docker compose --profile https ps
   docker compose logs -f --tail=100 caddy
   ```

> **重要提醒（`/mcp*` 必须关闭代理缓冲）**：
> `/mcp` 使用 MCP Streamable HTTP 协议传输流式事件。如果反向代理对响应进行了缓冲或压缩，AI 客户端（Cursor / Claude / Dify 等）会出现连接挂起、超时或响应截断。
> `deploy/Caddyfile.example` 已专门对 `/mcp*` 配置 `flush_interval -1` 并跳过压缩：
> ```caddyfile
> handle /mcp* {
>     reverse_proxy backend:8000 {
>         flush_interval -1
>         header_up X-Real-IP {remote_host}
>     }
> }
> ```
> 修改 `deploy/Caddyfile` 时**切勿移除 `flush_interval -1`**，也不要对 `/mcp*` 启用 `encode gzip/zstd`。

### 3.3 等价 Nginx 反向代理配置

若服务器已运行宿主机 Nginx（不启用 Compose 的 `https` profile，仅运行 `docker compose up -d --build`），可参考以下等价配置（证书可用 `certbot` 申请）：

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name erp-assistant.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name erp-assistant.example.com;

    ssl_certificate     /etc/letsencrypt/live/erp-assistant.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/erp-assistant.example.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;

    client_max_body_size 10m;

    # 1. 远程只读 MCP（Streamable HTTP）：必须关闭代理缓冲与压缩
    location ^~ /mcp {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";

        proxy_buffering off;
        proxy_request_buffering off;
        proxy_cache off;
        gzip off;
        chunked_transfer_encoding on;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        add_header X-Accel-Buffering no;
    }

    # 2. REST API (/api/*)、聚水潭 Webhook (/webhooks/jushuitan/*) 与健康检查 (/healthz)
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}
```

重载 Nginx 前请先检查语法：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

### 3.4 部署后基础冒烟验证

```bash
DOMAIN="https://erp-assistant.example.com"

# 1. 公网 HTTPS 健康检查
curl -fsS "${DOMAIN}/healthz"

# 2. 管理员登录换取 JWT
curl -fsS -X POST "${DOMAIN}/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"<你的强密码>"}'

# 3. 验证 /mcp 未携带 Key 时返回 401（鉴权生效）
curl -i -sS -X POST "${DOMAIN}/mcp" \
  -H "Content-Type: application/json" \
  -d '{}' | head -n 5
```

---

## 4. 上线前真实接口联调检查

在配置好真实或测试聚水潭开放平台凭证后、正式放量给团队使用前，必须执行内置联调验证模块 `app.live_verify`，逐项完成 [PRD §5.1](./PRD.md) 规定的真实接口门禁检查。

### 4.1 默认只读联调（安全、无副作用）

```bash
# 容器内执行（推荐，直接复用生产 .env 与网络环境）
docker compose exec backend python -m app.live_verify

# 或在本地开发虚拟环境执行
.venv/bin/python -m app.live_verify
```

默认只读模式会校验以下核心项，**不会向聚水潭写入任何变更**：

1. **签名与 Token 有效性**：验证 `JST_APP_KEY` / `JST_APP_SECRET` / `access_token` 鉴权通过；
2. **`/open/orders/single/query` 订单查询**：实测各销售渠道（淘宝/拼多多/抖店/分销）订单返回范围、字段结构及平台隐私密文字段脱敏展示；
3. **`/open/inventory/query` 汇总库存**：验证不传 `wms_co_id` 时返回 `qty`、`order_lock` 且满足 `available = qty - order_lock` 口径；
4. **`/open/api/drp/inneropen/partner/channel/querymysupplier` 供销商权限**：验证当前开放平台应用是否已开通供销商列表权限（若返回权限不足，需先在聚水潭开放平台提交接口权限申请；未开通期间基础档案同步会记录告警并自动降级，不阻断店铺/仓库/物流同步）。

### 4.2 可选写接口联调（放行标签 `APP_PASS` 与自动审单实测）

为防止误操作生产客户订单，`app.live_verify` **默认禁止执行写测试**。如需验证 `/open/jushuitan/order/label/upload` 打上放行标签后 ERP 自动审单流转到 `WaitOuterSent` 的耗时与稳定性，**必须显式传入 `--allow-write` 与专用测试单号 `--test-o-id`**：

```bash
docker compose exec backend python -m app.live_verify \
  --allow-write \
  --test-o-id <专用测试内部单号 o_id>
```

> **操作警示**：
> - `--test-o-id` 必须是沙箱测试单或内部自建测试单，**严禁使用真实客户订单**；
> - 联调完成后在 ERP 后台核实该测试单的放行标签、备注与自动审单流转耗时，并做好测试单收尾清理。

---

## 5. SQLite WAL 在线热备份与恢复

### 5.1 严禁直接 `cp` 正在运行的 SQLite WAL 数据库

后端对 SQLite 强制开启了 `PRAGMA journal_mode=WAL;`（写前日志模式）。服务运行期间，完整数据库状态由以下三个文件共同组成：

- `data/jushuitan_assistant.db`（主库文件）
- `data/jushuitan_assistant.db-wal`（未合并的增量事务日志）
- `data/jushuitan_assistant.db-shm`（共享内存索引）

> **严重警告**：在容器运行期间，**严禁直接使用 `cp`、`rsync`、`scp` 或 `tar` 拷贝 `data/jushuitan_assistant.db`**！如果拷贝发生在事务写入或 checkpoint 过程中，极易生成页状态不一致、无法打开甚至静默丢数据的损坏备份。

### 5.2 使用 `deploy/backup_sqlite.sh` 在线热备份

项目自带 `deploy/backup_sqlite.sh`，底层调用 SQLite 原生在线备份接口 `sqlite3 -cmd ".timeout 5000" "<db>" ".backup '<target>'"`，并在备份后自动执行 `PRAGMA quick_check;` 校验完整性、使用 `gzip` 压缩以及按保留天数自动清理过期备份。

**手动执行一次备份（两种方式二选一）：**

```bash
# 方式 A（推荐）：直接在运行中的 backend 容器内执行（镜像已内置 sqlite3，宿主机无需额外安装）
docker compose exec -T backend \
  /app/deploy/backup_sqlite.sh /app/data/jushuitan_assistant.db /app/data/backups 14

# 方式 B：在宿主机直接执行（需宿主机已安装 sqlite3 和 gzip）
./deploy/backup_sqlite.sh ./data/jushuitan_assistant.db ./data/backups 14
```

脚本支持通过位置参数或环境变量自定义：

- `DB_PATH`：源 SQLite 文件路径（默认 `./data/jushuitan_assistant.db`）
- `BACKUP_DIR`：备份输出目录（默认 `./data/backups`）
- `RETENTION_DAYS`：保留天数，默认 `14`（设为 `0` 关闭自动清理）
- `COMPRESS`：是否 `gzip` 压缩，默认 `true`（生成 `jushuitan_assistant_<UTC时间戳>.db.gz`）

**配置每日 `crontab` 定时热备份：**

```bash
crontab -e
```

添加以下条目（每天凌晨 `03:00` 通过运行中容器执行在线热备份，日志追加至 `data/backups/cron.log`）：

```cron
0 3 * * * cd /opt/jushuitan-assistant-backend && docker compose exec -T backend /app/deploy/backup_sqlite.sh /app/data/jushuitan_assistant.db /app/data/backups 14 >> /opt/jushuitan-assistant-backend/data/backups/cron.log 2>&1
```

> **灾备建议**：单机本地备份无法抵御服务器磁盘损坏，建议配合 `rclone` 或云厂商 CLI 将 `data/backups/` 每日增量同步至异地对象存储（如 OSS / COS / S3）。

### 5.3 从备份文件恢复步骤

当数据库损坏或需要回滚到历史备份时，请严格按以下步骤执行：

```bash
cd /opt/jushuitan-assistant-backend

# 1. 停止后端服务，确保无任何活跃写入连接
docker compose stop backend

# 2. 留存当前现场（包含 -wal / -shm）以防误操作
mkdir -p data/recovery_old
mv data/jushuitan_assistant.db* data/recovery_old/ 2>/dev/null || true

# 3. 解压目标备份到主库路径（若备份未压缩则直接 cp）
gunzip -c data/backups/jushuitan_assistant_20261226T030000Z.db.gz > data/jushuitan_assistant.db

# 4. 确认目录中不存在残留的旧 -wal / -shm 文件，并修正权限匹配容器 appuser (1000:1000)
rm -f data/jushuitan_assistant.db-wal data/jushuitan_assistant.db-shm
sudo chown 1000:1000 data/jushuitan_assistant.db
chmod 600 data/jushuitan_assistant.db

# 5. 校验恢复后的数据库完整性（预期输出 ok）
docker compose run --rm --entrypoint sqlite3 backend \
  /app/data/jushuitan_assistant.db "PRAGMA integrity_check;"

# 6. 重新启动服务并检查健康状态
docker compose up -d backend
curl -fsS http://127.0.0.1:8000/healthz
```

---

## 6. 平滑切换 PostgreSQL 指南

### 6.1 何时建议切换 PostgreSQL

SQLite WAL 模式在单机部署下零运维、读性能极佳，足以支撑中小团队日常使用。当出现以下任一需求时，建议平滑切换至 PostgreSQL（15 / 16+）：

- 需要**多副本横向扩展**（多个后端容器共享同一份数据库）；
- 历史订单、审计日志（`audit_logs`）或 SKU 规模显著增长（数十万级以上），并发写入压力增大；
- 团队已有托管 PostgreSQL / 云 RDS 实例，需要统一纳入企业级主从高可用与自动快照体系。

### 6.2 切换步骤

1. **准备 PostgreSQL 实例与数据库**：
   创建独立数据库与最小权限账号（UTF-8 编码），例如数据库名 `jushuitan_assistant`。
2. **安装 PostgreSQL 驱动（`psycopg`）**：
   本项目使用同步 SQLAlchemy 2.0，PostgreSQL 推荐使用 `psycopg` v3 驱动：
   - 在 `pyproject.toml` 的 `dependencies` 中新增 `"psycopg[binary]>=3.2.0"`（或在自定义构建层执行 `pip install "psycopg[binary]>=3.2.0"`）；
   - 重新构建镜像以将驱动打入容器。
3. **修改 `.env` 中的 `DATABASE_URL`**：
   ```dotenv
   DATABASE_URL=postgresql+psycopg://<db_user>:<db_password>@<db_host>:5432/jushuitan_assistant
   ```
4. **执行数据库迁移并启动**：
   ```bash
   # 先单独验证迁移（或直接 docker compose up -d --build，entrypoint.sh 会自动执行 alembic upgrade head）
   docker compose build backend
   docker compose run --rm --entrypoint alembic backend upgrade head
   docker compose up -d
   ```
5. **数据迁移与重建说明**：
   - **缓存镜像表**（`sku_cache`、`inventory_cache`、`order_cache`、`base_archive_cache`）无需人工迁移，切换后通过冷启动自动同步或调用 `POST /api/v1/admin/sync`（带 `backfill_days`）即可完整重建；
   - **业务状态表**（`users`、`system_settings`、`jst_token_state`、`audit_logs`）如需无损保留历史记录，可在停写窗口将旧 SQLite 中这 4 张表导出为 CSV/SQL 导入 PostgreSQL（注意同步重置 `users.id` 与 `audit_logs.id` 的自增序列 `setval`）。
6. **多副本部署特别注意**：
   若使用 PostgreSQL 启动了多个 `backend` 副本，**仅允许 1 个主副本设置 `SCHEDULER_ENABLED=true`**，其余副本必须设置 `SCHEDULER_ENABLED=false`，防止多个实例并发执行增量同步或同时刷新聚水潭 Token。

---

## 7. 日常运维与故障排查

### 7.1 聚水潭 Token 监控、应急续期与极端重置

- **正常自动续期机制**：
  - 后端将聚水潭令牌持久化在 `jst_token_state` 表（`id = 1`），内置调度器每 **12 小时**巡检一次；
  - 当距离过期不足 **3 天**时，通过进程锁串行调用 `/openWeb/auth/refreshToken` 并原子更新数据库，同时在 `GET /api/v1/dashboard` 返回 `jst_token_expires_at` 与 `jst_token_remaining_days`。
- **应急手动续期（`refresh_token` 仍有效时）**：
  使用 `admin` 账号 JWT 调用手动续期接口（无论成功或失败均写入 `audit_logs`）：
  ```bash
  curl -fsS -X POST "https://erp-assistant.example.com/api/v1/admin/jst-token/refresh" \
    -H "Authorization: Bearer <ADMIN_ACCESS_TOKEN>"
  ```
- **极端重置（`refresh_token` 也已过期或被吊销时）**：
  由于后端仅在 `jst_token_state` 表为空时才会从 `.env` 引导加载初始 Token，仅修改 `.env` 不会覆盖数据库里的旧失效 Token。请按以下步骤重置：
  1. 在聚水潭开放平台重新授权并获取全新的 `access_token` 与 `refresh_token`；
  2. 更新 `.env` 中的 `JST_ACCESS_TOKEN` 与 `JST_REFRESH_TOKEN`；
  3. 清空数据库中的旧 Token 记录（以 SQLite 为例）：
     ```bash
     docker compose exec backend sqlite3 /app/data/jushuitan_assistant.db \
       "DELETE FROM jst_token_state WHERE id = 1;"
     ```
  4. 重启后端容器，系统会自动从 `.env` 重新引导写入 `jst_token_state`：
     ```bash
     docker compose restart backend
     ```

### 7.2 手动触发同步与历史全量回补

管理员可通过 `POST /api/v1/admin/sync` 随时触发即时同步或跨天历史回补（操作自动记入 `audit_logs`）：

- `scope` 可选值：`all`、`inventory`、`orders`、`skus`、`archives`
- `backfill_days`（可选，范围 `1`–`365`）：指定回溯天数，底层自动按聚水潭 `<= 7` 天单次时间窗限制切分拉取，并以主键幂等 `upsert` 入库。

```bash
# 1. 立即执行一次全量增量同步（基础档案 + SKU + 库存 + 订单）
curl -fsS -X POST "https://erp-assistant.example.com/api/v1/admin/sync" \
  -H "Authorization: Bearer <ADMIN_ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"scope": "all"}'

# 2. 历史回补近 60 天订单（例如上线补齐或排查漏单）
curl -fsS -X POST "https://erp-assistant.example.com/api/v1/admin/sync" \
  -H "Authorization: Bearer <ADMIN_ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"scope": "orders", "backfill_days": 60}'
```

> **提示**：大跨度 `backfill_days`（如 `>= 60` 天）会产生较多分页请求并占用聚水潭 QPS 配额，建议在业务低峰期执行。

### 7.3 常见故障定位清单

| 故障现象 | 常见原因 | 排查与处置方案 |
| --- | --- | --- |
| **接口返回 `429 JST_RATE_LIMITED`** | 触发聚水潭 QPS 限流（常见上限 5 QPS），或多个系统共用同一个 `JST_APP_KEY`，或大跨度历史回补期间并发拉取。 | 1. 调低 `.env` 中 `JST_RATE_LIMIT_QPS`（例如由 `4` 改为 `2` 或 `3`）并重启服务；<br>2. 排查是否有其他脚本/ERP 工具共用同一 `app_key`；<br>3. 说明：后端对**只读接口**会自动做最多 2 次指数退避重试，但**写接口绝不自动重试**（防止重复打标或重复取消），写接口遇限流请确认订单状态后再由人工重试。 |
| **聚水潭库存 Webhook 频繁失败重试** | 聚水潭要求回调必须返回 `{"code": "0", "msg": "执行成功"}`；当后端返回 HTTP 401/400/500 且 `code != "0"` 时，聚水潭会持续重试推送。 | 1. 查看日志 `docker compose logs --tail=200 backend \| grep -i webhook`；<br>2. HTTP `401`：核对回调 URL 的 `?token=` / Header `X-Webhook-Token` 是否与 `.env` 中 `JST_WEBHOOK_TOKEN` 一致，或核对 `JST_APP_SECRET` 与聚水潭后台一致；<br>3. HTTP `400`：检查 Caddy/Nginx 是否完整透传 `Content-Type` 与原始请求体（未改写编码）；<br>4. HTTP `500`：检查磁盘空间与 `./data` 目录写权限；<br>5. 临时兜底：即使 Webhook 异常，内置每 3 分钟的库存增量对账任务仍会持续同步最新汇总库存。 |
| **App 点击放行后，订单未立刻变为 `WaitOuterSent`** | 放行动作调用 `/open/jushuitan/order/label/upload` 打上放行标签（默认 `APP_PASS`），实际状态流转依赖聚水潭 ERP 后台自动审单任务异步扫描。 | 1. 正常情况下存在数秒至数分钟的 ERP 扫描延迟，可在 App 内点击单笔刷新（`POST /api/v1/orders/{o_id}/refresh`）或等待下一次 2 分钟订单同步；<br>2. 若持续停留在 `WaitConfirm`：核对 `GET /api/v1/admin/settings` 中的 `release_label` 是否与 ERP 自动审单规则标签**逐字完全一致**；<br>3. 在 ERP 后台查看该订单是否触发了其他拦截条件（如收件信息异常、未匹配供销商、人工锁定）；<br>4. 重复点击放行会被后端幂等拦截并返回 `409 ORDER_ALREADY_RELEASED`，不会重复推单。 |
| **时间偏差 / 供销商超时计算异常 / 签名报时间戳错误** | 宿主机时钟偏移、或对接口时区 `+08:00` 理解不一致。 | 1. 在宿主机运行 `timedatectl status` 确认 NTP 正常（聚水潭要求 `timestamp` 误差 `<= 10` 分钟）；<br>2. 调用 `curl -sS http://127.0.0.1:8000/healthz`，检查返回 `timestamp` 是否以 `+08:00`（`Asia/Shanghai`）结尾；<br>3. 本项目约定数据库内部以 UTC 存储、所有 REST/MCP 对外时间统一按 `+08:00` ISO 8601 序列化；如在自定义镜像中出现 `ZoneInfoNotFoundError`，请确认镜像已安装 `tzdata`。 |
| **生产容器反复重启，报弱密码错误** | `APP_ENV=prod` 且首次建库启动时，`BOOTSTRAP_ADMIN_PASSWORD` 为空或仍为 `change-me-admin-password`。 | 在 `.env` 中将 `BOOTSTRAP_ADMIN_PASSWORD` 替换为高强度随机密码，再执行 `docker compose up -d`。 |
| **MCP 客户端连接 `/mcp` 超时或返回 `401`** | 未携带有效 `MCP_API_KEY`，或误用了 App 登录 JWT，或反向代理未关闭流式缓冲。 | 1. 确认请求头为 `Authorization: Bearer <MCP_API_KEY>`（切勿使用 App 用户 JWT）；<br>2. 确认 Caddy 对 `/mcp*` 保留了 `flush_interval -1`，或 Nginx 已配置 `proxy_buffering off;` 且禁用 gzip；<br>3. 记住 `/mcp` 严格只读，仅提供 6 个只读查询工具，无法执行任何审单写操作。 |
