import hashlib
import hmac
import os
import random
import uuid
from datetime import datetime, timezone
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from flask_cors import CORS
from pymongo import MongoClient, ReturnDocument, ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError
import redis

# ================== 连接配置（可用环境变量覆盖） ==================
MONGO_URI = os.getenv("MONGO_URI", "mongodb://172.22.226.66:27017")
MONGO_DB = os.getenv("MONGO_DB", "campus_mall")
REDIS_HOST = os.getenv("REDIS_HOST", "172.22.226.66")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", None)

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "campus-mall-secret-key-2026")
CORS(app)

AUTH_USERS = {
    os.getenv("LOGIN_USER", "kevin"): os.getenv("LOGIN_PASS", "123456"),
}

mongo_client = MongoClient(MONGO_URI)
db = mongo_client[MONGO_DB]
rds = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, password=REDIS_PASSWORD, decode_responses=True, socket_timeout=5)

# 启动时确保核心唯一索引存在
def ensure_indexes():
    try:
        db.orders.create_index([("submitToken", ASCENDING)], unique=True, name="uk_submit_token")
        db.orders.create_index([("paidAt", DESCENDING)], name="idx_paid_at")
        db.order_lines.create_index([("shopId", ASCENDING), ("paidAt", DESCENDING), ("status", ASCENDING)], name="idx_shop_paid_status")
        db.order_lines.create_index([("orderId", ASCENDING)], name="idx_order_id")
        db.after_sales.create_index(
            [("lineId", ASCENDING)],
            unique=True,
            partialFilterExpression={"effective": True},
            name="uk_effective_refund_per_line",
        )
        db.after_sales.create_index([("orderPaidAt", ASCENDING), ("refundedAt", ASCENDING)], name="idx_reconcile_time")
    except Exception as e:
        print("索引初始化提示:", e)

ensure_indexes()

# ================== 工具函数 ==================
def ok(data=None, message="OK"):
    return jsonify({"code": 200, "message": message, "data": data})

def fail(code, message):
    return jsonify({"code": code, "message": message, "data": None}), code

def now_utc():
    return datetime.now(timezone.utc)

def parse_iso(s):
    if not s:
        return now_utc()
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

def serialize(obj):
    if isinstance(obj, datetime):
        return obj.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(obj, list):
        return [serialize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: serialize(v) for k, v in obj.items()}
    return obj

def current_user():
    return {
        "userId": request.headers.get("X-User-Id", "buyer1"),
        "role": request.headers.get("X-Role", "BUYER").upper(),
        "shopId": request.headers.get("X-Shop-Id", ""),
    }

def check_role(user, role):
    if user["role"] != role:
        return fail(403, f"无权限：当前身份 {user['role']}，需要 {role}")
    return None

def check_merchant_shop(user, shop_id):
    err = check_role(user, "MERCHANT")
    if err:
        return err
    if user["shopId"] != shop_id:
        return fail(403, f"越权操作：当前商家属于 {user['shopId']}，不能操作 {shop_id}")
    return None

def allocate_discount(orig_list, coupon_cents):
    """A-FR03：按原价占比向下取整（分），余数从最后一行往前补足，单行不超过原价"""
    n = len(orig_list)
    disc = [0] * n
    if n == 0 or coupon_cents <= 0:
        return disc
    total = sum(orig_list)
    if total <= 0:
        return disc
    rem = min(coupon_cents, total)
    allocated = 0
    for i in range(n):
        share = min((orig_list[i] * rem) // total, orig_list[i])
        disc[i] = share
        allocated += share
    leftover = rem - allocated
    for i in range(n - 1, -1, -1):
        if leftover <= 0:
            break
        cap = orig_list[i] - disc[i]
        if cap > 0:
            add = min(cap, leftover)
            disc[i] += add
            leftover -= add
    return disc

def hash_pay_req(buyer_id, items, coupon_cents):
    norm = ",".join(f"{x['skuId']}x{x['quantity']}" for x in sorted(items, key=lambda i: i["skuId"]))
    raw = f"{buyer_id}|{norm}|coupon={coupon_cents}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def evict_stock_cache(sku_id):
    try:
        rds.delete(f"sku:stock:{sku_id}")
    except Exception:
        pass

def acquire_lock(key, ttl=10):
    token = str(uuid.uuid4())
    try:
        if rds.set(key, token, nx=True, ex=ttl):
            return token
        return None
    except Exception:
        # Redis 暂时不可用时允许退化到 MongoDB 原子条件更新保护
        return "NO_REDIS"

def release_lock(key, token):
    if not token or token == "NO_REDIS":
        return
    try:
        if rds.get(key) == token:
            rds.delete(key)
    except Exception:
        pass

def gen_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10].upper()}"

