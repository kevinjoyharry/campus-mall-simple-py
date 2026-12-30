# 课题 A：校园多商户综合商城（Flask + MongoDB + Redis）

**零 Node、零 Maven、零 Vue 打包！** 单个 Flask 服务同时托管后端 REST API 与响应式 HTML 前端页面，完整覆盖 **A-FR01～A-FR10 全部核心与选做用例 + S6 跨日对账 + 登录会话鉴权**。

---

## 一、核心功能一览

| 模块 | 覆盖用例 | 说明 |
| --- | --- | --- |
| 身份登录鉴权 | 登录/退出 | 响应式登录页（`/login`）、Flask Session 鉴权拦截、默认账号 `kevin` / `123456` |
| 商品与库存管理 | A-FR01 / A-FR10 | 商家发布 SKU、乐观锁并发改价、实物盘点防覆盖、Redis 库存缓存与失效刷新 |
| 跨店选购与支付 | A-FR02 / A-FR03 / A-FR04 | 跨店购物车核价、优惠按原价分摊（分精度补差）、原子扣库存、Redis + MongoDB 双重幂等 |
| 履约与缺货撤销 | A-FR05 / A-FR06 | 自提码核销交付（分布式锁防并发）、缺货撤销退款与库存回补 / 可选盘亏登记 |
| 售后与争议复核 | A-FR07 / A-FR09 | 买家退货申请、商家审核与完好/破损验收入库、平台运营争议复核 |
| 运营跨日对账 | A-FR08 / S6 | 按支付窗口与截止时点 `cutoff` 分店精确复算实收、已退与净额 |

---

## 二、项目结构

```text
campus-mall-simple-py/
├── app.py                   # Flask 后端服务（全业务 API + 登录鉴权 + 页面路由）
├── seed_campus_mall_100k.py # MongoDB 10 万笔历史订单与 S6 对账样例导入脚本
├── requirements.txt         # Python 依赖（Flask / flask-cors / pymongo / redis）
├── templates/
│   ├── login.html           # 统一登录页面
│   └── index.html           # 买家端 / 商家端 / 运营对账三端合一页面
└── README.md                # 项目说明文档
```

---

## 三、快速启动指南（Windows + WSL2 Ubuntu）

### 1. 安装 Python 依赖
```powershell
py -m pip install -r requirements.txt
```

### 2. 启动 MongoDB 与 Redis（WSL2 Ubuntu）
保持一个终端运行 WSL（确保 `mongod` 与 `redis-server` 常驻）：
```powershell
wsl -d Ubuntu
```

### 3. （可选）导入 10 万条测试数据与 S6 验收样例
```powershell
py seed_campus_mall_100k.py --uri mongodb://127.0.0.1:27017 --db campus_mall --orders 100000 --drop
```

### 4. 启动 Flask 服务
若使用本机 WSL2 转发（推荐）：
```powershell
$env:MONGO_URI="mongodb://127.0.0.1:27017"
$env:REDIS_HOST="127.0.0.1"
py app.py
```
> 若 MongoDB/Redis 部署在独立 Ubuntu 主机，请将地址改为对应 IP（默认回退为 `172.22.226.66`）。

### 5. 访问与登录
- **电脑端**：`http://127.0.0.1:5000`（未登录自动跳转至 `/login`）
- **手机热点验收（A-N01）**：`http://<电脑热点IP>:5000`
- **默认登录账号**：用户名 `kevin`，密码 `123456`（支持通过环境变量 `LOGIN_USER` / `LOGIN_PASS` 覆盖）

---

## 四、已验证运行成果

- **数据规模**：`shops: 4`，`products_sku: 6`，`orders: 100,001`，`sub_orders: 133,336`，`order_lines: 133,336`，`after_sales: 26,676`。
- **登录鉴权验证**：未登录访问 `/` 跳转 `/login`、未登录调用 `/api/*` 返回 `401`；错误密码返回 `401`；使用 `kevin` / `123456` 登录后正常进入商城主页并支持一键退出登录。
- **Redis 缓存验证**：库存缓存接口首次 `MONGO_REFRESHED`、二次命中 `REDIS_CACHE`。
- **跨店核价与 S6 跨日对账验证**：`SKU_A_60 (￥60) + SKU_B_40 (￥40) - 券 ￥10 = ￥90`（`SHOP_A` ￥54、`SHOP_B` ￥36）；次日 `SHOP_B` 缺货撤销后对账净额精确扣减 `￥36.00`。
