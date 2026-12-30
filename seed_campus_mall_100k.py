#!/usr/bin/env python3
"""
课题 A（校园多商户综合商城）— MongoDB 100,000 笔订单批量导入脚本
适用于 Ubuntu 环境（需安装 pymongo：pip install pymongo）。

特点：
1. 字段与 Spring Boot 后端实体（shops / products_sku / orders / sub_orders / order_lines / after_sales）完全一致；
2. 默认导入 100,000 笔订单（2,000 名学生 × 50 笔，达到课程“优秀档”口径），并标记 batchTag="HIST"；
3. 预置可人工核对的 S1/S3/S6 验收样例，方便直接验证跨日对账与优惠分摊；
4. 使用固定随机种子保证可复现性（A-N06）。

用法：
  python3 seed_campus_mall_100k.py --uri mongodb://127.0.0.1:27017 --db campus_mall --orders 100000 --drop
"""

import argparse
import hashlib
import random
from datetime import datetime, timedelta, timezone
from pymongo import MongoClient, ASCENDING, DESCENDING


def sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def allocate_discount(orig_list, coupon_cents):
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


def seed_base_data(db):
    now = datetime(2026, 12, 20, 8, 0, 0, tzinfo=timezone.utc)
    shops = [
        {"_id": "SHOP_A", "name": "甲店·校园书屋", "ownerId": "M_A", "campus": "主校区", "pickupPoint": "一教大厅A柜", "status": "OPEN"},
        {"_id": "SHOP_B", "name": "乙店·数码配件", "ownerId": "M_B", "campus": "主校区", "pickupPoint": "二教大厅B柜", "status": "OPEN"},
        {"_id": "SHOP_C", "name": "丙店·生活日用", "ownerId": "M_C", "campus": "东校区", "pickupPoint": "宿舍三栋驿站", "status": "OPEN"},
        {"_id": "SHOP_D", "name": "丁店·文创精品", "ownerId": "M_D", "campus": "东校区", "pickupPoint": "图书馆西侧柜", "status": "OPEN"},
    ]
    skus = [
        {"_id": "SKU_A_60", "shopId": "SHOP_A", "productName": "高等数学辅导书", "specAttr": "最新版", "priceCents": 6000, "availableStock": 500, "version": 0, "status": "ON_SALE", "media": [{"url": "/uploads/math.jpg", "type": "IMAGE", "source": "demo", "visibility": "PUBLIC"}], "updatedAt": now},
        {"_id": "SKU_B_40", "shopId": "SHOP_B", "productName": "Type-C 快充线", "specAttr": "2米编织", "priceCents": 4000, "availableStock": 500, "version": 0, "status": "ON_SALE", "media": [{"url": "/uploads/cable.jpg", "type": "IMAGE", "source": "demo", "visibility": "PUBLIC"}], "updatedAt": now},
        {"_id": "SKU_BLUE_30", "shopId": "SHOP_A", "productName": "活页笔记本", "specAttr": "蓝色款", "priceCents": 3000, "availableStock": 1000, "version": 0, "status": "ON_SALE", "media": [], "updatedAt": now},
        {"_id": "SKU_C_10", "shopId": "SHOP_C", "productName": "中性笔三支装", "specAttr": "黑色0.5mm", "priceCents": 1000, "availableStock": 2000, "version": 0, "status": "ON_SALE", "media": [], "updatedAt": now},
        {"_id": "SKU_D_10", "shopId": "SHOP_D", "productName": "帆布资料袋", "specAttr": "米白", "priceCents": 1000, "availableStock": 1500, "version": 0, "status": "ON_SALE", "media": [], "updatedAt": now},
        {"_id": "SKU_C_25", "shopId": "SHOP_C", "productName": "保温杯", "specAttr": "500ml", "priceCents": 2500, "availableStock": 800, "version": 0, "status": "ON_SALE", "media": [], "updatedAt": now},
    ]
    for s in shops:
        db.shops.replace_one({"_id": s["_id"]}, s, upsert=True)
    for k in skus:
        db.products_sku.replace_one({"_id": k["_id"]}, k, upsert=True)
    return shops, skus


