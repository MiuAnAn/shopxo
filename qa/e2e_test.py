#!/usr/bin/env python
"""ShopXO Django 重构版 —— 独立验证套件（测试工程师编写，用于补充自带 smoke_test）。

覆盖：注册登录、商品浏览、购物车、下单、支付回调、后台管理与发货、权限与安全。
运行：/home/trae/venv-shopxo/bin/python /tmp/shopxo_e2e_test.py
依赖已初始化数据库（migrate + import_shopxo + seed_demo）。
"""
from __future__ import annotations

import hashlib
import json
import random
import sys
import time
import traceback

BASE = "/workspace/shopxo-p2vfrbx6"
sys.path.insert(0, BASE)

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "shopxo.settings")

import django

django.setup()

from django.test import Client  # noqa: E402
from django.test.utils import setup_test_environment  # noqa: E402

from apps.adminpanel.models import Admin  # noqa: E402
from apps.cart.models import Cart  # noqa: E402
from apps.goods.models import (  # noqa: E402
    Goods,
    GoodsCategory,
    GoodsSpecBase,
    GoodsSpecValue,
)
from apps.order.models import (  # noqa: E402
    Order,
    OrderAddress,
    OrderDetail,
    OrderExpress,
    OrderGoodsInventoryLog,
    OrderStatusHistory,
    PayLog,
    Payment,
)
from apps.user.models import Message, User, UserAddress  # noqa: E402
from services import config as config_service  # noqa: E402

setup_test_environment()

