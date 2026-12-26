# 聚水潭开放平台接入与 API 速查（JUSHUITAN_OPEN_API）

> 官方文档中心：[https://openweb.jushuitan.com/](https://openweb.jushuitan.com/)

---

## 一、通用协议规范

- **正式域名**：`https://openapi.jushuitan.com`
- **测试域名**：`https://dev-api.jushuitan.com`
- **业务接口请求方式**：`HTTP POST`
- **Content-Type**：`application/x-www-form-urlencoded;charset=UTF-8`
- **公共参数**：`app_key`、`access_token`、`timestamp`（秒级，误差 <= 10 分钟）、`version`（固定 `2`）、`charset`（固定 `utf-8`）、`biz`（JSON 字符串）、`sign`

### MD5 签名算法（已用官方样例向量验证）
1. 剔除 `sign`，提取其余所有请求参数（`biz` 作为完整字符串参与，不拆内部字段）。
2. 按参数名 ASCII 字典升序排列。
3. 直接拼接 `key1value1key2value2...`（无分隔符，中文保持原始字符，不做 URL 编码）。
4. 头部拼接 `app_secret`：`app_secret + key1value1key2value2...`。
5. 按 `UTF-8` 字节流计算 MD5，输出 **32 位小写十六进制字符串**。

> 验证基准（官方文档样例）：
> - `app_secret`: `e9c5ca33fecb404b8e6cdbd0ef4a6d25`
> - `app_key`: `5b53060f23d84ddf9703056e84fa5a2d`
> - `access_token`: `d7b01bf0842a4742a9450e21ffd95f60`
> - `timestamp`: `1639128407`, `version`: `2`, `charset`: `utf-8`
> - `biz`: `{"page_index":"1","page_size":"100","nicks":["老板"]}`
> - 预期 `sign`: `395f5a78b446be465ac03a02491296c7`

---

## 二、本项目使用到的核心接口清单

| 分类 | 接口名称 | 路径 | 说明 |
| --- | --- | --- | --- |
| 授权 | 初始化获取 Token | `/openWeb/auth/getInitToken` | 自研应用授权生效后初始化获取令牌 |
| 授权 | 刷新 Token | `/openWeb/auth/refreshToken` | 默认有效期 30 天，到期前定时刷新续期 |
| 基础 | 店铺查询 | `/open/shops/query` | 获取 ERP 绑定店铺 |
| 基础 | 我的分仓（仓库查询） | `/open/wms/partner/query` | 获取仓库/分仓编码 `wms_co_id` |
| 基础 | 物流公司查询 | `/open/logisticscompany/query` | 获取快递公司编码 `lc_id` |
| 供销 | 查询我的供应商列表 | `/open/api/drp/inneropen/partner/channel/querymysupplier` | 获取已绑定上游供销商 |
| 商品 | 普通商品资料查询 | `/open/sku/query` | 拉取 SKU 名称、规格、条码、启用状态 |
| 商品 | 店铺商品映射查询 | `/open/skumap/query` | 查询线上商品与 ERP `sku_id` 映射 |
| 库存 | 商品库存查询 | `/open/inventory/query` | 汇总库存查询（返回 `qty`、`order_lock` 等），支持 `modified_begin/end`（跨度 <= 7 天） |
| 消息推送 | 库存同步 Webhook | 回调自研 URL（`business_sku_syn`） | 接收实时变更，成功必须返回 `{"code":"0","msg":"执行成功"}` |
| 订单 | 订单查询 | `/open/orders/single/query` | 查询待审 (`WaitConfirm`)、异常 (`Question`)、等供销商发货 (`WaitOuterSent`)、已发货 (`Sent`) 等订单 |
| 订单 | 订单标签新增/移除 | `/open/jushuitan/order/label/upload` | 打上放行标签（如 `APP_PASS`）以触发 ERP 自动审单推单 |
| 订单 | 订单转异常 | `/open/webapi/orderapi/questionorder/questions` | 人工拦截异常订单 |
| 订单 | 修改订单卖家备注 | `/open/jushuitan/order/remark/upload` / `/open/webapi/orderapi/modifyorder/saveremark` | 补充审核/客服备注 |
| 订单 | 订单指定发货仓 | `/open/orders/modifywms/upload` | 切换发货仓/供销仓 |
| 订单 | 修改订单快递 | `/open/webapi/orderapi/modifyorder/modifyorderlc` | 变更订单物流公司 |
| 订单 | 订单取消（按内部单号） | `/open/jushuitan/orderbyoid/cancel` | 取消允许状态的未发货订单 |