def order_bundle(order_id):
    order = db.orders.find_one({"_id": order_id})
    if not order:
        return None
    subs = list(db.sub_orders.find({"orderId": order_id}))
    lines = list(db.order_lines.find({"orderId": order_id}))
    return serialize({"order": order, "subOrders": subs, "lines": lines})

# ================== 登录鉴权与页面入口 ==================
def verify_credentials(username, password):
    expected = AUTH_USERS.get(username)
    if expected is None:
        return False
    return hmac.compare_digest(str(password), str(expected))

@app.before_request
def require_login():
    if request.method == "OPTIONS":
        return None
    open_paths = {"/login", "/logout", "/api/login", "/api/logout"}
    if request.path in open_paths or request.path.startswith("/static/"):
        return None
    if session.get("logged_in"):
        return None
    if request.path.startswith("/api/"):
        return fail(401, "未登录或登录已过期，请先登录")
    return redirect(url_for("login_page"))

@app.get("/login")
def login_page():
    if session.get("logged_in"):
        return redirect(url_for("index"))
    return render_template("login.html", error="")

@app.post("/login")
def login_form():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    if verify_credentials(username, password):
        session["logged_in"] = True
        session["username"] = username
        return redirect(url_for("index"))
    return render_template("login.html", error="用户名或密码错误"), 401

@app.post("/api/login")
def api_login():
    body = request.get_json() or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not verify_credentials(username, password):
        return fail(401, "用户名或密码错误")
    session["logged_in"] = True
    session["username"] = username
    return ok({"username": username}, "登录成功")

@app.route("/logout", methods=["GET", "POST"])
def logout_page():
    session.clear()
    return redirect(url_for("login_page"))

@app.post("/api/logout")
def api_logout():
    session.clear()
    return ok(None, "已退出登录")

@app.get("/api/auth/me")
def auth_me():
    return ok({"username": session.get("username", "")})

@app.get("/")
def index():
    return render_template("index.html", username=session.get("username", ""))

# ================== 基础与 A-FR01 商品发布/改价 ==================
@app.get("/api/shops")
def list_shops():
    return ok(serialize(list(db.shops.find())))

@app.get("/api/skus")
def list_skus():
    shop_id = request.args.get("shopId", "").strip()
    q = {"shopId": shop_id} if shop_id else {}
    return ok(serialize(list(db.products_sku.find(q).sort("shopId", ASCENDING))))

@app.post("/api/skus")
def create_sku():
    user = current_user()
    body = request.get_json() or {}
    shop_id = body.get("shopId", "").strip()
    err = check_merchant_shop(user, shop_id)
    if err:
        return err
    price = int(body.get("priceCents", 0))
    stock = int(body.get("availableStock", -1))
    name = body.get("productName", "").strip()
    spec = body.get("specAttr", "").strip()
    if not name or not spec or price <= 0 or stock < 0:
        return fail(400, "商品名称、规格必填，价格必须为正数，库存不能为负")

    dup = db.products_sku.find_one({"shopId": shop_id, "productName": name, "specAttr": spec})
    if dup:
        return fail(409, "同店同名同规格商品已存在")

    sku_id = body.get("id") or gen_id("SKU")
    now = now_utc()
    doc = {
        "_id": sku_id, "shopId": shop_id, "productName": name, "specAttr": spec,
        "priceCents": price, "availableStock": stock, "version": 0, "status": "ON_SALE",
        "media": body.get("media", []), "updatedAt": now,
    }
    db.products_sku.insert_one(doc)
    db.inventory_logs.insert_one({
        "_id": gen_id("INV"), "skuId": sku_id, "shopId": shop_id, "refOrderLineId": "",
        "type": "INIT", "delta": stock, "operatorId": user["userId"], "note": "发布初始库存", "createdAt": now
    })
    try:
        rds.set(f"sku:stock:{sku_id}", str(stock), ex=300)
    except Exception:
        pass
    return ok(serialize(doc), "发布成功")