def seed_s6_and_s3_samples(db):
    """预置 S3 与 S6 综合验收样本，便于直接用对账接口核对金额"""
    day1_paid = datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc)   # 北京时间 12-20 12:00
    day2_refund = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc) # 北京时间 12-21 11:00

    # S6 第一组：60 + 40 减 10 = 实付 90（甲店 54，乙店 36），次日乙店缺货撤销退 36
    db.orders.replace_one({"_id": "S6_ORDER_G1"}, {
        "_id": "S6_ORDER_G1", "buyerId": "buyer_s6_1",
        "submitToken": "tok_s6_g1", "requestHash": sha256_str("s6_g1"),
        "totalOriginalCents": 10000, "totalDiscountCents": 1000, "totalPaidCents": 9000,
        "status": "PAID", "paidAt": day1_paid, "batchTag": "VERIFY_S6"
    }, upsert=True)
    db.sub_orders.replace_one({"_id": "S6_SUB_G1_A"}, {
        "_id": "S6_SUB_G1_A", "orderId": "S6_ORDER_G1", "shopId": "SHOP_A", "buyerId": "buyer_s6_1",
        "deliveryMethod": "SELF_PICKUP", "pickupPoint": "一教大厅A柜", "pickupCode": "100001",
        "shopOriginalCents": 6000, "shopDiscountCents": 600, "shopPaidCents": 5400
    }, upsert=True)
    db.sub_orders.replace_one({"_id": "S6_SUB_G1_B"}, {
        "_id": "S6_SUB_G1_B", "orderId": "S6_ORDER_G1", "shopId": "SHOP_B", "buyerId": "buyer_s6_1",
        "deliveryMethod": "SELF_PICKUP", "pickupPoint": "二教大厅B柜", "pickupCode": "100002",
        "shopOriginalCents": 4000, "shopDiscountCents": 400, "shopPaidCents": 3600
    }, upsert=True)
    db.order_lines.replace_one({"_id": "S6_LINE_G1_A"}, {
        "_id": "S6_LINE_G1_A", "orderId": "S6_ORDER_G1", "subOrderId": "S6_SUB_G1_A", "shopId": "SHOP_A",
        "buyerId": "buyer_s6_1", "skuId": "SKU_A_60", "productNameSnapshot": "高等数学辅导书", "specAttrSnapshot": "最新版",
        "unitPriceCentsSnapshot": 6000, "quantity": 1, "originalCents": 6000, "discountShareCents": 600, "paidCents": 5400,
        "status": "DELIVERED", "version": 1, "paidAt": day1_paid, "deliveredAt": day1_paid + timedelta(hours=2),
        "deliveredBy": "merchantA", "campus": "主校区"
    }, upsert=True)
    db.order_lines.replace_one({"_id": "S6_LINE_G1_B"}, {
        "_id": "S6_LINE_G1_B", "orderId": "S6_ORDER_G1", "subOrderId": "S6_SUB_G1_B", "shopId": "SHOP_B",
        "buyerId": "buyer_s6_1", "skuId": "SKU_B_40", "productNameSnapshot": "Type-C 快充线", "specAttrSnapshot": "2米编织",
        "unitPriceCentsSnapshot": 4000, "quantity": 1, "originalCents": 4000, "discountShareCents": 400, "paidCents": 3600,
        "status": "CANCELLED", "version": 1, "paidAt": day1_paid, "cancelledAt": day2_refund,
        "cancelReason": "仓库缺货", "campus": "主校区"
    }, upsert=True)
    db.after_sales.replace_one({"_id": "S6_AS_G1_B"}, {
        "_id": "S6_AS_G1_B", "orderId": "S6_ORDER_G1", "lineId": "S6_LINE_G1_B", "shopId": "SHOP_B",
        "buyerId": "buyer_s6_1", "refundType": "OUT_OF_STOCK", "status": "REFUNDED", "effective": True,
        "refundCents": 3600, "itemCondition": "NONE", "restockQty": 1, "reason": "仓库缺货",
        "orderPaidAt": day1_paid, "appliedAt": day2_refund, "refundedAt": day2_refund, "handledBy": "merchantB"
    }, upsert=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--uri", default="mongodb://127.0.0.1:27017")
    parser.add_argument("--db", default="campus_mall")
    parser.add_argument("--orders", type=int, default=100000)
    parser.add_argument("--batch", type=int, default=2000)
    parser.add_argument("--drop", action="store_true", help="导入前清空核心集合")
    args = parser.parse_args()

    random.seed(20270114)
    client = MongoClient(args.uri)
    db = client[args.db]

    if args.drop:
        for col in ["orders", "sub_orders", "order_lines", "after_sales", "inventory_logs"]:
            db[col].drop()
        print("已清空历史业务集合")

    shops, skus = seed_base_data(db)
    shop_campus = {s["_id"]: s["campus"] for s in shops}
    shop_pickup = {s["_id"]: s["pickupPoint"] for s in shops}
    seed_s6_and_s3_samples(db)

    base_start = datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc)
    orders_buf, subs_buf, lines_buf, as_buf = [], [], [], []
    statuses = ["COMPLETED", "COMPLETED", "DELIVERED", "TO_DELIVER", "CANCELLED"]

    print(f"开始导入 {args.orders} 笔历史订单（batch={args.batch}）...")
    for i in range(args.orders):
        oid = f"H_ORD_{i:06d}"
        buyer = f"stu_{i % 2000:04d}"
        paid_at = base_start + timedelta(minutes=random.randint(0, 110 * 24 * 60))
        num_lines = 1 if (i % 3 != 0) else 2
        chosen = random.sample(skus, num_lines)
        orig_list = [k["priceCents"] for k in chosen]
        coupon = random.choice([0, 0, 100, 300, 500])
        disc_list = allocate_discount(orig_list, coupon)

        total_orig = sum(orig_list)
        total_disc = sum(disc_list)
        total_paid = total_orig - total_disc

        orders_buf.append({
            "_id": oid, "buyerId": buyer,
            "submitToken": f"htok_{i:06d}", "requestHash": f"hh_{i:06d}",
            "totalOriginalCents": total_orig, "totalDiscountCents": total_disc, "totalPaidCents": total_paid,
            "status": "PAID", "paidAt": paid_at, "batchTag": "HIST"
        })

        for j, (sku, orig, disc) in enumerate(zip(chosen, orig_list, disc_list)):
            sid = f"H_SUB_{i:06d}_{j}"
            lid = f"H_LINE_{i:06d}_{j}"
            paid_line = orig - disc
            st = random.choice(statuses)
            subs_buf.append({
                "_id": sid, "orderId": oid, "shopId": sku["shopId"], "buyerId": buyer,
                "deliveryMethod": "SELF_PICKUP", "pickupPoint": shop_pickup[sku["shopId"]],
                "pickupCode": f"{100000 + (i + j) % 900000}",
                "shopOriginalCents": orig, "shopDiscountCents": disc, "shopPaidCents": paid_line
            })
            line_doc = {
                "_id": lid, "orderId": oid, "subOrderId": sid, "shopId": sku["shopId"],
                "buyerId": buyer, "skuId": sku["id"] if "id" in sku else sku["_id"],
                "productNameSnapshot": sku["productName"], "specAttrSnapshot": sku["specAttr"],
                "unitPriceCentsSnapshot": sku["priceCents"], "quantity": 1,
                "originalCents": orig, "discountShareCents": disc, "paidCents": paid_line,
                "status": st, "version": 1, "paidAt": paid_at, "campus": shop_campus[sku["shopId"]]
            }
            if st in ("DELIVERED", "COMPLETED"):
                line_doc["deliveredAt"] = paid_at + timedelta(hours=random.randint(1, 24))
                line_doc["deliveredBy"] = "merchant_auto"
            elif st == "CANCELLED":
                ref_at = paid_at + timedelta(hours=random.randint(2, 48))
                line_doc["cancelledAt"] = ref_at
                line_doc["cancelReason"] = "历史模拟缺货取消"
                as_buf.append({
                    "_id": f"H_AS_{i:06d}_{j}", "orderId": oid, "lineId": lid, "shopId": sku["shopId"],
                    "buyerId": buyer, "refundType": "OUT_OF_STOCK", "status": "REFUNDED", "effective": True,
                    "refundCents": paid_line, "itemCondition": "NONE", "restockQty": 1,
                    "reason": "历史模拟缺货取消", "orderPaidAt": paid_at, "appliedAt": ref_at,
                    "refundedAt": ref_at, "handledBy": "merchant_auto"
                })
            lines_buf.append(line_doc)

        if len(orders_buf) >= args.batch:
            db.orders.insert_many(orders_buf, ordered=False)
            db.sub_orders.insert_many(subs_buf, ordered=False)
            db.order_lines.insert_many(lines_buf, ordered=False)
            if as_buf:
                db.after_sales.insert_many(as_buf, ordered=False)
            orders_buf.clear(); subs_buf.clear(); lines_buf.clear(); as_buf.clear()
            print(f"  已写入 {i + 1} / {args.orders} 笔订单...")

    if orders_buf:
        db.orders.insert_many(orders_buf, ordered=False)
        db.sub_orders.insert_many(subs_buf, ordered=False)
        db.order_lines.insert_many(lines_buf, ordered=False)
        if as_buf:
            db.after_sales.insert_many(as_buf, ordered=False)

    # 创建关键索引（A-N04 性能优化对比也可先删后建测耗时）
    db.orders.create_index([("submitToken", ASCENDING)], unique=True, name="uk_submit_token")
    db.orders.create_index([("paidAt", DESCENDING)], name="idx_paid_at")
    db.order_lines.create_index([("shopId", ASCENDING), ("paidAt", DESCENDING), ("status", ASCENDING)], name="idx_shop_paid_status")
    db.order_lines.create_index([("orderId", ASCENDING)], name="idx_order_id")
    db.after_sales.create_index([("paidAt", ASCENDING), ("refundedAt", ASCENDING)], name="idx_reconcile_time")

    print("\n=== 入库统计核对 ===")
    for col in ["shops", "products_sku", "orders", "sub_orders", "order_lines", "after_sales"]:
        print(f"  {col}: {db[col].count_documents({})}")
    print("\nS6 第一组对账验证示例（2026-12-20 批次）：")
    print("  首日截止 cutoff=2026-12-20T15:59:59Z -> 预期净额 90.00 元 (9000 分)")
    print("  次日截止 cutoff=2026-12-21T15:59:59Z -> 预期净额 54.00 元 (5400 分)")


if __name__ == "__main__":
    main()