RESULTS = []
_GROUP = ""
SUFFIX = f"{int(time.time())}{random.randint(100, 999)}"


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append({"group": _GROUP, "name": name, "ok": ok, "detail": str(detail)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + f"{_GROUP} | {name}" + (f" | {detail}" if detail else ""), flush=True)
    return ok


def run(group, fn):
    global _GROUP
    _GROUP = group
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        RESULTS.append({
            "group": group, "name": f"{fn.__name__} 执行异常", "ok": False,
            "detail": f"{type(exc).__name__}: {exc}"[:400],
            "trace": traceback.format_exc()[-2000:],
        })
        print(f"[FAIL] {group} | {fn.__name__} 执行异常: {type(exc).__name__}: {exc}", flush=True)


def new_client():
    return Client()


def login(client, accounts="demo", pwd="123456", path="/user/login/"):
    client.get(path)
    return client.post(path, {"accounts": accounts, "pwd": pwd, "referer": "/user/"})


def admin_login(client, accounts="admin", pwd="shopxo"):
    client.get("/admin/login/")
    return client.post("/admin/login/", {"accounts": accounts, "pwd": pwd})


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
DEMO = User.objects.filter(username="demo").first()
DEMO_ADDR = UserAddress.objects.filter(user_id=DEMO.id).first() if DEMO else None
SINGLE = Goods.objects.filter(is_shelves=1, is_delete_time=0, is_exist_many_spec=0).order_by("id").first()
MULTI = Goods.objects.filter(is_shelves=1, is_delete_time=0, is_exist_many_spec=1).order_by("id").first()
MOCK = Payment.objects.filter(payment="MockPay").first()
CASH = Payment.objects.filter(payment="CashPayment").first()


def basket(client, goods_id, stock=1, spec="[]"):
    return client.post("/cart/add/", {"goods_id": goods_id, "stock": stock, "spec": spec},
                       HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()


def new_user(tag="qa"):
    client = new_client()
    client.get("/user/register/")
    username = f"{tag}{SUFFIX}"
    resp = client.post("/user/register/", {
        "username": username, "pwd": "abc123", "pwd_confirm": "abc123", "referer": "/user/",
    })
    user = User.objects.filter(username=username).first()
    addr = None
    if user:
        addr = UserAddress.objects.create(
            user_id=user.id, alias="测试地址", name="测试收件人", tel="13800000000",
            province=1, city=2, county=3, address="测试路 1 号", is_default=1,
            add_time=int(time.time()), upd_time=int(time.time()),
        )
    return client, user, addr, resp


def place_order(client, goods_id, stock=1, spec="[]", payment_id=None, address_id=None, buy_type="cart"):
    """加购 -> 确认页 -> 下单，返回 (resp, order)。"""
    basket(client, goods_id, stock, spec)
    row = Cart.objects.filter(user_id=client.session["user_id"], goods_id=goods_id).order_by("-id").first()
    client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
    payload = {
        "address_id": address_id if address_id is not None else (DEMO_ADDR.id if DEMO_ADDR else 0),
        "user_note": "自动化测试订单",
    }
    if payment_id is not None:
        payload["payment_id"] = payment_id
    resp = client.post("/order/create/", payload)
    order = Order.objects.order_by("-id").first()
    return resp, order


# ---------------------------------------------------------------------------
# 1. 环境与数据
# ---------------------------------------------------------------------------
def t_env_data():
    alive = Goods.objects.filter(is_delete_time=0).count()
    check("商品数据已导入(28 条)", alive == 28, f"实际 {alive}")
    check("分类数据已导入(766 条)", GoodsCategory.objects.count() == 766, f"实际 {GoodsCategory.objects.count()}")
    from apps.core.models import Region

    check("地区数据已导入(3447 条)", Region.objects.count() == 3447, f"实际 {Region.objects.count()}")
    check("配置表已导入(331 条)", config_service.get("home_seo_site_title") is not None)
    admin = Admin.objects.filter(username="admin").first()
    check("管理员密码沿用 md5(salt+pwd)",
          admin is not None and admin.login_pwd == hashlib.md5(f"{admin.login_salt}shopxo".encode()).hexdigest())
    check("演示用户 demo 存在且密码兼容",
          DEMO is not None and DEMO.pwd == hashlib.md5(f"{DEMO.salt}123456".encode()).hexdigest())
    check("可售单规格商品存在", SINGLE is not None)
    check("可售多规格商品存在", MULTI is not None)
    check("支付方式(MockPay)存在", MOCK is not None)


# ---------------------------------------------------------------------------
# 2. 注册 / 登录
# ---------------------------------------------------------------------------
def t_register_login():
    client = new_client()
    check("注册页可访问", client.get("/user/register/").status_code == 200)

    client, user, addr, resp = new_user("reg")
    check("注册成功并跳转", resp.status_code == 302, getattr(resp, "url", ""))
    check("用户已写入数据库", user is not None)
    if user:
        check("密码存储为 md5(salt+明文)",
              user.pwd == hashlib.md5("abc123".encode()).hexdigest() or
              user.pwd == hashlib.md5(f"{user.salt}abc123".encode()).hexdigest(),
              "salt+md5 校验")
        check("注册后自动登录(用户中心可访问)", client.get("/user/").status_code == 200)

    # 重复账号
    dup = new_client()
    dup.get("/user/register/")
    r = dup.post("/user/register/", {"username": f"reg{SUFFIX}", "pwd": "abc123", "pwd_confirm": "abc123"})
    check("重复账号注册被拒绝", r.status_code == 200 and "帐号已存在" in r.content.decode("utf-8"), "页面提示" if r.status_code == 200 else r.status_code)

    # 两次密码不一致
    c2 = new_client()
    c2.get("/user/register/")
    r = c2.post("/user/register/", {"username": f"pw{SUFFIX}", "pwd": "abc123", "pwd_confirm": "abc124"})
    check("两次密码不一致被拒绝", r.status_code == 200 and "两次密码输入不一致" in r.content.decode("utf-8"))

    # 密码过短
    c3 = new_client()
    c3.get("/user/register/")
    r = c3.post("/user/register/", {"username": f"short{SUFFIX}", "pwd": "123", "pwd_confirm": "123"})
    check("密码长度不足被拒绝", r.status_code == 200 and "密码长度不能小于6位" in r.content.decode("utf-8"))

    # 退出登录
    r = client.get("/user/logout/")
    check("退出登录跳转首页", r.status_code == 302 and r.url == "/", getattr(r, "url", ""))
    check("退出后用户中心需登录", client.get("/user/").status_code == 302)

    # 重新登录
    r = login(client, f"reg{SUFFIX}", "abc123")
    check("新注册账号可正常登录", r.status_code == 302 and client.get("/user/").status_code == 200)

    # 错误密码
    bad = new_client()
    r = login(bad, "demo", "wrong-password")
    check("错误密码登录失败", r.status_code == 200 and "密码错误" in r.content.decode("utf-8"))

    # 不存在账号
    r = login(bad, "no-such-user-xyz", "123456")
    check("不存在账号登录失败", r.status_code == 200 and "帐号不存在" in r.content.decode("utf-8"))

    # 未登录访问用户中心
    anon = new_client()
    r = anon.get("/user/")
    check("未登录访问用户中心跳转登录页",
          r.status_code == 302 and r.url.startswith("/user/login/"), getattr(r, "url", ""))

    # 禁用账号
    if user:
        user.status = 1
        user.save(update_fields=["status"])
        r = login(new_client(), f"reg{SUFFIX}", "abc123")
        check("被禁用账号无法登录", r.status_code == 200 and "帐号已被禁用" in r.content.decode("utf-8"))
        user.status = 0
        user.save(update_fields=["status"])

    # 接口侧注册 / 登录
    api = new_client()
    uname = f"api{SUFFIX}"
    ret = api.post("/api/user/register/", {"username": uname, "pwd": "abc123", "pwd_confirm": "abc123"}).json()
    check("接口注册成功", ret["code"] == 0, ret["msg"])
    check("接口注册后自动登录", api.get("/api/user/info/").json()["code"] == 0)
    api2 = new_client()
    ret = api2.post("/api/user/login/", {"accounts": uname, "pwd": "abc123"}).json()
    check("接口登录成功", ret["code"] == 0, ret["msg"])
    ret = api2.post("/api/user/login/", {"accounts": uname, "pwd": "bad"}).json()
    check("接口错误密码返回业务错误码", ret["code"] != 0, ret["msg"])
    check("接口未登录返回 -100", new_client().get("/api/cart/index/").json()["code"] == -100)


# ---------------------------------------------------------------------------
# 3. 商品浏览
# ---------------------------------------------------------------------------
def t_goods_browse():
    client = new_client()
    r = client.get("/")
    check("首页 200", r.status_code == 200)
    check("首页含商品数据", SINGLE.title[:4] in r.content.decode("utf-8") or "商品" in r.content.decode("utf-8"))
    check("分类页 200", client.get("/category/").status_code == 200)

    cat = GoodsCategory.objects.filter(is_enable=1).exclude(pid=0).first() or GoodsCategory.objects.filter(is_enable=1).first()
    r = client.get(f"/category/{cat.id}/")
    check("分类详情页 200", r.status_code == 200, f"category={cat.name}")
    check("不存在的分类返回 404", client.get("/category/999999/").status_code == 404)

    kw = SINGLE.title[:4]
    r = client.get(f"/search/?keyword={kw}")
    check("搜索命中页 200", r.status_code == 200)
    check("搜索结果包含目标商品", SINGLE.title in r.content.decode("utf-8"), f"keyword={kw}")
    r = client.get("/search/?keyword=zzzz不存在的商品zzzz")
    check("搜索无结果不报错", r.status_code == 200)

    r = client.get(f"/goods/{SINGLE.id}/")
    check("商品详情 200", r.status_code == 200)
    check("详情页展示商品标题", SINGLE.title in r.content.decode("utf-8"))
    check("不存在的商品返回 404", client.get("/goods/999999/").status_code == 404)
    check("品牌页 200", client.get("/brand/").status_code == 200)
    check("文章列表 200", client.get("/article/").status_code == 200)

    # 排序与分页（接口）
    api = new_client()
    data = api.get("/api/goods/list/?page_size=5").json()
    check("接口商品列表分页生效", data["code"] == 0 and len(data["data"]["data"]) == 5, f"total={data['data']['total']}")
    prices = [g["min_price"] for g in api.get("/api/goods/list/?order_by=price&page_size=20").json()["data"]["data"]]
    check("按价格升序排序生效", prices == sorted(prices), str(prices[:5]))
    sales = [g["sales_count"] for g in api.get("/api/goods/list/?order_by=sales&page_size=20").json()["data"]["data"]]
    check("按销量降序排序生效", sales == sorted(sales, reverse=True), str(sales[:5]))
    detail = api.get(f"/api/goods/detail/?id={SINGLE.id}").json()
    check("接口商品详情 200 且含规格", detail["code"] == 0 and detail["data"]["goods"]["title"] == SINGLE.title)
    check("接口商品详情 id 不存在返回业务错误", api.get("/api/goods/detail/?id=999999").json()["code"] != 0)
    check("接口分类树返回", api.get("/api/goods/category/").json()["code"] == 0)

    # 下架商品可见性
    off = Goods.objects.create(title=f"ZZQA下架商品{SUFFIX}", price="1.00", min_price=1, max_price=1,
                               is_shelves=0, is_delete_time=0, inventory=10)
    GoodsSpecBase.objects.create(goods_id=off.id, price=1, original_price=1, inventory=10)
    try:
        ids = [g["id"] for g in api.get("/api/goods/list/?page_size=100").json()["data"]["data"]]
        check("下架商品不出现在列表", off.id not in ids)
        r = client.get(f"/goods/{off.id}/")
        html = r.content.decode("utf-8")
        check("下架商品详情页仍可访问(200)", r.status_code == 200, f"status={r.status_code}")
        check("下架商品详情页应禁用购买按钮(对齐原系统 GoodsBuyButtonList)",
              "加入购物车" not in html and "立即购买" not in html,
              "页面仍展示购买按钮" if "加入购物车" in html else "已禁用")
        shelf_client = new_client()
        login(shelf_client, "demo", "123456")
        ret = basket(shelf_client, off.id, 1)
        check("下架商品不能加入购物车", ret["code"] != 0, ret["msg"])
    finally:
        off.is_delete_time = int(time.time())
        off.save(update_fields=["is_delete_time"])

    # 非法参数容错（输入边界校验）
    for path, label in [("/category/?category_id=abc", "分类页非法 category_id"),
                        ("/brand/?brand_id=abc", "品牌页非法 brand_id"),
                        ("/api/goods/list/?page=abc", "接口非法 page"),
                        ("/api/goods/list/?page_size=abc", "接口非法 page_size"),
                        ("/api/goods/list/?category_id=abc", "接口非法 category_id"),
                        ("/api/goods/list/?min_price=abc", "接口非法 min_price")]:
        try:
            code = client.get(path).status_code
            check(f"{label} 返回 4xx 而非 5xx", 400 <= code < 500, f"status={code}")
        except Exception as exc:  # noqa: BLE001
            check(f"{label} 返回 4xx 而非 5xx", False, f"未捕获异常 {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 4. 购物车
# ---------------------------------------------------------------------------
def t_cart():
    anon = new_client()
    ret = basket(anon, SINGLE.id, 1)
    check("未登录加购被拦截(-100)", ret["code"] == -100, ret["msg"])

    client, user, addr, _ = new_user("cart")
    Cart.objects.filter(user_id=user.id).delete()

    ret = basket(client, SINGLE.id, 2)
    check("加购成功", ret["code"] == 0, ret["msg"])
    row = Cart.objects.filter(user_id=user.id, goods_id=SINGLE.id).first()
    check("加购数量落库", row is not None and row.stock == 2, f"stock={getattr(row, 'stock', None)}")

    ret = basket(client, SINGLE.id, 3)
    row.refresh_from_db()
    check("同商品同规格数量累加", ret["code"] == 0 and row.stock == 5, f"stock={row.stock}")

    base = GoodsSpecBase.objects.filter(goods_id=SINGLE.id).first()
    inv = base.inventory
    ret = basket(client, SINGLE.id, inv + 100)
    check("超过库存加购被拒绝", ret["code"] != 0, ret["msg"])

    ret = basket(client, SINGLE.id, 0)
    check("数量为 0 被拒绝", ret["code"] != 0, ret["msg"])

    ret = basket(client, 999999, 1)
    check("不存在商品加购被拒绝", ret["code"] != 0, ret["msg"])

    # 更新数量
    r = client.post("/cart/stock/", {"id": row.id, "stock": 4}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    row.refresh_from_db()
    check("购物车修改数量生效", r["code"] == 0 and row.stock == 4, f"stock={row.stock}")
    r = client.post("/cart/stock/", {"id": row.id, "stock": inv + 1}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    check("购物车修改数量超库存被拒绝", r["code"] != 0, r["msg"])

    # 价格随规格基础值刷新
    old_price = base.price
    base.price = old_price + 10
    base.save(update_fields=["price"])
    try:
        items = client.get("/api/cart/index/").json()["data"]["data"]
        target = next((i for i in items if i["goods_id"] == SINGLE.id), None)
        check("购物车价格随商品变价刷新", target is not None and abs(target["price"] - (float(old_price) + 10)) < 0.01,
              f"price={target['price'] if target else None}")
    finally:
        base.price = old_price
        base.save(update_fields=["price"])

    # 多规格
    if MULTI:
        ret = basket(client, MULTI.id, 1, "[]")
        check("多规格商品未选规格被拒绝", ret["code"] != 0, ret["msg"])
        mb = GoodsSpecBase.objects.filter(goods_id=MULTI.id).order_by("id").first()
        vals = list(GoodsSpecValue.objects.filter(goods_spec_base_id=mb.id).values_list("value", flat=True))
        good_spec = json.dumps([{"type": "规格", "value": v} for v in vals], ensure_ascii=False)
        ret = basket(client, MULTI.id, 1, good_spec)
        check("多规格商品正确组合可加购", ret["code"] == 0, ret["msg"])
        ret = basket(client, MULTI.id, 1, json.dumps([{"type": "规格", "value": "不存在的规格值"}]))
        check("多规格商品错误组合被拒绝", ret["code"] != 0, ret["msg"])

    # 删除
    ids = ",".join(str(i.id) for i in Cart.objects.filter(user_id=user.id))
    r = client.post("/cart/delete/", {"ids": ids}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    check("购物车删除生效", r["code"] == 0 and Cart.objects.filter(user_id=user.id).count() == 0)

    # 下架商品标记失效
    row = Cart.objects.create(user_id=user.id, goods_id=SINGLE.id, title=SINGLE.title, images=SINGLE.images,
                              price=base.price, original_price=base.original_price, stock=1, spec="",
                              add_time=int(time.time()))
    shelf = SINGLE.is_shelves
    SINGLE.is_shelves = 0
    SINGLE.save(update_fields=["is_shelves"])
    try:
        r = client.get("/cart/")
        check("下架商品在购物车标记失效", r.status_code == 200 and ("已下架" in r.content.decode("utf-8")))
    finally:
        SINGLE.is_shelves = shelf
        SINGLE.save(update_fields=["is_shelves"])
        row.delete()


# ---------------------------------------------------------------------------
# 5. 下单
# ---------------------------------------------------------------------------
def t_order():
    client, user, addr, _ = new_user("order")
    Cart.objects.filter(user_id=user.id).delete()

    # 无地址拦截
    r = client.get(f"/buy/confirm/?buy_type=goods&goods_id={SINGLE.id}&stock=1")
    check("立即购买确认页 200", r.status_code == 200)
    UserAddress.objects.filter(user_id=user.id).delete()
    r = client.post("/order/create/", {"address_id": 0, "payment_id": MOCK.id})
    check("无收货地址下单被拦截", r.status_code == 200 and "请先添加收货地址" in r.content.decode("utf-8"))
    addr = UserAddress.objects.create(user_id=user.id, alias="默认", name="张三", tel="13900000000",
                                      province=1, city=2, county=3, address="测试路 2 号", is_default=1,
                                      add_time=int(time.time()), upd_time=int(time.time()))

    # 缺支付方式
    client.get(f"/buy/confirm/?buy_type=goods&goods_id={SINGLE.id}&stock=1")
    r = client.post("/order/create/", {"address_id": addr.id})
    check("未选支付方式下单被拦截", r.status_code == 200 and "请选择支付方式" in r.content.decode("utf-8"))

    # 正常下单
    Cart.objects.filter(user_id=user.id).delete()
    resp, order = place_order(client, SINGLE.id, 2, "[]", MOCK.id, addr.id)
    check("下单后跳转支付页", resp.status_code == 302 and "/order/pay/" in resp.url, getattr(resp, "url", ""))
    check("订单已创建", order is not None and order.user_id == user.id)
    check("订单初始状态为待付款(1)", order.status == 1, f"status={order.status}")
    check("订单支付状态为待支付(0)", order.pay_status == 0)
    check("订单号格式=14位时间+6位随机", len(order.order_no) == 20 and order.order_no[:14].isdigit(), order.order_no)
    check("订单金额=单价*数量", abs(float(order.total_price) - float(base_price(SINGLE)) * 2) < 0.01,
          f"total={order.total_price}")
    check("购物车下单后已清空", Cart.objects.filter(user_id=user.id).count() == 0)
    check("订单明细数量正确", OrderDetail.objects.filter(order_id=order.id).first().buy_number == 2)
    snap = OrderAddress.objects.filter(order_id=order.id).first()
    check("下单写入地址快照", snap is not None and snap.name == "张三", getattr(snap, "name", None))
    hist = OrderStatusHistory.objects.filter(order_id=order.id)
    check("下单写入状态历史", hist.count() >= 1, f"count={hist.count()}")

    # 库存不足（下单前重新校验）
    Cart.objects.filter(user_id=user.id).delete()
    basket(client, SINGLE.id, 1)
    row = Cart.objects.filter(user_id=user.id, goods_id=SINGLE.id).first()
    client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
    b = GoodsSpecBase.objects.filter(goods_id=SINGLE.id).first()
    real_inv = b.inventory
    b.inventory = 0
    b.save(update_fields=["inventory"])
    try:
        r = client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
        check("库存不足下单被拦截", r.status_code == 200 and "库存不足" in r.content.decode("utf-8"))
    finally:
        b.inventory = real_inv
        b.save(update_fields=["inventory"])
        Cart.objects.filter(user_id=user.id).delete()

    # 0 元订单
    zero = Goods.objects.create(title=f"ZZQA零元商品{SUFFIX}", price="0.00", min_price=0, max_price=0,
                                original_price="0.00", is_shelves=1, is_delete_time=0, inventory=10,
                                is_exist_many_spec=0, inventory_unit="件")
    zb = GoodsSpecBase.objects.create(goods_id=zero.id, price=0, original_price=0, inventory=10, buy_min_number=1)
    try:
        r = client.get(f"/buy/confirm/?buy_type=goods&goods_id={zero.id}&stock=1")
        r = client.post("/order/create/", {"address_id": addr.id})
        zero_order = Order.objects.filter(user_id=user.id).order_by("-id").first()
        check("0 元订单直接进入待发货", zero_order is not None and zero_order.status == 2, f"status={getattr(zero_order, 'status', None)}")
        check("0 元订单标记已支付", zero_order is not None and zero_order.pay_status == 1)
        check("0 元订单跳转支付结果页", r.status_code == 302 and "/order/pay/result/" in r.url, getattr(r, "url", ""))
    finally:
        zero.is_delete_time = int(time.time())
        zero.save(update_fields=["is_delete_time"])

    # 多规格商品下单：规格快照写入明细
    if MULTI:
        Cart.objects.filter(user_id=user.id).delete()
        mb = GoodsSpecBase.objects.filter(goods_id=MULTI.id).order_by("id").first()
        vals = list(GoodsSpecValue.objects.filter(goods_spec_base_id=mb.id).values_list("value", flat=True))
        spec = json.dumps([{"type": "规格", "value": v} for v in vals], ensure_ascii=False)
        basket(client, MULTI.id, 1, spec)
        row = Cart.objects.filter(user_id=user.id, goods_id=MULTI.id).first()
        client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
        r = client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
        mo = Order.objects.filter(user_id=user.id).order_by("-id").first()
        detail = OrderDetail.objects.filter(order_id=mo.id).first()
        check("多规格商品可下单", r.status_code == 302, getattr(r, "url", ""))
        check("订单明细保留规格快照", detail is not None and detail.spec and detail.spec != "",
              getattr(detail, "spec", None))
        check("多规格订单金额=规格价", mo is not None and abs(float(mo.total_price) - float(mb.price)) < 0.01,
              f"total={getattr(mo, 'total_price', None)}, spec_price={mb.price}")
        check("支付结果页可访问", client.get(f"/order/pay/result/?order_id={mo.id}").status_code == 200)

    # 已知风险：下单阶段不锁库存（扣减规则=支付成功），同一件库存可被多单占用
    one = Goods.objects.create(title=f"ZZQA限量商品{SUFFIX}", price="9.90", min_price=9.9, max_price=9.9,
                               is_shelves=1, is_delete_time=0, inventory=1, is_exist_many_spec=0)
    ob = GoodsSpecBase.objects.create(goods_id=one.id, price=9.9, original_price=9.9, inventory=1, buy_min_number=1)
    try:
        created = []
        for _ in range(2):
            Cart.objects.filter(user_id=user.id).delete()
            basket(client, one.id, 1)
            row = Cart.objects.filter(user_id=user.id, goods_id=one.id).first()
            client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
            client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
            created.append(Order.objects.order_by("-id").first())
        both_unpaid = all(o and o.status == 1 for o in created)
        for o in created:
            client.post(f"/order/pay/{o.id}/", {"payment_id": MOCK.id})
            pl = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
            client.post(f"/pay/notify/{MOCK.payment}/", {"log_no": pl.log_no, "trade_no": "MOCKOVER"})
        ob.refresh_from_db()
        paid = [Order.objects.get(id=o.id).status for o in created]
        check("【已知风险】库存=1 时仍可创建 2 笔待付款订单", both_unpaid, "下单不锁定/预占库存")
        check("【已知风险】2 笔订单均可支付成功且库存被压到 0",
              paid == [2, 2] and ob.inventory == 0, f"库存={ob.inventory}, 状态={paid}（超卖 1 件）")
    finally:
        one.is_delete_time = int(time.time())
        one.save(update_fields=["is_delete_time"])

    return client, user, addr


def t_user_center():
    """用户中心：地址管理、收藏、订单列表筛选。"""
    client, user, addr, _ = new_user("uc")
    check("地址列表页 200", client.get("/user/address/").status_code == 200)
    r = client.post("/user/address/save/", {"name": "李四", "tel": "13700000000", "alias": "公司",
                                            "province": 1, "city": 2, "county": 3,
                                            "address": "另一条路 3 号", "is_default": "1"})
    check("新增地址成功", r.status_code == 302)
    new_addr = UserAddress.objects.filter(user_id=user.id, name="李四").first()
    check("新增地址落库且为默认", new_addr is not None and new_addr.is_default == 1)
    check("默认地址唯一", UserAddress.objects.filter(user_id=user.id, is_default=1).count() == 1)
    r = client.post("/user/address/save/", {"id": new_addr.id, "name": "李四改", "tel": "13700000001",
                                            "province": 1, "city": 2, "county": 3, "address": "改后地址"})
    new_addr.refresh_from_db()
    check("编辑地址生效", new_addr.name == "李四改" and new_addr.tel == "13700000001")
    r = client.post("/user/address/delete/", {"id": new_addr.id})
    check("删除地址生效", not UserAddress.objects.filter(id=new_addr.id).exists())
    r = client.post("/user/address/save/", {"name": "", "tel": "", "address": ""})
    check("必填项缺失保存地址被拒绝", r.status_code == 302 and UserAddress.objects.filter(user_id=user.id).count() == 1)

    # 收藏
    ret = client.post("/user/favor/toggle/", {"goods_id": SINGLE.id}).json()
    check("收藏商品成功", ret["code"] == 0 and ret["data"]["is_favor"] == 1, ret["msg"])
    check("收藏列表 200", client.get("/user/favor/").status_code == 200)
    ret = client.post("/user/favor/toggle/", {"goods_id": SINGLE.id}).json()
    check("取消收藏成功", ret["code"] == 0 and ret["data"]["is_favor"] == 0)

    # 订单列表与状态筛选
    check("订单列表页 200", client.get("/user/orders/").status_code == 200)
    check("订单列表按状态筛选 200", client.get("/user/orders/?status=1").status_code == 200)
    check("消息中心 200", client.get("/user/message/").status_code == 200)
    check("资料页 200", client.get("/user/profile/").status_code == 200)
    check("改密页 200", client.get("/user/password/").status_code == 200)
    check("错误原密码改密被拒绝",
          "原密码错误" in client.post("/user/password/", {"old_pwd": "wrong", "new_pwd": "abcdef",
                                                          "confirm_pwd": "abcdef"}).content.decode("utf-8"))


def base_price(goods):
    b = GoodsSpecBase.objects.filter(goods_id=goods.id).order_by("id").first()
    return b.price if b else 0


# ---------------------------------------------------------------------------
# 6. 支付回调
# ---------------------------------------------------------------------------
def t_pay():
    client, user, addr, _ = new_user("pay")
    Cart.objects.filter(user_id=user.id).delete()
    resp, order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    check("待支付订单创建成功", order is not None and order.status == 1)

    r = client.get(f"/order/pay/{order.id}/")
    check("支付页 200", r.status_code == 200)
    r = client.post(f"/order/pay/{order.id}/", {"payment_id": MOCK.id})
    check("发起支付跳转收银台", r.status_code == 302 and "/pay/gateway/" in r.url, getattr(r, "url", ""))
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    check("支付日志已创建且待支付", pay_log is not None and pay_log.status == 0)
    check("收银台页面 200", client.get(f"/pay/gateway/{pay_log.log_no}/").status_code == 200)

    b = GoodsSpecBase.objects.filter(goods_id=SINGLE.id).first()
    g = Goods.objects.filter(id=SINGLE.id).first()
    inv_before, ginv_before = b.inventory, g.inventory

    r = client.post(f"/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no, "trade_no": f"MOCK{pay_log.log_no}"})
    order.refresh_from_db()
    pay_log.refresh_from_db()
    b.refresh_from_db()
    g.refresh_from_db()
    check("支付回调后跳转结果页", r.status_code == 302, getattr(r, "url", ""))
    check("订单状态变为待发货(2)", order.status == 2, f"status={order.status}")
    check("订单支付状态变为已支付(1)", order.pay_status == 1)
    check("支付日志状态变为已支付(1)", pay_log.status == 1)
    check("支付后规格库存扣减 1", b.inventory == inv_before - 1, f"{inv_before} -> {b.inventory}")
    check("支付后商品总库存同步扣减", g.inventory == ginv_before - 1, f"{ginv_before} -> {g.inventory}")
    check("支付写入库存变更日志", OrderGoodsInventoryLog.objects.filter(order_id=order.id).exists())
    check("支付成功写入站内消息", Message.objects.filter(user_id=user.id, title__contains="支付").exists())
    check("支付写入状态历史", OrderStatusHistory.objects.filter(order_id=order.id, new_status="2").exists())

    # 幂等：重复回调
    ret = client.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no, "trade_no": "DUP"}).json()
    b.refresh_from_db()
    order.refresh_from_db()
    check("重复回调返回成功(幂等)", ret["code"] == 0, ret["msg"])
    check("重复回调不重复扣库存", b.inventory == inv_before - 1, f"inventory={b.inventory}")
    check("重复回调不改变订单状态", order.status == 2 and order.pay_status == 1)

    # 非法 log_no
    ret = client.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": "NOT-EXIST-123"}).json()
    check("非法支付单号回调被拒绝", ret["code"] != 0, ret["msg"])

    # 已支付订单不可再次支付
    ret = client.post(f"/api/pay/index/", {"ids": str(order.id), "payment_id": MOCK.id}).json()
    check("已支付订单不能重复发起支付", ret["code"] != 0, ret["msg"])

    return client, user, addr, order


# ---------------------------------------------------------------------------
# 7. 后台管理与发货
# ---------------------------------------------------------------------------
def t_admin():
    anon = new_client()
    r = anon.get("/admin/")
    check("未登录访问后台跳转登录", r.status_code == 302 and r.url.startswith("/admin/login"), getattr(r, "url", ""))

    bad = new_client()
    r = admin_login(bad, "admin", "wrong")
    check("后台错误密码登录失败", r.status_code == 200 and "密码错误" in r.content.decode("utf-8"))
    r = admin_login(bad, "no-such-admin", "x")
    check("后台不存在账号登录失败", r.status_code == 200 and "管理员帐号不存在" in r.content.decode("utf-8"))

    admin = new_client()
    r = admin_login(admin)
    check("管理员登录成功", r.status_code == 302 and r.url == "/admin/", getattr(r, "url", ""))
    for path, label in [("/admin/", "仪表盘"), ("/admin/goods/", "商品管理"), ("/admin/category/", "分类管理"),
                        ("/admin/brand/", "品牌管理"), ("/admin/order/", "订单管理"), ("/admin/user/", "用户管理"),
                        ("/admin/payment/", "支付方式"), ("/admin/article/", "文章管理"), ("/admin/setting/", "站点设置")]:
        check(f"后台{label}页 200", admin.get(path).status_code == 200)

    # 普通用户不能进后台
    user_client, user, addr, _ = new_user("adm")
    r = user_client.get("/admin/")
    check("普通用户访问后台被拦截", r.status_code == 302 and r.url.startswith("/admin/login"), getattr(r, "url", ""))

    # 未付款订单不能发货
    Cart.objects.filter(user_id=user.id).delete()
    _, unpaid = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    check("待付款订单已生成", unpaid.status == 1)
    admin.post("/admin/order/operate/", {"action": "delivery", "id": unpaid.id, "express_id": 1,
                                         "express_number": "SF0001"})
    unpaid.refresh_from_db()
    check("待付款订单不可发货", unpaid.status == 1 and not OrderExpress.objects.filter(order_id=unpaid.id).exists(),
          f"status={unpaid.status}")

    # 正常链路：下单 -> 支付 -> 发货 -> 收货
    Cart.objects.filter(user_id=user.id).delete()
    _, order = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    user_client.post(f"/order/pay/{order.id}/", {"payment_id": MOCK.id})
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    user_client.post(f"/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no, "trade_no": "MOCKDELIVERY"})
    order.refresh_from_db()
    check("准备发货订单已支付", order.status == 2 and order.pay_status == 1, f"status={order.status}")

    r = admin.get(f"/admin/order/?status=2")
    check("后台订单列表按状态筛选 200", r.status_code == 200 and order.order_no in r.content.decode("utf-8"))
    check("后台订单详情 200", admin.get(f"/admin/order/{order.id}/").status_code == 200)

    b = GoodsSpecBase.objects.filter(goods_id=SINGLE.id).first()
    inv_before = b.inventory
    r = admin.post("/admin/order/operate/", {"action": "delivery", "id": order.id, "express_id": 1,
                                             "express_number": "SF1234567890", "note": "测试发货"})
    order.refresh_from_db()
    check("后台发货成功(待收货 3)", r.status_code == 302 and order.status == 3, f"status={order.status}")
    exp = OrderExpress.objects.filter(order_id=order.id).first()
    check("发货写入快递单", exp is not None and exp.express_number == "SF1234567890")
    check("发货写入状态历史", OrderStatusHistory.objects.filter(order_id=order.id, new_status="3").exists())
    b.refresh_from_db()
    check("发货不重复扣库存(扣减规则=支付)", b.inventory == inv_before, f"{inv_before} -> {b.inventory}")

    # 用户确认收货
    r = user_client.post("/user/order/collect/", {"id": order.id})
    order.refresh_from_db()
    check("用户确认收货成功(已完成 4)", r.status_code == 302 and order.status == 4, f"status={order.status}")

    # 关闭已支付订单 -> 库存回滚
    Cart.objects.filter(user_id=user.id).delete()
    _, order2 = place_order(user_client, SINGLE.id, 2, "[]", MOCK.id, addr.id)
    b.refresh_from_db()
    inv_pay = b.inventory
    user_client.post(f"/order/pay/{order2.id}/", {"payment_id": MOCK.id})
    log2 = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    user_client.post(f"/pay/notify/{MOCK.payment}/", {"log_no": log2.log_no, "trade_no": "MOCKCLOSE"})
    order2.refresh_from_db()
    b.refresh_from_db()
    check("支付后库存扣减 2", b.inventory == inv_pay - 2, f"{inv_pay} -> {b.inventory}")
    admin.post("/admin/order/operate/", {"action": "close", "id": order2.id})
    order2.refresh_from_db()
    b.refresh_from_db()
    check("后台关闭订单成功(6)", order2.status == 6, f"status={order2.status}")
    check("关闭订单回滚库存", b.inventory == inv_pay, f"{b.inventory} vs {inv_pay}")

    # 用户取消未付款订单
    Cart.objects.filter(user_id=user.id).delete()
    _, order3 = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    r = user_client.post("/user/order/cancel/", {"id": order3.id})
    order3.refresh_from_db()
    check("用户取消未付款订单(已取消 5)", r.status_code == 302 and order3.status == 5, f"status={order3.status}")
    r = user_client.post("/user/order/cancel/", {"id": order3.id})
    order3.refresh_from_db()
    check("已取消订单不可重复取消", order3.status == 5)

    # 线下收款确认
    Cart.objects.filter(user_id=user.id).delete()
    _, order4 = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    admin.post("/admin/order/operate/", {"action": "offline_pay", "id": order4.id})
    order4.refresh_from_db()
    check("后台线下收款确认生效", order4.pay_status == 1 and order4.status == 2,
          f"pay_status={order4.pay_status}, status={order4.status}")

    # 商品上下架 / 用户启停 / 支付方式启停
    off = Goods.objects.create(title=f"ZZQA后台商品{SUFFIX}", price="5.00", min_price=5, max_price=5,
                               is_shelves=1, is_delete_time=0, inventory=5)
    GoodsSpecBase.objects.create(goods_id=off.id, price=5, original_price=5, inventory=5)
    try:
        r = admin.post("/admin/goods/status/", {"id": off.id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        off.refresh_from_db()
        check("后台商品上下架切换生效", r["code"] == 0 and off.is_shelves == 0, f"is_shelves={off.is_shelves}")
    finally:
        off.is_delete_time = int(time.time())
        off.save(update_fields=["is_delete_time"])

    r = admin.post("/admin/user/status/", {"id": user.id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    user.refresh_from_db()
    check("后台用户启停生效", r["code"] == 0 and user.status == 1, f"status={user.status}")
    admin.post("/admin/user/status/", {"id": user.id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    user.refresh_from_db()
    check("后台用户恢复启用", user.status == 0, f"status={user.status}")

    r = admin.post("/admin/payment/status/", {"id": MOCK.id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    MOCK.refresh_from_db()
    check("后台支付方式启停生效", r["code"] == 0 and MOCK.is_enable == 0, f"is_enable={MOCK.is_enable}")
    admin.post("/admin/payment/status/", {"id": MOCK.id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    MOCK.refresh_from_db()
    check("后台支付方式恢复启用", MOCK.is_enable == 1)

    # 站点设置保存
    old = config_service.get("home_site_name", "")
    r = admin.post("/admin/setting/", {"home_site_name": f"QASHOP{SUFFIX}"})
    newv = config_service.get("home_site_name", "")
    check("后台站点设置保存生效", newv == f"QASHOP{SUFFIX}", f"{old} -> {newv}")
    config_service.set_value("home_site_name", old)


# ---------------------------------------------------------------------------
# 8. 安全与权限
# ---------------------------------------------------------------------------
def t_security():
    client, user, addr, _ = new_user("sec")
    other = User.objects.filter(username="demo").first()
    other_order = Order.objects.filter(user_id=other.id).order_by("-id").first()

    if other_order:
        r = client.get(f"/user/order/{other_order.id}/")
        check("用户不能查看他人订单", r.status_code == 404, f"status={r.status_code}")
        ret = client.post("/api/order/detail/", {"id": other_order.id}).json()
        check("接口不能查看他人订单", ret["code"] != 0, ret["msg"])

    # CSRF：开启校验后无 token 下单应被拒绝
    strict = Client(enforce_csrf_checks=True)
    r = strict.post("/user/login/", {"accounts": "demo", "pwd": "123456"})
    check("CSRF 校验下无 token 登录被拒绝(403)", r.status_code == 403, f"status={r.status_code}")

    # 未登录调用后台操作接口
    anon = new_client()
    r = anon.post("/admin/order/operate/", {"action": "close", "id": 1})
    check("未登录调用后台操作被拦截", r.status_code == 302 and r.url.startswith("/admin/login"), f"status={r.status_code}")

    # 支付异步回调（第三方服务器直接 POST，无 CSRF token）
    client2, user2, addr2, _ = new_user("cb")
    Cart.objects.filter(user_id=user2.id).delete()
    _, cb_order = place_order(client2, SINGLE.id, 1, "[]", MOCK.id, addr2.id)
    client2.post(f"/order/pay/{cb_order.id}/", {"payment_id": MOCK.id})
    cb_log = PayLog.objects.filter(user_id=user2.id).order_by("-id").first()
    gw = Client(enforce_csrf_checks=True)
    try:
        code = gw.post(f"/pay/notify/{MOCK.payment}/", {"log_no": cb_log.log_no, "trade_no": "SERVERTOX"}).status_code
        check("第三方服务器回调(无 CSRF token)应被接受", code != 403, f"status={code}（README 文档路径 /pay/notify/<payment>/）")
    except Exception as exc:  # noqa: BLE001
        check("第三方服务器回调(无 CSRF token)应被接受", False, f"{type(exc).__name__}: {exc}")
    try:
        ret = gw.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": cb_log.log_no, "trade_no": "SERVERTOX"}).json()
        check("接口路由回调(无 CSRF token)可正常处理", ret["code"] == 0, ret["msg"])
        cb_order.refresh_from_db()
        check("接口路由回调后订单已支付", cb_order.status == 2 and cb_order.pay_status == 1, f"status={cb_order.status}")
    except Exception as exc:  # noqa: BLE001
        check("接口路由回调(无 CSRF token)可正常处理", False, f"{type(exc).__name__}: {exc}")

    # 站点关闭
    old_state = config_service.get("home_site_web_state", "1")
    config_service.set_value("home_site_web_state", "0")
    try:
        r = new_client().get("/")
        check("站点关闭后前台返回 503", r.status_code == 503, f"status={r.status_code}")
        admin = new_client()
        admin_login(admin)
        check("站点关闭后后台仍可访问", admin.get("/admin/").status_code == 200)
    finally:
        config_service.set_value("home_site_web_state", old_state)
    check("站点开关恢复", config_service.get("home_site_web_state", "1") == old_state)

    # 404 / 500 页面
    check("未知路由返回 404", new_client().get("/no-such-page-xyz/").status_code == 404)

    # 接口非法分页参数（同类输入校验问题）
    try:
        code = client.get("/api/order/list/?page=abc").status_code
        check("接口订单列表非法 page 返回 4xx 而非 5xx", 400 <= code < 500, f"status={code}")
    except Exception as exc:  # noqa: BLE001
        check("接口订单列表非法 page 返回 4xx 而非 5xx", False, f"未捕获异常 {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
def cleanup():
    Goods.objects.filter(title__startswith="ZZQA").update(is_delete_time=int(time.time()))
    for u in User.objects.filter(username__startswith="ZZQA"):
        u.is_delete_time = int(time.time())
        u.save(update_fields=["is_delete_time"])


def main():
    if not (DEMO and SINGLE and MOCK):
        print("缺少基础数据，请先执行 migrate + import_shopxo + seed_demo")
        return 1
    print(f"夹具：demo={DEMO.id} 单规格商品={SINGLE.id} 多规格商品={getattr(MULTI, 'id', None)} 支付={MOCK.payment}")
    for group, fn in [
        ("1.环境与数据", t_env_data),
        ("2.注册登录", t_register_login),
        ("3.商品浏览", t_goods_browse),
        ("4.购物车", t_cart),
        ("5.下单", t_order),
        ("6.支付回调", t_pay),
        ("7.后台管理与发货", t_admin),
        ("8.用户中心", t_user_center),
        ("9.安全与权限", t_security),
    ]:
        print("\n" + "=" * 70 + f"\n{group}\n" + "=" * 70, flush=True)
        run(group, fn)

    cleanup()
    total = len(RESULTS)
    fails = [r for r in RESULTS if not r["ok"]]
    print("\n" + "=" * 70)
    print(f"合计 {total} 项，通过 {total - len(fails)}，失败 {len(fails)}")
    for f in fails:
        print(f"  FAIL [{f['group']}] {f['name']} :: {f['detail']}")
    with open("/tmp/shopxo_test_results.json", "w", encoding="utf-8") as fh:
        json.dump(RESULTS, fh, ensure_ascii=False, indent=2)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