@app.put("/api/skus/<sku_id>/price")
def update_sku_price(sku_id):
    user = current_user()
    existing = db.products_sku.find_one({"_id": sku_id})
    if not existing:
        return fail(404, "商品规格不存在")
    err = check_merchant_shop(user, existing["shopId"])
    if err:
        return err

    body = request.get_json() or {}
    new_price = int(body.get("newPriceCents", 0))
    expected_ver = int(body.get("expectedVersion", -1))
    if new_price <= 0:
        return fail(400, "新价格必须为正数")

    updated = db.products_sku.find_one_and_update(
        {"_id": sku_id, "version": expected_ver},
        {"$set": {"priceCents": new_price, "updatedAt": now_utc()}, "$inc": {"version": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        latest = db.products_sku.find_one({"_id": sku_id})
        return fail(409, f"价格已被其他店员更新，当前价 {latest['priceCents']} 分 / 版本 {latest['version']}，请刷新后重试")

    db.audit_logs.insert_one({
        "_id": gen_id("AUD"), "objectType": "SKU", "objectId": sku_id,
        "fromState": f"PRICE:{existing['priceCents']}", "toState": f"PRICE:{new_price}",
        "operatorId": user["userId"], "reason": body.get("reason", "调价"), "createdAt": now_utc()
    })
    return ok(serialize(updated), "改价成功")

@app.get("/api/skus/<sku_id>/stock-cache")
def get_stock_cache(sku_id):
    key = f"sku:stock:{sku_id}"
    try:
        val = rds.get(key)
        if val is not None:
            return ok({"skuId": sku_id, "availableStock": int(val), "source": "REDIS_CACHE"})
    except Exception:
        pass
    sku = db.products_sku.find_one({"_id": sku_id})
    if not sku:
        return fail(404, "商品规格不存在")
    try:
        rds.set(key, str(sku["availableStock"]), ex=300)
    except Exception:
        pass
    return ok({"skuId": sku_id, "availableStock": sku["availableStock"], "source": "MONGO_REFRESHED"})

# ================== A-FR10 库存盘点（选做） ==================
@app.post("/api/skus/<sku_id>/stocktake")
def stocktake_sku(sku_id):
    user = current_user()
    sku = db.products_sku.find_one({"_id": sku_id})
    if not sku:
        return fail(404, "商品规格不存在")
    err = check_merchant_shop(user, sku["shopId"])
    if err:
        return err

    body = request.get_json() or {}
    expected_stock = int(body.get("expectedStock", -1))
    counted_stock = int(body.get("countedStock", -1))
    note = body.get("note", "实物盘点")
    if counted_stock < 0:
        return fail(400, "实盘数量不能为负")

    # 若盘点期间发生新交易导致账面变化，拒绝直接覆盖并提示复点
    updated = db.products_sku.find_one_and_update(
        {"_id": sku_id, "availableStock": expected_stock},
        {"$set": {"availableStock": counted_stock, "updatedAt": now_utc()}, "$inc": {"version": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        latest = db.products_sku.find_one({"_id": sku_id})
        return fail(409, f"盘点期间有新交易发生！起始账面 {expected_stock}，当前账面 {latest['availableStock']}，请重新核对实物后再提交")

    delta = counted_stock - expected_stock
    db.inventory_logs.insert_one({
        "_id": gen_id("INV"), "skuId": sku_id, "shopId": sku["shopId"], "refOrderLineId": "",
        "type": "LOSS" if delta < 0 else "ADJUST", "delta": delta,
        "operatorId": user["userId"], "note": note, "createdAt": now_utc()
    })
    evict_stock_cache(sku_id)
    return ok(serialize(updated), f"盘点完成，库存调整 {delta} 件（历史销售额不受影响）")

# ================== A-FR02 选购与核价 ==================
@app.post("/api/orders/quote")
def quote_order():
    body = request.get_json() or {}
    items = body.get("items", [])
    coupon = max(0, int(body.get("couponCents", 0)))
    if not items:
        return fail(400, "请至少选择一件商品")

    can_checkout = True
    results = []
    valid_lines = []
    for item in items:
        sku_id = item.get("skuId")
        qty = int(item.get("quantity", 0))
        sku = db.products_sku.find_one({"_id": sku_id})
        if not sku or qty <= 0:
            can_checkout = False
            results.append({"skuId": sku_id, "quantity": qty, "valid": False, "issueReason": "商品不存在或数量无效"})
            continue
        if sku.get("status") != "ON_SALE":
            can_checkout = False
            results.append({"skuId": sku_id, "shopId": sku["shopId"], "productName": sku["productName"], "valid": False, "issueReason": "商品已下架"})
            continue
        if sku["availableStock"] < qty:
            can_checkout = False
            results.append({
                "skuId": sku_id, "shopId": sku["shopId"], "productName": sku["productName"],
                "quantity": qty, "availableStock": sku["availableStock"],
                "valid": False, "issueReason": f"库存不足，当前仅余 {sku['availableStock']} 件"
            })
            continue
        orig = sku["priceCents"] * qty
        row = {
            "skuId": sku_id, "shopId": sku["shopId"], "productName": sku["productName"],
            "specAttr": sku["specAttr"], "unitPriceCents": sku["priceCents"],
            "quantity": qty, "availableStock": sku["availableStock"],
            "originalCents": orig, "valid": True, "issueReason": ""
        }
        results.append(row)
        valid_lines.append(row)

    discs = allocate_discount([x["originalCents"] for x in valid_lines], coupon)
    for row, d in zip(valid_lines, discs):
        row["discountShareCents"] = d
        row["payableCents"] = row["originalCents"] - d

    return ok({
        "canCheckout": can_checkout,
        "totalOriginalCents": sum(x["originalCents"] for x in valid_lines),
        "totalDiscountCents": sum(x["discountShareCents"] for x in valid_lines),
        "totalPayableCents": sum(x["payableCents"] for x in valid_lines),
        "lines": results,
    })

# ================== A-FR03/04 跨店支付、原子扣库存与幂等重试 ==================
@app.post("/api/orders/pay")
def pay_order():
    user = current_user()
    err = check_role(user, "BUYER")
    if err:
        return err

    body = request.get_json() or {}
    token = (body.get("submitToken") or "").strip()
    items = body.get("items", [])
    coupon = max(0, int(body.get("couponCents", 0)))
    if not token or not items:
        return fail(400, "submitToken 和商品列表不能为空")

    req_hash = hash_pay_req(user["userId"], items, coupon)
    idem_key = f"idem:order:{token}"

    # 1) Redis 幂等快速校验
    try:
        cached = rds.get(idem_key)
        if cached and ":" in cached:
            saved_hash, saved_oid = cached.split(":", 1)
            if saved_hash != req_hash:
                return fail(409, "原提交标识对应的商品或数量已改变，请重新核价并更换标识")
            bundle = order_bundle(saved_oid)
            if bundle:
                bundle["idempotentReplay"] = True
                return ok(bundle, "幂等重试：已返回原订单，未重复扣款")
    except Exception:
        pass

    # 2) MongoDB 幂等兜底
    exist_order = db.orders.find_one({"submitToken": token})
    if exist_order:
        if exist_order.get("requestHash") != req_hash:
            return fail(409, "原提交标识对应的商品或数量已改变，请重新核价并更换标识")
        bundle = order_bundle(exist_order["_id"])
        bundle["idempotentReplay"] = True
        return ok(bundle, "幂等重试：已返回原订单")

    # 3) 逐行原子扣减库存，任何一行不足则全部回补
    paid_at = parse_iso(body.get("simulatedPaidAt"))
    deducted = []
    try:
        for item in items:
            sku_id = item["skuId"]
            qty = int(item["quantity"])
            if qty <= 0:
                raise ValueError("购买数量必须大于 0")
            after = db.products_sku.find_one_and_update(
                {"_id": sku_id, "status": "ON_SALE", "availableStock": {"$gte": qty}},
                {"$inc": {"availableStock": -qty}, "$set": {"updatedAt": paid_at}},
                return_document=ReturnDocument.AFTER,
            )
            if not after:
                raise RuntimeError(f"商品售罄或库存不足，已取消整笔支付: {sku_id}")
            deducted.append((after, qty))
            evict_stock_cache(sku_id)
    except Exception as e:
        for sku, qty in deducted:
            db.products_sku.update_one({"_id": sku["_id"]}, {"$inc": {"availableStock": qty}})
            evict_stock_cache(sku["_id"])
        return fail(409, str(e))

    orig_list = [sku["priceCents"] * qty for sku, qty in deducted]
    disc_list = allocate_discount(orig_list, coupon)
    total_orig = sum(orig_list)
    total_disc = sum(disc_list)
    total_paid = total_orig - total_disc

    oid = gen_id("ORD")
    try:
        db.orders.insert_one({
            "_id": oid, "buyerId": user["userId"], "submitToken": token, "requestHash": req_hash,
            "totalOriginalCents": total_orig, "totalDiscountCents": total_disc, "totalPaidCents": total_paid,
            "status": "PAID", "paidAt": paid_at, "batchTag": "LIVE"
        })
    except DuplicateKeyError:
        for sku, qty in deducted:
            db.products_sku.update_one({"_id": sku["_id"]}, {"$inc": {"availableStock": qty}})
            evict_stock_cache(sku["_id"])
        won = db.orders.find_one({"submitToken": token})
        if won and won.get("requestHash") == req_hash:
            return ok(order_bundle(won["_id"]), "并发幂等返回原订单")
        return fail(409, "原提交标识已被占用")

    # 按店生成子单 + 订单行 + 库存流水
    shop_map = {}
    for idx, (sku, qty) in enumerate(deducted):
        shop_map.setdefault(sku["shopId"], []).append(idx)

    for shop_id, idxs in shop_map.items():
        shop = db.shops.find_one({"_id": shop_id}) or {}
        s_orig = sum(orig_list[i] for i in idxs)
        s_disc = sum(disc_list[i] for i in idxs)
        sid = gen_id("SUB")
        db.sub_orders.insert_one({
            "_id": sid, "orderId": oid, "shopId": shop_id, "buyerId": user["userId"],
            "deliveryMethod": "SELF_PICKUP", "pickupPoint": shop.get("pickupPoint", "校内自提点"),
            "pickupCode": str(random.randint(100000, 999999)),
            "shopOriginalCents": s_orig, "shopDiscountCents": s_disc, "shopPaidCents": s_orig - s_disc
        })
        for i in idxs:
            sku, qty = deducted[i]
            lid = gen_id("LINE")
            db.order_lines.insert_one({
                "_id": lid, "orderId": oid, "subOrderId": sid, "shopId": shop_id,
                "buyerId": user["userId"], "skuId": sku["_id"],
                "productNameSnapshot": sku["productName"], "specAttrSnapshot": sku["specAttr"],
                "unitPriceCentsSnapshot": sku["priceCents"], "quantity": qty,
                "originalCents": orig_list[i], "discountShareCents": disc_list[i],
                "paidCents": orig_list[i] - disc_list[i], "status": "TO_DELIVER",
                "version": 0, "paidAt": paid_at, "campus": shop.get("campus", "主校区")
            })
            db.inventory_logs.insert_one({
                "_id": gen_id("INV"), "skuId": sku["_id"], "shopId": shop_id, "refOrderLineId": lid,
                "type": "SALE", "delta": -qty, "operatorId": user["userId"],
                "note": "跨店支付扣减", "createdAt": paid_at
            })

    try:
        rds.set(idem_key, f"{req_hash}:{oid}", ex=86400)
    except Exception:
        pass
    return ok(order_bundle(oid), "支付成功")

@app.get("/api/orders")
def list_recent_orders():
    orders = list(db.orders.find().sort("paidAt", DESCENDING).limit(20))
    return ok(serialize(orders))

@app.get("/api/orders/<order_id>")
def get_order_detail(order_id):
    bundle = order_bundle(order_id)
    if not bundle:
        return fail(404, "订单不存在")
    return ok(bundle)

# ================== A-FR05 自提交付 & A-FR06 缺货撤销（S6） ==================
@app.post("/api/fulfillment/deliver")
def deliver_line():
    body = request.get_json() or {}
    line_id = (body.get("lineId") or "").strip()
    pickup_code = (body.get("pickupCode") or "").strip()
    if not line_id or not pickup_code:
        return fail(400, "lineId 和取货凭证码不能为空")

    lock_key = f"lock:line:{line_id}"
    token = acquire_lock(lock_key)
    if not token:
        return fail(409, "该订单行正在被其他终端处理，请稍后刷新")
    try:
        user = current_user()
        line = db.order_lines.find_one({"_id": line_id})
        if not line:
            return fail(404, "订单行不存在")
        err = check_merchant_shop(user, line["shopId"])
        if err:
            return err

        sub = db.sub_orders.find_one({"_id": line["subOrderId"]})
        if not sub or sub.get("pickupCode") != pickup_code:
            return fail(400, "取货凭证错误或不属于本店子单")
        if line["status"] == "DELIVERED":
            return ok(serialize(line), "重复核销：已保持原交付记录，未增加交付次数")
        if line["status"] != "TO_DELIVER":
            return fail(409, f"该订单行当前状态为 {line['status']}，不可交付（可能已缺货撤销）")

        now = now_utc()
        updated = db.order_lines.find_one_and_update(
            {"_id": line_id, "status": "TO_DELIVER"},
            {"$set": {"status": "DELIVERED", "deliveredAt": now, "deliveredBy": user["userId"]}, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            return fail(409, "订单行状态已变化，请刷新查看")

        db.audit_logs.insert_one({
            "_id": gen_id("AUD"), "objectType": "ORDER_LINE", "objectId": line_id,
            "fromState": "TO_DELIVER", "toState": "DELIVERED",
            "operatorId": user["userId"], "reason": "自提核销交付", "createdAt": now
        })
        return ok(serialize(updated), "核销交付成功")
    finally:
        release_lock(lock_key, token)

@app.post("/api/fulfillment/cancel-out-of-stock")
def cancel_out_of_stock():
    body = request.get_json() or {}
    line_id = (body.get("lineId") or "").strip()
    reason = (body.get("reason") or "仓库缺货").strip()
    record_loss = bool(body.get("recordInventoryLoss", False))
    if not line_id:
        return fail(400, "lineId 不能为空")

    lock_key = f"lock:line:{line_id}"
    token = acquire_lock(lock_key)
    if not token:
        return fail(409, "该订单行正在被其他终端处理，请稍后刷新")
    try:
        user = current_user()
        line = db.order_lines.find_one({"_id": line_id})
        if not line:
            return fail(404, "订单行不存在")
        err = check_merchant_shop(user, line["shopId"])
        if err:
            return err

        if line["status"] == "CANCELLED":
            ex = db.after_sales.find_one({"lineId": line_id, "effective": True})
            return ok(serialize({"idempotentReplay": True, "line": line, "afterSale": ex}), "重复撤销：返回原退款结果")
        if line["status"] in ("DELIVERED", "COMPLETED"):
            return fail(409, "该订单行已完成交付，不能按缺货撤销，请引导买家走售后退货流程")

        refund_at = parse_iso(body.get("simulatedRefundAt"))
        cancelled = db.order_lines.find_one_and_update(
            {"_id": line_id, "status": "TO_DELIVER"},
            {"$set": {"status": "CANCELLED", "cancelledAt": refund_at, "cancelReason": reason}, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if not cancelled:
            return fail(409, "订单行状态已变化，无法缺货撤销")

        as_doc = {
            "_id": gen_id("AS"), "orderId": line["orderId"], "lineId": line_id, "shopId": line["shopId"],
            "buyerId": line["buyerId"], "refundType": "OUT_OF_STOCK", "status": "REFUNDED",
            "effective": True, "refundCents": line["paidCents"], "itemCondition": "NONE",
            "restockQty": line["quantity"], "reason": reason, "orderPaidAt": line["paidAt"],
            "appliedAt": refund_at, "refundedAt": refund_at, "handledBy": user["userId"]
        }
        try:
            db.after_sales.insert_one(as_doc)
        except DuplicateKeyError:
            return fail(409, "该订单行已有有效退款记录，不得重复退款")

        # 销售回补（只回补一次）
        db.products_sku.update_one({"_id": line["skuId"]}, {"$inc": {"availableStock": line["quantity"]}, "$set": {"updatedAt": refund_at}})
        db.inventory_logs.insert_one({
            "_id": gen_id("INV"), "skuId": line["skuId"], "shopId": line["shopId"], "refOrderLineId": line_id,
            "type": "CANCEL_RESTOCK", "delta": line["quantity"], "operatorId": user["userId"],
            "note": "缺货撤销回补销售扣减", "createdAt": refund_at
        })
        if record_loss:
            db.products_sku.update_one(
                {"_id": line["skuId"], "availableStock": {"$gte": line["quantity"]}},
                {"$inc": {"availableStock": -line["quantity"]}},
            )
            db.inventory_logs.insert_one({
                "_id": gen_id("INV"), "skuId": line["skuId"], "shopId": line["shopId"], "refOrderLineId": line_id,
                "type": "LOSS", "delta": -line["quantity"], "operatorId": user["userId"],
                "note": "缺货实物缺损登记盘亏", "createdAt": refund_at
            })
        evict_stock_cache(line["skuId"])
        return ok(serialize({"idempotentReplay": False, "line": cancelled, "afterSale": as_doc}), "缺货撤销与退款完成")
    finally:
        release_lock(lock_key, token)

# ================== A-FR07 退货申请 & A-FR09 售后争议复核（选做） ==================
@app.get("/api/after-sales")
def list_after_sales():
    return ok(serialize(list(db.after_sales.find().sort("appliedAt", DESCENDING).limit(50))))

@app.post("/api/after-sales/apply")
def apply_return():
    user = current_user()
    err = check_role(user, "BUYER")
    if err:
        return err
    body = request.get_json() or {}
    line_id = body.get("lineId", "").strip()
    reason = body.get("reason", "").strip() or "商品问题申请退货"
    line = db.order_lines.find_one({"_id": line_id})
    if not line:
        return fail(404, "订单行不存在")
    if line["buyerId"] != user["userId"]:
        return fail(403, "不得替其他买家发起退货")
    if line["status"] not in ("DELIVERED", "COMPLETED"):
        return fail(409, f"仅已交付订单行可申请退货，当前状态: {line['status']}")

    exist = db.after_sales.find_one({"lineId": line_id, "status": {"$in": ["APPLIED", "APPROVED_WAITING_RETURN", "REFUNDED", "DISPUTED"]}})
    if exist:
        return ok(serialize(exist), "已有待处理或已生效售后单，返回原申请")

    doc = {
        "_id": gen_id("AS"), "orderId": line["orderId"], "lineId": line_id, "shopId": line["shopId"],
        "buyerId": user["userId"], "refundType": "RETURN", "status": "APPLIED", "effective": False,
        "refundCents": line["paidCents"], "reason": reason, "evidence": body.get("evidence", []),
        "orderPaidAt": line["paidAt"], "appliedAt": now_utc()
    }
    db.after_sales.insert_one(doc)
    return ok(serialize(doc), "退货申请已提交")

@app.post("/api/after-sales/<as_id>/review")
def review_return(as_id):
    user = current_user()
    doc = db.after_sales.find_one({"_id": as_id})
    if not doc:
        return fail(404, "售后单不存在")
    err = check_merchant_shop(user, doc["shopId"])
    if err:
        return err
    if doc["status"] != "APPLIED":
        return fail(409, f"当前状态不可审核: {doc['status']}")
    body = request.get_json() or {}
    approved = bool(body.get("approved", True))
    new_status = "APPROVED_WAITING_RETURN" if approved else "REJECTED"
    updated = db.after_sales.find_one_and_update(
        {"_id": as_id, "status": "APPLIED"},
        {"$set": {"status": new_status, "approvedAt": now_utc(), "handledBy": user["userId"], "reviewComment": body.get("comment", "")}},
        return_document=ReturnDocument.AFTER,
    )
    return ok(serialize(updated), "审核完成（未收到货前不退款、不增加可售量）")

@app.post("/api/after-sales/<as_id>/confirm-receipt-refund")
def confirm_receipt_refund(as_id):
    user = current_user()
    doc = db.after_sales.find_one({"_id": as_id})
    if not doc:
        return fail(404, "售后单不存在")
    err = check_merchant_shop(user, doc["shopId"])
    if err:
        return err
    if doc["status"] == "REFUNDED":
        return ok(serialize(doc), "已退款，返回原结果")
    if doc["status"] != "APPROVED_WAITING_RETURN":
        return fail(409, f"仅“已同意待退货”可确认收货退款，当前: {doc['status']}")

    body = request.get_json() or {}
    intact = (body.get("itemCondition", "DAMAGED").upper() == "INTACT")
    line = db.order_lines.find_one({"_id": doc["lineId"]})
    restock = line["quantity"] if intact else 0
    refund_at = parse_iso(body.get("simulatedRefundAt"))

    updated = db.after_sales.find_one_and_update(
        {"_id": as_id, "status": "APPROVED_WAITING_RETURN"},
        {"$set": {
            "status": "REFUNDED", "effective": True,
            "itemCondition": "INTACT" if intact else "DAMAGED",
            "restockQty": restock, "receivedAt": refund_at, "refundedAt": refund_at,
            "handledBy": user["userId"], "reviewComment": body.get("comment", "")
        }},
        return_document=ReturnDocument.AFTER,
    )
    db.order_lines.update_one({"_id": line["_id"]}, {"$set": {"status": "REFUNDED"}, "$inc": {"version": 1}})
    if intact and restock > 0:
        db.products_sku.update_one({"_id": line["skuId"]}, {"$inc": {"availableStock": restock}, "$set": {"updatedAt": refund_at}})
        db.inventory_logs.insert_one({
            "_id": gen_id("INV"), "skuId": line["skuId"], "shopId": line["shopId"], "refOrderLineId": line["_id"],
            "type": "RETURN_RESTOCK", "delta": restock, "operatorId": user["userId"],
            "note": "完好退货验收入库", "createdAt": refund_at
        })
        evict_stock_cache(line["skuId"])
    else:
        db.inventory_logs.insert_one({
            "_id": gen_id("INV"), "skuId": line["skuId"], "shopId": line["shopId"], "refOrderLineId": line["_id"],
            "type": "DAMAGE", "delta": 0, "operatorId": user["userId"],
            "note": "破损退货不自动增加可售库存", "createdAt": refund_at
        })
    return ok(serialize(updated), "确认收货退款完成")

@app.post("/api/after-sales/<as_id>/dispute")
def raise_dispute(as_id):
    user = current_user()
    err = check_role(user, "BUYER")
    if err:
        return err
    doc = db.after_sales.find_one({"_id": as_id})
    if not doc or doc["buyerId"] != user["userId"]:
        return fail(404, "售后单不存在或无权操作")
    if doc["status"] != "REJECTED":
        return fail(409, "仅商家已拒绝的售后单可发起争议复核")
    body = request.get_json() or {}
    updated = db.after_sales.find_one_and_update(
        {"_id": as_id, "status": "REJECTED"},
        {"$set": {"status": "DISPUTED", "disputeReason": body.get("reason", "买家申请平台复核"), "disputedAt": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    return ok(serialize(updated), "已提交平台争议复核")

@app.post("/api/after-sales/<as_id>/operator-review")
def operator_review(as_id):
    user = current_user()
    err = check_role(user, "OPERATOR")
    if err:
        return err
    doc = db.after_sales.find_one({"_id": as_id})
    if not doc:
        return fail(404, "售后单不存在")
    if doc["status"] != "DISPUTED":
        return fail(409, "仅争议中售后单可由平台复核")
    if doc.get("handledBy") == user["userId"]:
        return fail(403, "复核人不得与原经办人相同")
    body = request.get_json() or {}
    overturn = bool(body.get("overturnToApprove", False))
    new_status = "APPROVED_WAITING_RETURN" if overturn else "REJECTED"
    updated = db.after_sales.find_one_and_update(
        {"_id": as_id, "status": "DISPUTED"},
        {"$set": {"status": new_status, "operatorComment": body.get("comment", ""), "reviewedByOperator": user["userId"], "reviewedAt": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    return ok(serialize(updated), "平台复核完成（不立即退款，也不生成第二张售后单）")

# ================== A-FR08 分店跨日对账（S6 核心） ==================
@app.get("/api/reconcile")
def reconcile():
    user = current_user()
    err = check_role(user, "OPERATOR")
    if err:
        return err
    paid_start = parse_iso(request.args.get("paidStart"))
    paid_end = parse_iso(request.args.get("paidEnd"))
    cutoff = parse_iso(request.args.get("cutoff"))
    campus = request.args.get("campus", "").strip()

    q = {"paidAt": {"$gte": paid_start, "$lt": paid_end}}
    if campus:
        q["campus"] = campus
    lines = list(db.order_lines.find(q))

    agg = {}
    line_ids = []
    for l in lines:
        line_ids.append(l["_id"])
        row = agg.setdefault(l["shopId"], {"shopId": l["shopId"], "grossPaidCents": 0, "refundedCents": 0, "lineCount": 0, "refundCount": 0})
        row["grossPaidCents"] += l["paidCents"]
        row["lineCount"] += 1

    if line_ids:
        refunds = list(db.after_sales.find({"lineId": {"$in": line_ids}, "effective": True, "refundedAt": {"$lte": cutoff}}))
        for r in refunds:
            row = agg.setdefault(r["shopId"], {"shopId": r["shopId"], "grossPaidCents": 0, "refundedCents": 0, "lineCount": 0, "refundCount": 0})
            row["refundedCents"] += r["refundCents"]
            row["refundCount"] += 1

    shops = []
    tot_gross = tot_ref = 0
    for shop_id in sorted(agg.keys()):
        row = agg[shop_id]
        row["netCents"] = row["grossPaidCents"] - row["refundedCents"]
        tot_gross += row["grossPaidCents"]
        tot_ref += row["refundedCents"]
        shops.append(row)

    return ok({
        "campus": campus,
        "paidStart": serialize(paid_start),
        "paidEnd": serialize(paid_end),
        "cutoff": serialize(cutoff),
        "totalGrossPaidCents": tot_gross,
        "totalRefundedCents": tot_ref,
        "totalNetCents": tot_gross - tot_ref,
        "shops": shops,
    })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
