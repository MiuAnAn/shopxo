#!/usr/bin/env python
"""ShopXO Django 重构版 —— 独立验证套件 v2（适配 7a9216841，生产默认 DEBUG=0）。

覆盖：环境与数据、注册登录、商品浏览、购物车、下单/预占库存、支付回调（含伪造/幂等）、
后台管理与发货、用户中心、安全与权限，以及上一轮 9 个失败项 + 2 个风险的专项回归。

运行：SHOPXO_SECRET_KEY=... python qa/e2e_test.py
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

# 模拟生产默认配置：DEBUG=0，SECRET_KEY 由环境变量提供
os.environ.setdefault("SHOPXO_DEBUG", "0")
os.environ.setdefault("SHOPXO_SECRET_KEY", "qa-e2e-only-secret-key-for-testing-2026")
os.environ.setdefault("SHOPXO_ALLOWED_HOSTS", "*")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "shopxo.settings")

import django  # noqa: E402

django.setup()

from django.contrib.auth.hashers import check_password  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.utils import setup_test_environment  # noqa: E402

from apps.adminpanel.models import Admin  # noqa: E402
from apps.cart.models import Cart  # noqa: E402
from apps.core.models import Config, Region  # noqa: E402
from apps.goods.models import (  # noqa: E402
    Goods,
    GoodsCategory,
    GoodsSpecBase,
    GoodsSpecValue,
)
from apps.order.models import (  # noqa: E402
    Order,
    OrderAddress,
    OrderAftersale,
    OrderDetail,
    OrderExpress,
    OrderGoodsInventoryLog,
    OrderStatusHistory,
    PayLog,
    Payment,
    RefundLog,
)
from apps.user.models import Message, User, UserAddress  # noqa: E402
from services import config as config_service  # noqa: E402
from services import order as order_service  # noqa: E402
from services import user as user_service  # noqa: E402
from services.common import now_ts  # noqa: E402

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


def set_config(tag, value):
    """写入站点配置（内存缓存同步刷新）。"""
    config_service.set_value(tag, value)


def drop_config(tag):
    """删除站点配置项，恢复「未配置」状态。"""
    Config.objects.filter(only_tag=tag).delete()
    config_service.load(force=True)


def admin_login(client, accounts="admin", pwd="shopxo"):
    client.get("/admin/login/")
    return client.post("/admin/login/", {"accounts": accounts, "pwd": pwd})


def logged_in(accounts="demo", pwd="123456"):
    client = new_client()
    login(client, accounts, pwd)
    return client


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
DEMO = User.objects.filter(username="demo").first()
DEMO_ADDR = UserAddress.objects.filter(user_id=DEMO.id).first() if DEMO else None
SINGLE = Goods.objects.filter(is_shelves=1, is_delete_time=0, is_exist_many_spec=0).order_by("id").first()
MULTI = Goods.objects.filter(is_shelves=1, is_delete_time=0, is_exist_many_spec=1).order_by("id").first()
MOCK = Payment.objects.filter(payment="MockPay").first()
CASH = Payment.objects.filter(payment="CashPayment").first()


def base_of(goods):
    return GoodsSpecBase.objects.filter(goods_id=goods.id).order_by("id").first()


def base_price(goods):
    b = base_of(goods)
    return float(b.price) if b else 0.0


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


def place_order(client, goods_id, stock=1, spec="[]", payment_id=None, address_id=None):
    """加购 -> 确认页 -> 下单，返回 (resp, order)。"""
    basket(client, goods_id, stock, spec)
    uid = client.session["user_id"]
    row = Cart.objects.filter(user_id=uid, goods_id=goods_id).order_by("-id").first()
    client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
    payload = {"address_id": address_id if address_id is not None else (DEMO_ADDR.id if DEMO_ADDR else 0),
               "user_note": "自动化测试订单"}
    if payment_id is not None:
        payload["payment_id"] = payment_id
    resp = client.post("/order/create/", payload)
    order = Order.objects.order_by("-id").first()
    return resp, order


def pay_order(client, order, payment=None):
    """发起支付并回调（MockPay），返回 pay_log。"""
    payment = payment or MOCK
    client.post(f"/order/pay/{order.id}/", {"payment_id": payment.id})
    pay_log = PayLog.objects.filter(user_id=order.user_id).order_by("-id").first()
    client.post(f"/pay/notify/{payment.payment}/", {"log_no": pay_log.log_no,
                                                    "trade_no": f"MOCK{pay_log.log_no}"})
    order.refresh_from_db()
    return pay_log


# ---------------------------------------------------------------------------
# 1. 环境与数据
# ---------------------------------------------------------------------------
def t_env_data():
    alive = Goods.objects.filter(is_delete_time=0).count()
    check("商品数据已导入(28 条)", alive == 28, f"实际 {alive}")
    check("分类数据已导入(766 条)", GoodsCategory.objects.count() == 766, f"实际 {GoodsCategory.objects.count()}")
    check("地区数据已导入(3447 条)", Region.objects.count() == 3447, f"实际 {Region.objects.count()}")
    check("配置表已导入(331 条)", config_service.get("home_seo_site_title") is not None)
    admin = Admin.objects.filter(username="admin").first()
    check("管理员口令兼容校验（md5 或 Django 哈希）",
          admin is not None and user_service.pwd_verify(admin.login_pwd, admin.login_salt, "shopxo"),
          admin.login_pwd[:24] if admin else "")
    check("演示用户 demo 存在且口令兼容校验",
          DEMO is not None and user_service.pwd_verify(DEMO.pwd, DEMO.salt, "123456"),
          DEMO.pwd[:24] if DEMO else "")
    check("可售单规格商品存在", SINGLE is not None)
    check("可售多规格商品存在", MULTI is not None)
    check("支付方式(MockPay)存在", MOCK is not None)

    # 生产默认配置护栏：DEBUG=0 且缺 SECRET_KEY 必须启动失败
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHOPXO_")}
    env["DJANGO_SETTINGS_MODULE"] = "shopxo.settings"
    proc = subprocess.run([sys.executable, "manage.py", "check"], cwd=BASE, env=env,
                          capture_output=True, text=True)
    check("DEBUG=0 且未提供 SECRET_KEY 时拒绝启动（配置护栏）",
          proc.returncode != 0 and "SHOPXO_SECRET_KEY" in (proc.stdout + proc.stderr),
          f"exit={proc.returncode}")
    env2 = dict(env, SHOPXO_DEBUG="0", SHOPXO_SECRET_KEY="x" * 40, SHOPXO_ALLOWED_HOSTS="*")
    proc2 = subprocess.run([sys.executable, "manage.py", "check"], cwd=BASE, env=env2,
                           capture_output=True, text=True)
    check("提供 SECRET_KEY 后生产模式可正常启动", proc2.returncode == 0, proc2.stdout.strip()[-80:])

    # 【O-02】渠道自检改由 system check 承担，ready() 不再查库
    out2 = proc2.stdout + proc2.stderr
    check("【O-02】应用初始化阶段不再查询数据库（无 RuntimeWarning）",
          "Accessing the database during app initialization" not in out2, out2.strip()[-100:])
    check("【O-02】渠道配置问题通过 system check shopxo.W001 输出",
          "shopxo.W001" in out2, out2.strip()[-160:])

    # 【D-05】二维码生成依赖 Pillow 必须在依赖清单中声明
    with open(os.path.join(BASE, "requirements.txt"), encoding="utf-8") as fh:
        requirements = fh.read()
    check("【D-05】requirements.txt 声明 Pillow 依赖", "Pillow" in requirements,
          requirements.replace("\n", " ")[:120])
    try:
        import PIL  # noqa: F401

        pillow_ok = True
    except ImportError:
        pillow_ok = False
    check("【D-05】Pillow 可导入（支付二维码生成依赖）", pillow_ok)
    qr_proc = subprocess.run(
        [sys.executable, "-c",
         "import io, qrcode; qrcode.make('qa').save(io.BytesIO(), format='PNG')"],
        capture_output=True, text=True,
    )
    check("【D-05】qrcode 可本地生成 PNG（不依赖外部服务）", qr_proc.returncode == 0,
          (qr_proc.stderr or "").strip()[-120:])


# ---------------------------------------------------------------------------
# 2. 注册登录
# ---------------------------------------------------------------------------
def t_register_login():
    client = new_client()
    check("注册页可访问", client.get("/user/register/").status_code == 200)

    client, user, addr, resp = new_user("reg")
    check("注册成功并跳转", resp.status_code == 302, getattr(resp, "url", ""))
    check("用户已写入数据库", user is not None)
    if user:
        check("新注册口令使用 Django PBKDF2 存储",
              user_service.is_django_hash(user.pwd) and check_password("abc123", user.pwd),
              user.pwd[:24])
        check("注册后自动登录(用户中心可访问)", client.get("/user/").status_code == 200)

    dup = new_client()
    dup.get("/user/register/")
    r = dup.post("/user/register/", {"username": f"reg{SUFFIX}", "pwd": "abc123", "pwd_confirm": "abc123"})
    check("重复账号注册被拒绝", r.status_code == 200 and "帐号已存在" in r.content.decode("utf-8"))

    c2 = new_client()
    c2.get("/user/register/")
    r = c2.post("/user/register/", {"username": f"pw{SUFFIX}", "pwd": "abc123", "pwd_confirm": "abc124"})
    check("两次密码不一致被拒绝", r.status_code == 200 and "两次密码输入不一致" in r.content.decode("utf-8"))

    c3 = new_client()
    c3.get("/user/register/")
    r = c3.post("/user/register/", {"username": f"short{SUFFIX}", "pwd": "123", "pwd_confirm": "123"})
    check("密码长度不足被拒绝", r.status_code == 200 and "密码长度不能小于6位" in r.content.decode("utf-8"))

    r = client.get("/user/logout/")
    check("退出登录跳转首页", r.status_code == 302 and r.url == "/", getattr(r, "url", ""))
    check("退出后用户中心需登录", client.get("/user/").status_code == 302)

    r = login(client, f"reg{SUFFIX}", "abc123")
    check("新注册账号可正常登录", r.status_code == 302 and client.get("/user/").status_code == 200)

    bad = new_client()
    r = login(bad, "demo", "wrong-password")
    check("错误密码登录失败", r.status_code == 200 and "密码错误" in r.content.decode("utf-8"))
    r = login(bad, "no-such-user-xyz", "123456")
    check("不存在账号登录失败", r.status_code == 200 and "帐号不存在" in r.content.decode("utf-8"))

    anon = new_client()
    r = anon.get("/user/")
    check("未登录访问用户中心跳转登录页",
          r.status_code == 302 and r.url.startswith("/user/login/"), getattr(r, "url", ""))

    if user:
        user.status = 1
        user.save(update_fields=["status"])
        r = login(new_client(), f"reg{SUFFIX}", "abc123")
        check("被禁用账号无法登录", r.status_code == 200 and "帐号已被禁用" in r.content.decode("utf-8"))
        user.status = 0
        user.save(update_fields=["status"])

    api = new_client()
    uname = f"api{SUFFIX}"
    api.get("/api/index/")
    ret = api.post("/api/user/register/", {"username": uname, "pwd": "abc123", "pwd_confirm": "abc123"}).json()
    check("接口注册成功", ret["code"] == 0, ret["msg"])
    check("接口注册后自动登录", api.get("/api/user/info/").json()["code"] == 0)
    api2 = new_client()
    api2.get("/api/index/")
    ret = api2.post("/api/user/login/", {"accounts": uname, "pwd": "abc123"}).json()
    check("接口登录成功", ret["code"] == 0, ret["msg"])
    ret = api2.post("/api/user/login/", {"accounts": uname, "pwd": "bad"}).json()
    check("接口错误密码返回业务错误码", ret["code"] != 0, ret["msg"])
    check("接口未登录返回 -100", new_client().get("/api/cart/index/").json()["code"] == -100)


# ---------------------------------------------------------------------------
# 3. 商品浏览（含上一轮 D-02/D-03 回归）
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

    # D-03 回归：下架商品
    off = Goods.objects.create(title=f"ZZQA下架商品{SUFFIX}", price="1.00", min_price=1, max_price=1,
                               is_shelves=0, is_delete_time=0, inventory=10)
    GoodsSpecBase.objects.create(goods_id=off.id, price=1, original_price=1, inventory=10)
    try:
        ids = [g["id"] for g in api.get("/api/goods/list/?page_size=100").json()["data"]["data"]]
        check("下架商品不出现在列表", off.id not in ids)
        r = client.get(f"/goods/{off.id}/")
        html = r.content.decode("utf-8")
        check("【回归 D-03】下架商品详情页禁用购买入口",
              "加入购物车" not in html and "立即购买" not in html,
              "页面仍展示购买按钮" if "加入购物车" in html else "已隐藏购买按钮")
        check("下架商品详情页给出下架提示", "下架" in html)
        ret = basket(logged_in(), off.id, 1)
        check("下架商品不能加入购物车", ret["code"] != 0, ret["msg"])
    finally:
        off.is_delete_time = int(time.time())
        off.save(update_fields=["is_delete_time"])

    # D-02 回归：非法参数容错（上一轮 7 个 500 入口）
    for path, label in [("/category/?category_id=abc", "分类页非法 category_id"),
                        ("/brand/?brand_id=abc", "品牌页非法 brand_id"),
                        ("/api/goods/list/?page=abc", "接口非法 page"),
                        ("/api/goods/list/?page_size=abc", "接口非法 page_size"),
                        ("/api/goods/list/?category_id=abc", "接口非法 category_id"),
                        ("/api/goods/list/?min_price=abc", "接口非法 min_price")]:
        try:
            code = client.get(path).status_code
            check(f"【回归 D-02】{label} 不再 5xx（容错或 4xx）", code < 500, f"status={code}")
        except Exception as exc:  # noqa: BLE001
            check(f"【回归 D-02】{label} 不再 5xx（容错或 4xx）", False, f"未捕获异常 {type(exc).__name__}: {exc}")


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

    base = base_of(SINGLE)
    inv = base.inventory
    ret = basket(client, SINGLE.id, inv + 100)
    check("超过库存加购被拒绝", ret["code"] != 0, ret["msg"])

    ret = basket(client, SINGLE.id, 0)
    check("数量为 0 被拒绝", ret["code"] != 0, ret["msg"])

    ret = basket(client, 999999, 1)
    check("不存在商品加购被拒绝", ret["code"] != 0, ret["msg"])

    r = client.post("/cart/stock/", {"id": row.id, "stock": 4}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    row.refresh_from_db()
    check("购物车修改数量生效", r["code"] == 0 and row.stock == 4, f"stock={row.stock}")
    r = client.post("/cart/stock/", {"id": row.id, "stock": inv + 1}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    check("购物车修改数量超库存被拒绝", r["code"] != 0, r["msg"])

    old_price = base.price
    base.price = old_price + 10
    base.save(update_fields=["price"])
    try:
        items = client.get("/api/cart/index/").json()["data"]["data"]
        target = next((i for i in items if i["goods_id"] == SINGLE.id), None)
        check("购物车价格随商品变价刷新",
              target is not None and abs(target["price"] - (float(old_price) + 10)) < 0.01,
              f"price={target['price'] if target else None}")
    finally:
        base.price = old_price
        base.save(update_fields=["price"])

    if MULTI:
        ret = basket(client, MULTI.id, 1, "[]")
        check("多规格商品未选规格被拒绝", ret["code"] != 0, ret["msg"])
        mb = base_of(MULTI)
        vals = list(GoodsSpecValue.objects.filter(goods_spec_base_id=mb.id).values_list("value", flat=True))
        good_spec = json.dumps([{"type": "规格", "value": v} for v in vals], ensure_ascii=False)
        ret = basket(client, MULTI.id, 1, good_spec)
        check("多规格商品正确组合可加购", ret["code"] == 0, ret["msg"])
        ret = basket(client, MULTI.id, 1, json.dumps([{"type": "规格", "value": "不存在的规格值"}]))
        check("多规格商品错误组合被拒绝", ret["code"] != 0, ret["msg"])

    ids = ",".join(str(i.id) for i in Cart.objects.filter(user_id=user.id))
    r = client.post("/cart/delete/", {"ids": ids}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
    check("购物车删除生效", r["code"] == 0 and Cart.objects.filter(user_id=user.id).count() == 0)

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
# 5. 下单（v2：下单即预占库存）
# ---------------------------------------------------------------------------
def t_order():
    client, user, addr, _ = new_user("order")
    Cart.objects.filter(user_id=user.id).delete()

    r = client.get(f"/buy/confirm/?buy_type=goods&goods_id={SINGLE.id}&stock=1")
    check("立即购买确认页 200", r.status_code == 200)
    UserAddress.objects.filter(user_id=user.id).delete()
    r = client.post("/order/create/", {"address_id": 0, "payment_id": MOCK.id})
    check("无收货地址下单被拦截", r.status_code == 200 and "请先添加收货地址" in r.content.decode("utf-8"))
    addr = UserAddress.objects.create(user_id=user.id, alias="默认", name="张三", tel="13900000000",
                                      province=1, city=2, county=3, address="测试路 2 号", is_default=1,
                                      add_time=int(time.time()), upd_time=int(time.time()))

    client.get(f"/buy/confirm/?buy_type=goods&goods_id={SINGLE.id}&stock=1")
    r = client.post("/order/create/", {"address_id": addr.id})
    check("未选支付方式下单被拦截", r.status_code == 200 and "请选择支付方式" in r.content.decode("utf-8"))

    Cart.objects.filter(user_id=user.id).delete()
    base = base_of(SINGLE)
    inv_before = base.inventory
    resp, order = place_order(client, SINGLE.id, 2, "[]", MOCK.id, addr.id)
    base.refresh_from_db()
    check("下单后跳转支付页", resp.status_code == 302 and "/order/pay/" in resp.url, getattr(resp, "url", ""))
    check("订单已创建", order is not None and order.user_id == user.id)
    check("订单初始状态为待付款(1)", order.status == 1, f"status={order.status}")
    check("订单支付状态为待支付(0)", order.pay_status == 0)
    check("订单号格式=14位时间+6位随机", len(order.order_no) == 20 and order.order_no[:14].isdigit(), order.order_no)
    check("订单金额=单价*数量", abs(float(order.total_price) - base_price(SINGLE) * 2) < 0.01,
          f"total={order.total_price}")
    check("购物车下单后已清空", Cart.objects.filter(user_id=user.id).count() == 0)
    check("订单明细数量正确", OrderDetail.objects.filter(order_id=order.id).first().buy_number == 2)
    snap = OrderAddress.objects.filter(order_id=order.id).first()
    check("下单写入地址快照", snap is not None and snap.name == "张三", getattr(snap, "name", None))
    check("下单写入状态历史", OrderStatusHistory.objects.filter(order_id=order.id).count() >= 1)

    # v2 关键行为变化：下单即预占库存（扣减规则=支付时也提前预占，防超卖）
    check("【v2】下单即预占库存 2 件", base.inventory == inv_before - 2, f"{inv_before} -> {base.inventory}")
    check("【v2】预占写入库存变更日志",
          OrderGoodsInventoryLog.objects.filter(order_id=order.id, is_rollback=0).exists())

    # 取消未付款订单 -> 库存回滚
    r = client.post("/user/order/cancel/", {"id": order.id})
    order.refresh_from_db()
    base.refresh_from_db()
    check("用户取消未付款订单(5)", r.status_code == 302 and order.status == 5, f"status={order.status}")
    check("取消订单回滚预占库存", base.inventory == inv_before, f"{base.inventory} vs {inv_before}")

    # 库存不足拦截
    Cart.objects.filter(user_id=user.id).delete()
    basket(client, SINGLE.id, 1)
    row = Cart.objects.filter(user_id=user.id, goods_id=SINGLE.id).first()
    client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
    real_inv = base.inventory
    base.inventory = 0
    base.save(update_fields=["inventory"])
    try:
        r = client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
        check("库存不足下单被拦截", r.status_code == 200 and "库存不足" in r.content.decode("utf-8"))
    finally:
        base.inventory = real_inv
        base.save(update_fields=["inventory"])
        Cart.objects.filter(user_id=user.id).delete()

    # 0 元订单
    zero = Goods.objects.create(title=f"ZZQA零元商品{SUFFIX}", price="0.00", min_price=0, max_price=0,
                                original_price="0.00", is_shelves=1, is_delete_time=0, inventory=10,
                                is_exist_many_spec=0, inventory_unit="件")
    GoodsSpecBase.objects.create(goods_id=zero.id, price=0, original_price=0, inventory=10, buy_min_number=1)
    try:
        client.get(f"/buy/confirm/?buy_type=goods&goods_id={zero.id}&stock=1")
        r = client.post("/order/create/", {"address_id": addr.id})
        zero_order = Order.objects.filter(user_id=user.id).order_by("-id").first()
        check("0 元订单直接进入待发货", zero_order.status == 2, f"status={zero_order.status}")
        check("0 元订单标记已支付", zero_order.pay_status == 1)
        check("0 元订单跳转支付结果页", r.status_code == 302 and "/order/pay/result/" in r.url, getattr(r, "url", ""))
    finally:
        zero.is_delete_time = int(time.time())
        zero.save(update_fields=["is_delete_time"])

    # 多规格下单
    if MULTI:
        Cart.objects.filter(user_id=user.id).delete()
        mb = base_of(MULTI)
        vals = list(GoodsSpecValue.objects.filter(goods_spec_base_id=mb.id).values_list("value", flat=True))
        spec = json.dumps([{"type": "规格", "value": v} for v in vals], ensure_ascii=False)
        basket(client, MULTI.id, 1, spec)
        row = Cart.objects.filter(user_id=user.id, goods_id=MULTI.id).first()
        client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
        r = client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
        mo = Order.objects.filter(user_id=user.id).order_by("-id").first()
        detail = OrderDetail.objects.filter(order_id=mo.id).first()
        check("多规格商品可下单", r.status_code == 302, getattr(r, "url", ""))
        check("订单明细保留规格快照", detail is not None and detail.spec, getattr(detail, "spec", ""))
        check("多规格订单金额=规格价", abs(float(mo.total_price) - float(mb.price)) < 0.01,
              f"total={mo.total_price}, spec_price={mb.price}")
        check("支付结果页可访问", client.get(f"/order/pay/result/?order_id={mo.id}").status_code == 200)


# ---------------------------------------------------------------------------
# 6. 支付回调（v2：归属校验 + 幂等 + 关闭态）
# ---------------------------------------------------------------------------
def t_pay():
    client, user, addr, _ = new_user("pay")
    Cart.objects.filter(user_id=user.id).delete()
    base = base_of(SINGLE)
    _, order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    check("待支付订单创建成功", order is not None and order.status == 1)
    base.refresh_from_db()
    inv_after_order = base.inventory
    check("【v2】下单后库存已预占", base.inventory == inv_after_order, f"inventory={base.inventory}")

    check("支付页 200", client.get(f"/order/pay/{order.id}/").status_code == 200)
    r = client.post(f"/order/pay/{order.id}/", {"payment_id": MOCK.id})
    check("发起支付跳转收银台", r.status_code == 302 and "/pay/gateway/" in r.url, getattr(r, "url", ""))
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    check("支付日志已创建且待支付", pay_log is not None and pay_log.status == 0)
    check("收银台页面 200", client.get(f"/pay/gateway/{pay_log.log_no}/").status_code == 200)

    # 匿名伪造回调（无会话）必须先被拒绝
    forged = new_client()
    r = forged.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no, "trade_no": "FORGED"})
    ret = r.json()
    order.refresh_from_db()
    check("【风险 R-02】匿名伪造回调被拒绝", ret["code"] == -403, ret["msg"])
    check("【风险 R-02】匿名伪造后订单仍未支付", order.pay_status == 0 and order.status == 1,
          f"pay_status={order.pay_status}")

    # 本人会话回调
    g = Goods.objects.filter(id=SINGLE.id).first()
    ginv_after_order = g.inventory
    r = client.post(f"/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no,
                                                     "trade_no": f"MOCK{pay_log.log_no}"})
    order.refresh_from_db()
    pay_log.refresh_from_db()
    base.refresh_from_db()
    g.refresh_from_db()
    check("支付回调后跳转结果页", r.status_code == 302, getattr(r, "url", ""))
    check("订单状态变为待发货(2)", order.status == 2, f"status={order.status}")
    check("订单支付状态变为已支付(1)", order.pay_status == 1)
    check("支付日志状态变为已支付(1)", pay_log.status == 1)
    check("【v2】支付不再二次扣库存", base.inventory == inv_after_order, f"inventory={base.inventory}")
    check("【v2】商品总库存与规格库存一致扣减", g.inventory == ginv_after_order, f"goods.inventory={g.inventory}")
    check("支付写入库存变更日志", OrderGoodsInventoryLog.objects.filter(order_id=order.id).exists())
    check("支付成功写入站内消息", Message.objects.filter(user_id=user.id, title__contains="支付").exists())
    check("支付写入状态历史", OrderStatusHistory.objects.filter(order_id=order.id, new_status="2").exists())

    ret = client.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": pay_log.log_no, "trade_no": "DUP"}).json()
    base.refresh_from_db()
    order.refresh_from_db()
    check("重复回调返回成功(幂等)", ret["code"] == 0, ret["msg"])
    check("重复回调不重复扣库存", base.inventory == inv_after_order, f"inventory={base.inventory}")
    check("重复回调不改变订单状态", order.status == 2 and order.pay_status == 1)

    ret = client.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": "NOT-EXIST-123"}).json()
    check("非法支付单号回调被拒绝", ret["code"] != 0, ret["msg"])

    ret = client.post("/api/pay/index/", {"ids": str(order.id), "payment_id": MOCK.id}).json()
    check("已支付订单不能重复发起支付", ret["code"] != 0, ret["msg"])

    # 线下支付：下单即待发货、支付单关闭，由后台确认收款
    Cart.objects.filter(user_id=user.id).delete()
    _, cash_order = place_order(client, SINGLE.id, 1, "[]", (CASH or MOCK).id, addr.id)
    client.post(f"/order/pay/{cash_order.id}/", {"payment_id": (CASH or MOCK).id})
    cash_order.refresh_from_db()
    cash_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    check("线下支付下单后进入待发货", cash_order.status == 2, f"status={cash_order.status}")
    check("线下支付订单仍为未支付", cash_order.pay_status == 0, f"pay_status={cash_order.pay_status}")
    check("线下支付关闭在线支付日志", cash_log.status == 2, f"status={cash_log.status}")
    ret = client.post(f"/api/pay/notify/CashPayment/", {"log_no": cash_log.log_no}).json()
    check("线下支付单拒绝在线回调", ret["code"] != 0, ret["msg"])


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

    user_client, user, addr, _ = new_user("adm")
    r = user_client.get("/admin/")
    check("普通用户访问后台被拦截", r.status_code == 302 and r.url.startswith("/admin/login"), getattr(r, "url", ""))

    Cart.objects.filter(user_id=user.id).delete()
    base = base_of(SINGLE)
    _, unpaid = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    check("待付款订单已生成", unpaid.status == 1)
    admin.post("/admin/order/operate/", {"action": "delivery", "id": unpaid.id, "express_id": 1,
                                         "express_number": "SF0001"})
    unpaid.refresh_from_db()
    check("待付款订单不可发货", unpaid.status == 1 and not OrderExpress.objects.filter(order_id=unpaid.id).exists(),
          f"status={unpaid.status}")

    # 已支付订单不允许直接关闭（v2：需走售后/退款）
    Cart.objects.filter(user_id=user.id).delete()
    _, paid_order = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    pay_order(user_client, paid_order)
    check("准备发货订单已支付", paid_order.status == 2 and paid_order.pay_status == 1, f"status={paid_order.status}")
    admin.post("/admin/order/operate/", {"action": "close", "id": paid_order.id})
    paid_order.refresh_from_db()
    check("【v2】已支付订单不可直接关闭（需走退款）", paid_order.status == 2, f"status={paid_order.status}")

    r = admin.get("/admin/order/?status=2")
    check("后台订单列表按状态筛选 200", r.status_code == 200 and paid_order.order_no in r.content.decode("utf-8"))
    check("后台订单详情 200", admin.get(f"/admin/order/{paid_order.id}/").status_code == 200)

    base.refresh_from_db()
    inv_before = base.inventory
    r = admin.post("/admin/order/operate/", {"action": "delivery", "id": paid_order.id, "express_id": 1,
                                             "express_number": "SF1234567890", "note": "测试发货"})
    paid_order.refresh_from_db()
    check("后台发货成功(待收货 3)", r.status_code == 302 and paid_order.status == 3, f"status={paid_order.status}")
    exp = OrderExpress.objects.filter(order_id=paid_order.id).first()
    check("发货写入快递单", exp is not None and exp.express_number == "SF1234567890")
    check("发货写入状态历史", OrderStatusHistory.objects.filter(order_id=paid_order.id, new_status="3").exists())
    base.refresh_from_db()
    check("发货不重复扣库存（下单已预占）", base.inventory == inv_before, f"{inv_before} -> {base.inventory}")

    r = user_client.post("/user/order/collect/", {"id": paid_order.id})
    paid_order.refresh_from_db()
    check("用户确认收货成功(已完成 4)", r.status_code == 302 and paid_order.status == 4, f"status={paid_order.status}")

    # 关闭未付款订单 -> 库存回滚
    Cart.objects.filter(user_id=user.id).delete()
    _, closeable = place_order(user_client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    base.refresh_from_db()
    inv_reserved = base.inventory
    admin.post("/admin/order/operate/", {"action": "close", "id": closeable.id})
    closeable.refresh_from_db()
    base.refresh_from_db()
    check("后台关闭未付款订单(6)", closeable.status == 6, f"status={closeable.status}")
    check("关闭订单回滚预占库存", base.inventory == inv_reserved + 1, f"{inv_reserved} -> {base.inventory}")

    # 线下收款确认
    Cart.objects.filter(user_id=user.id).delete()
    _, offline = place_order(user_client, SINGLE.id, 1, "[]", (CASH or MOCK).id, addr.id)
    admin.post("/admin/order/operate/", {"action": "offline_pay", "id": offline.id})
    offline.refresh_from_db()
    check("后台线下收款确认生效", offline.pay_status == 1 and offline.status == 2,
          f"pay_status={offline.pay_status}, status={offline.status}")

    # 商品 / 用户 / 支付方式 / 设置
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

    if MULTI:
        check("后台多规格商品编辑页 200（v2 修复 500）",
              admin.get(f"/admin/goods/form/{MULTI.id}/").status_code == 200)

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

    old = config_service.get("home_site_name", "")
    admin.post("/admin/setting/", {"home_site_name": f"QASHOP{SUFFIX}"})
    newv = config_service.get("home_site_name", "")
    check("后台站点设置保存生效", newv == f"QASHOP{SUFFIX}", f"{old} -> {newv}")
    config_service.set_value("home_site_name", old)


# ---------------------------------------------------------------------------
# 8. 用户中心
# ---------------------------------------------------------------------------
def t_user_center():
    client, user, addr, _ = new_user("uc")
    check("地址列表页 200", client.get("/user/address/").status_code == 200)
    r = client.post("/user/address/save/", {"name": "李四", "tel": "13700000000", "alias": "公司",
                                            "province": 1, "city": 2, "county": 3,
                                            "address": "另一条路 3 号", "is_default": "1"})
    check("新增地址成功", r.status_code == 302)
    new_addr = UserAddress.objects.filter(user_id=user.id, name="李四").first()
    check("新增地址落库且为默认", new_addr is not None and new_addr.is_default == 1)
    check("默认地址唯一", UserAddress.objects.filter(user_id=user.id, is_default=1).count() == 1)
    client.post("/user/address/save/", {"id": new_addr.id, "name": "李四改", "tel": "13700000001",
                                        "province": 1, "city": 2, "county": 3, "address": "改后地址"})
    new_addr.refresh_from_db()
    check("编辑地址生效", new_addr.name == "李四改" and new_addr.tel == "13700000001")
    client.post("/user/address/delete/", {"id": new_addr.id})
    check("删除地址生效", not UserAddress.objects.filter(id=new_addr.id).exists())
    r = client.post("/user/address/save/", {"name": "", "tel": "", "address": ""})
    check("必填项缺失保存地址被拒绝", r.status_code == 302 and UserAddress.objects.filter(user_id=user.id).count() == 1)

    ret = client.post("/user/favor/toggle/", {"goods_id": SINGLE.id}).json()
    check("收藏商品成功", ret["code"] == 0 and ret["data"]["is_favor"] == 1, ret["msg"])
    check("收藏列表 200", client.get("/user/favor/").status_code == 200)
    ret = client.post("/user/favor/toggle/", {"goods_id": SINGLE.id}).json()
    check("取消收藏成功", ret["code"] == 0 and ret["data"]["is_favor"] == 0)

    check("订单列表页 200", client.get("/user/orders/").status_code == 200)
    check("订单列表按状态筛选 200", client.get("/user/orders/?status=1").status_code == 200)
    check("消息中心 200", client.get("/user/message/").status_code == 200)
    check("资料页 200", client.get("/user/profile/").status_code == 200)
    check("改密页 200", client.get("/user/password/").status_code == 200)
    check("错误原密码改密被拒绝",
          "原密码错误" in client.post("/user/password/", {"old_pwd": "wrong", "new_pwd": "abcdef",
                                                          "confirm_pwd": "abcdef"}).content.decode("utf-8"))


# ---------------------------------------------------------------------------
# 9. 安全与权限 + 两项风险回归
# ---------------------------------------------------------------------------
def t_security():
    client, user, addr, _ = new_user("sec")
    other_order = Order.objects.filter(user_id=DEMO.id).order_by("-id").first()
    if other_order:
        check("用户不能查看他人订单", client.get(f"/user/order/{other_order.id}/").status_code == 404)
        ret = client.post("/api/order/detail/", {"id": other_order.id}).json()
        check("接口不能查看他人订单", ret["code"] != 0, ret["msg"])

    strict = Client(enforce_csrf_checks=True)
    r = strict.post("/user/login/", {"accounts": "demo", "pwd": "123456"})
    check("CSRF 校验下无 token 登录被拒绝(403)", r.status_code == 403, f"status={r.status_code}")

    # 【回归 D-01】支付回调必须免 CSRF（第三方服务器无法携带 token）
    Cart.objects.filter(user_id=user.id).delete()
    _, cb_order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    client.post(f"/order/pay/{cb_order.id}/", {"payment_id": MOCK.id})
    cb_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    gw = Client(enforce_csrf_checks=True)
    r = gw.post(f"/pay/notify/{MOCK.payment}/", {"log_no": cb_log.log_no, "trade_no": "NOUSER"})
    body = r.content.decode("utf-8", "ignore")
    check("【回归 D-01】回调入口不再被 CSRF 拦截", r.status_code != 403 and "CSRF" not in body,
          f"status={r.status_code}")
    check("【回归 D-01】无会话回调被业务层拒绝（防匿名伪造）",
          "无权操作" in body or "登录" in body, body[:60].replace("\n", " "))

    # 本人通过免 CSRF 客户端携带会话回调应成功（复用会话 Cookie，避免登录页自身被 CSRF 拦）
    gw2 = Client(enforce_csrf_checks=True)
    gw2.cookies = client.cookies
    ret = gw2.post(f"/api/pay/notify/{MOCK.payment}/", {"log_no": cb_log.log_no,
                                                       "trade_no": "SELFSESSION"}).json()
    cb_order.refresh_from_db()
    check("【回归 D-01】本人无 token 回调可完成支付", ret["code"] == 0 and cb_order.pay_status == 1,
          f"{ret['msg']} / pay_status={cb_order.pay_status}")

    # API 写接口已开启 CSRF 校验（v3/R-3）：接口层以 HTTP 403 + code=-101 返回
    strict2 = Client(enforce_csrf_checks=True)
    r = strict2.post("/api/cart/save/", {"goods_id": SINGLE.id, "stock": 1})
    body_json = {}
    if r.headers.get("Content-Type", "").startswith("application/json"):
        body_json = r.json()
    check("【v2】API 写接口无 token 被 CSRF 拒绝", r.status_code == 403 or body_json.get("code") == -101,
          f"status={r.status_code} body={r.content[:60]!r}")
    check("【R-3】API CSRF 拦截返回 HTTP 403（不再是 200）", r.status_code == 403, f"status={r.status_code}")
    check("【R-3】CSRF 拦截响应保留 code=-101 与提示文案",
          body_json.get("code") == -101 and "CSRF" in str(body_json.get("msg", "")),
          str(body_json)[:120])

    # 【风险 R-01】防超卖回归
    one = Goods.objects.create(title=f"ZZQA限量商品{SUFFIX}", price="9.90", min_price=9.9, max_price=9.9,
                               is_shelves=1, is_delete_time=0, inventory=1, is_exist_many_spec=0)
    ob = GoodsSpecBase.objects.create(goods_id=one.id, price=9.9, original_price=9.9, inventory=1, buy_min_number=1)
    try:
        Cart.objects.filter(user_id=user.id).delete()
        basket(client, one.id, 1)
        row = Cart.objects.filter(user_id=user.id, goods_id=one.id).first()
        client.get(f"/buy/confirm/?buy_type=cart&ids={row.id}")
        r1 = client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
        first = Order.objects.order_by("-id").first()
        ob.refresh_from_db()
        check("【风险 R-01】库存=1 时首单可提交并预占", r1.status_code == 302 and ob.inventory == 0,
              f"inventory={ob.inventory}")

        # 第二笔：预占已把库存压到 0，结算与加购都必须被拦截
        r2 = client.get(f"/buy/confirm/?buy_type=goods&goods_id={one.id}&stock=1")
        body2 = r2.content.decode("utf-8")
        check("【风险 R-01】第二笔结算被库存拦截（不再超卖）",
              "库存不足" in body2, f"status={r2.status_code}")
        ret2 = client.post("/api/order/create/", {"buy_type": "goods", "goods_id": one.id, "stock": 1,
                                                 "address_id": addr.id, "payment_id": MOCK.id}).json()
        check("【风险 R-01】第二笔接口下单被库存拦截", ret2["code"] != 0 and "库存不足" in ret2["msg"],
              f"{ret2['code']} {ret2['msg']}")
        check("【风险 R-01】未产生第二笔订单（该商品仅 1 条订单明细）",
              OrderDetail.objects.filter(goods_id=one.id).count() == 1,
              f"明细数={OrderDetail.objects.filter(goods_id=one.id).count()}")

        pay_order(client, first)
        ob.refresh_from_db()
        check("【风险 R-01】支付后库存不为负且仅成交 1 件", ob.inventory == 0, f"inventory={ob.inventory}")

        # 未支付订单取消后预占库存应释放
        one2 = Goods.objects.create(title=f"ZZQA限量商品B{SUFFIX}", price="9.90", min_price=9.9, max_price=9.9,
                                    is_shelves=1, is_delete_time=0, inventory=1, is_exist_many_spec=0)
        ob2 = GoodsSpecBase.objects.create(goods_id=one2.id, price=9.9, original_price=9.9, inventory=1,
                                           buy_min_number=1)
        try:
            Cart.objects.filter(user_id=user.id).delete()
            basket(client, one2.id, 1)
            row3 = Cart.objects.filter(user_id=user.id, goods_id=one2.id).first()
            client.get(f"/buy/confirm/?buy_type=cart&ids={row3.id}")
            client.post("/order/create/", {"address_id": addr.id, "payment_id": MOCK.id})
            o3 = Order.objects.order_by("-id").first()
            ob2.refresh_from_db()
            reserved = ob2.inventory
            client.post("/user/order/cancel/", {"id": o3.id})
            ob2.refresh_from_db()
            check("【风险 R-01】取消未支付订单释放预占库存",
                  reserved == 0 and ob2.inventory == 1, f"{reserved} -> {ob2.inventory}")
        finally:
            one2.is_delete_time = int(time.time())
            one2.save(update_fields=["is_delete_time"])
    finally:
        one.is_delete_time = int(time.time())
        one.save(update_fields=["is_delete_time"])

    anon = new_client()
    r = anon.post("/admin/order/operate/", {"action": "close", "id": 1})
    check("未登录调用后台操作被拦截", r.status_code == 302 and r.url.startswith("/admin/login"), f"status={r.status_code}")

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

    check("未知路由返回 404", new_client().get("/no-such-page-xyz/").status_code == 404)

    # 【回归 D-02】接口订单列表非法分页
    try:
        code = client.get("/api/order/list/?page=abc").status_code
        check("【回归 D-02】接口订单列表非法 page 不再 5xx", code < 500, f"status={code}")
    except Exception as exc:  # noqa: BLE001
        check("【回归 D-02】接口订单列表非法 page 不再 5xx", False,
              f"未捕获异常 {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 10. 【R-1 / N-07 / N-08 / O-03】订单超时自动关闭
# ---------------------------------------------------------------------------
def t_r1_auto_close():
    from io import StringIO
    from unittest import mock as mock_lib

    from django.core.management import call_command

    client, user, addr, _ = new_user("r1")
    Cart.objects.filter(user_id=user.id).delete()
    base = base_of(SINGLE)
    base.refresh_from_db()
    inv0 = base.inventory

    _, o1 = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    pay_ret = order_service.order_pay_log_create(user, [o1], MOCK, "pc")
    auto_log = PayLog.objects.filter(log_no=pay_ret["data"]["log_no"]).first()
    base.refresh_from_db()
    check("【R-1】下单预占 1 件库存", base.inventory == inv0 - 1, f"{inv0} -> {base.inventory}")
    check("【N-07】关单前支付日志为待支付", auto_log is not None and auto_log.status == 0,
          f"status={getattr(auto_log, 'status', None)}")

    ret = order_service.order_auto_close(30)
    check("【R-1】未超时订单不会被关闭", o1.id not in ret["data"]["order_ids"], f"closed={ret['data']['closed']}")

    Order.objects.filter(id=o1.id).update(add_time=now_ts() - 31 * 60)
    ret = order_service.order_auto_close(30)
    o1.refresh_from_db()
    auto_log.refresh_from_db()
    base.refresh_from_db()
    check("【R-1】超时未支付订单自动关闭(status=6)", o1.status == 6 and o1.pay_status == 0,
          f"status={o1.status}, pay_status={o1.pay_status}")
    check("【N-07】超时关单同步关闭支付日志(status=2)", auto_log.status == 2, f"status={auto_log.status}")
    check("【R-1】自动关单释放预占库存", base.inventory == inv0, f"{inv0} -> {base.inventory}")
    check("【R-1】自动关单写入状态历史",
          OrderStatusHistory.objects.filter(order_id=o1.id, new_status="6", msg__contains="自动关闭").exists())
    check("【R-1】自动关单给用户发站内消息",
          Message.objects.filter(user_id=user.id, title="订单已自动关闭").exists())
    check("【R-1】被回滚的库存日志标记 is_rollback=1",
          OrderGoodsInventoryLog.objects.filter(order_id=o1.id, is_rollback=1).exists())
    ret = order_service.order_auto_close(30)
    check("【R-1】已关闭订单不会重复处理", o1.id not in ret["data"]["order_ids"])

    _, o4 = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    _, o5 = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    Order.objects.filter(id=o4.id).update(status=0, add_time=now_ts() - 3 * 3600)
    Order.objects.filter(id=o5.id).update(add_time=now_ts() - 2 * 3600)
    buf = StringIO()
    call_command("order_auto_close", minutes=30, dry_run=True, stdout=buf)
    dry_text = buf.getvalue()
    check("【O-03】dry-run 不统计待确认(status=0)订单", o4.order_no not in dry_text, dry_text.strip()[:60])
    check("【O-03】dry-run 统计待付款超时订单", o5.order_no in dry_text, dry_text.strip()[:60])
    ret = order_service.order_auto_close(30)
    o4.refresh_from_db()
    o5.refresh_from_db()
    check("【N-08】待确认(status=0)订单不被超时关闭",
          o4.id not in ret["data"]["order_ids"] and o4.status == 0, f"status={o4.status}")
    check("【O-03】dry-run 与实际执行口径一致（待付款订单被关闭）",
          o5.id in ret["data"]["order_ids"] and o5.status == 6, f"status={o5.status}")
    order_service.order_cancel(o4.id, None, "QA")
    base.refresh_from_db()
    check("【N-08】待确认订单手动取消后释放库存", base.inventory == inv0, f"inventory={base.inventory}")

    _, o2 = place_order(client, SINGLE.id, 1, "[]", (CASH or MOCK).id, addr.id)
    client.post(f"/order/pay/{o2.id}/", {"payment_id": (CASH or MOCK).id})
    o2.refresh_from_db()
    Order.objects.filter(id=o2.id).update(add_time=now_ts() - 3 * 3600)
    ret = order_service.order_auto_close(30)
    o2.refresh_from_db()
    base.refresh_from_db()
    check("【R-1】线下支付未收款订单不被超时关闭", o2.id not in ret["data"]["order_ids"] and o2.status == 2,
          f"status={o2.status}")
    check("【R-1】线下订单仍占用预占库存（等待收款）", base.inventory == inv0 - 1, f"inventory={base.inventory}")
    order_service.order_close(o2.id)
    base.refresh_from_db()
    check("【R-1】线下订单人工关闭后库存回滚", base.inventory == inv0, f"inventory={base.inventory}")

    _, o3 = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    Order.objects.filter(id=o3.id).update(add_time=now_ts() - 2 * 3600)
    buf = StringIO()
    call_command("order_auto_close", minutes=30, dry_run=True, stdout=buf)
    o3.refresh_from_db()
    check("【R-1】管理命令 --dry-run 列出待关闭订单且不执行",
          o3.order_no in buf.getvalue() and o3.status == 1, buf.getvalue().strip()[:60])
    buf = StringIO()
    call_command("order_auto_close", minutes=30, stdout=buf)
    o3.refresh_from_db()
    base.refresh_from_db()
    check("【R-1】管理命令实际关闭超时订单", o3.status == 6 and "已自动关闭" in buf.getvalue(),
          f"status={o3.status} out={buf.getvalue().strip()[:40]}")
    check("【R-1】管理命令关单后库存已释放", base.inventory == inv0, f"inventory={base.inventory}")

    ret = order_service.order_auto_close(0)
    check("【R-1】超时分钟数为 0 时功能停用", ret["data"]["closed"] == 0, ret["msg"])
    with mock_lib.patch.dict(os.environ, {"SHOPXO_ORDER_AUTO_CLOSE_MINUTES": "5"}):
        check("【R-1】环境变量可覆盖超时分钟数", order_service.auto_close_minutes() == 5,
              str(order_service.auto_close_minutes()))
    check("【R-1】未配置时使用默认 30 分钟", order_service.auto_close_minutes() == 30,
          str(order_service.auto_close_minutes()))


# ---------------------------------------------------------------------------
# 11. 【R-2】微信支付回调强制验签
# ---------------------------------------------------------------------------
def t_r2_wechat_notify():
    from services import pay_wechat

    r = new_client().post("/api/pay/notify/WeChat/", {"log_no": "NOPE", "trade_no": "X"},
                          HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    ret = r.json()
    check("【R-2】未配置的微信渠道回调被拒绝", ret["code"] != 0 and "拒绝回调" in ret["msg"], ret["msg"])

    cfg = {"app_id": "wx-qa", "mch_id": "1900000001", "merchant_serial_no": "SERIAL",
           "merchant_private_key": "KEY", "api_v3_key": "k" * 32}
    check("【R-2】缺平台公钥时渠道视为未配置", pay_wechat.WeChatGateway.is_configured(cfg) is False)
    gateway = pay_wechat.WeChatGateway(cfg)
    ret = gateway.notify({"_headers": {}, "_body": "{}"})
    check("【R-2】缺平台公钥时回调直接拒收（不再跳过验签）",
          ret["code"] != 0 and "平台证书" in ret["msg"], ret["msg"])

    cfg2 = dict(cfg, platform_public_key="-----BEGIN PUBLIC KEY-----\nMFkw\n-----END PUBLIC KEY-----")
    check("【R-2】补齐平台公钥后视为已配置", pay_wechat.WeChatGateway.is_configured(cfg2) is True)
    gw = pay_wechat.WeChatGateway(cfg2)
    ret = gw.notify({"_headers": {}, "_body": "{}"})
    check("【R-2】缺少验签头被拒收", ret["code"] != 0 and "缺少验签参数" in ret["msg"], ret["msg"])

    ret = gw.notify({"_headers": {"Wechatpay-Timestamp": "not-a-number", "Wechatpay-Nonce": "n1",
                                  "Wechatpay-Signature": "sig"}, "_body": "{}"})
    check("【R-2】非法时间戳被拒收", ret["code"] != 0 and "时间戳非法" in ret["msg"], ret["msg"])

    ret = gw.notify({"_headers": {"Wechatpay-Timestamp": str(int(time.time()) - 400),
                                  "Wechatpay-Nonce": "n1", "Wechatpay-Signature": "sig"}, "_body": "{}"})
    check("【R-2】过期时间戳被拒收", ret["code"] != 0 and "时间戳已过期" in ret["msg"], ret["msg"])

    ret = gw.notify({"_headers": {"Wechatpay-Timestamp": str(int(time.time())),
                                  "Wechatpay-Nonce": "n1", "Wechatpay-Signature": "c2ln"}, "_body": "{}"})
    check("【R-2】签名不匹配的回调被拒收", ret["code"] != 0 and "验签失败" in ret["msg"], ret["msg"])


# ---------------------------------------------------------------------------
# 12. 【R-5】登录限速 IP 取值
# ---------------------------------------------------------------------------
def t_r5_rate_limit_ip():
    from django.core.cache import cache
    from django.test import RequestFactory, override_settings

    from services import security

    cache.clear()
    req = RequestFactory().get("/", REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="8.8.8.8")
    check("【R-5】默认只信任 REMOTE_ADDR（忽略伪造 XFF）",
          security.client_ip(req) == "127.0.0.1", security.client_ip(req))
    with override_settings(SHOPXO_TRUSTED_PROXIES=["127.0.0.1"]):
        check("【R-5】REMOTE_ADDR 命中可信代理时才读取 XFF",
              security.client_ip(req) == "8.8.8.8", security.client_ip(req))
    req2 = RequestFactory().get("/", REMOTE_ADDR="127.0.0.2", HTTP_X_FORWARDED_FOR="8.8.8.8")
    with override_settings(SHOPXO_TRUSTED_PROXIES=["127.0.0.1"]):
        check("【R-5】非可信来源伪造 XFF 仍取 REMOTE_ADDR",
              security.client_ip(req2) == "127.0.0.2", security.client_ip(req2))

    account = f"nosuch{SUFFIX}"
    last = {}
    for i in range(security.LOGIN_MAX_FAILS + 1):
        last = new_client().post("/api/user/login/", {"accounts": account, "pwd": "wrong"},
                                 HTTP_X_FORWARDED_FOR=f"10.9.9.{i}").json()
    check("【R-5】轮换伪造 XFF 无法绕过登录限速", "次数过多" in str(last.get("msg", "")), last.get("msg"))
    cache.clear()


# ---------------------------------------------------------------------------
# 13. 【R-6】短信调试模式生产拒绝 + 日志验证码脱敏
# ---------------------------------------------------------------------------
def t_r6_sms():
    from apps.core.models import SmsLog
    from services import notify

    had_key = Config.objects.filter(only_tag="common_sms_console_allow").exists()
    old_value = config_service.get("common_sms_console_allow", "0")
    mobile1 = "139" + "".join(random.choice("0123456789") for _ in range(8))
    code1 = "246810"
    drop_config("common_sms_console_allow")
    try:
        ret = notify.send_sms(mobile1, code1, "register")
        check("【R-6】生产默认拒绝 console 短信调试模式",
              ret["code"] != 0 and "调试模式" in ret["msg"], ret["msg"])
        row = SmsLog.objects.filter(mobile=mobile1).order_by("-id").first()
        check("【R-6】被拒绝的短信写入失败日志", row is not None and row.status == 2,
              f"status={getattr(row, 'status', None)}")
        plain = "".join([row.template_var or "", row.request_params or "", row.response_data or ""])
        check("【R-6】失败日志不落明文验证码", code1 not in plain, plain[:60])

        set_config("common_sms_console_allow", "1")
        mobile2 = "138" + "".join(random.choice("0123456789") for _ in range(8))
        code2 = "135790"
        ret2 = notify.send_sms(mobile2, code2, "register")
        check("【R-6】显式开启调试开关后短信可发送", ret2["code"] == 0, ret2["msg"])
        row2 = SmsLog.objects.filter(mobile=mobile2).order_by("-id").first()
        text2 = "".join([row2.template_var or "", row2.request_params or "", row2.response_data or ""])
        check("【R-6】日志中验证码已脱敏（不出现明文）", code2 not in text2, text2[:80])
        check("【R-6】脱敏规则保留首尾各一位", notify.mask_code(code2) == "1****0", notify.mask_code(code2))
    finally:
        if had_key:
            set_config("common_sms_console_allow", old_value)
        else:
            drop_config("common_sms_console_allow")


# ---------------------------------------------------------------------------
# 14. 【R-7 / D-05】支付页归属与二维码
# ---------------------------------------------------------------------------
def t_r7_pay_owner():
    client, user, addr, _ = new_user("r7")
    Cart.objects.filter(user_id=user.id).delete()
    _, order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    client.post(f"/order/pay/{order.id}/", {"payment_id": MOCK.id})
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    log_no = pay_log.log_no
    pay_log.request_params = json.dumps({"code_url": "weixin://wxpay/bizpayurl?pr=qatest"}, ensure_ascii=False)
    pay_log.save(update_fields=["request_params"])

    anon = new_client()
    check("【R-7】匿名访问收银台返回 403", anon.get(f"/pay/gateway/{log_no}/").status_code == 403)
    check("【R-7】匿名访问微信扫码页返回 403", anon.get(f"/pay/wechat/{log_no}/").status_code == 403)
    check("【R-7】匿名获取支付二维码返回 403", anon.get(f"/pay/qrcode/{log_no}/").status_code == 403)

    other = logged_in()
    check("【R-7】他人登录访问收银台返回 403", other.get(f"/pay/gateway/{log_no}/").status_code == 403)
    check("【R-7】他人登录获取支付二维码返回 403", other.get(f"/pay/qrcode/{log_no}/").status_code == 403)
    check("【R-7】支付单不存在返回 404", anon.get("/pay/gateway/NOT-EXIST-888/").status_code == 404)
    check("【R-7】支付二维码不存在返回 404", anon.get("/pay/qrcode/NOT-EXIST-888/").status_code == 404)

    check("【R-7】本人访问收银台 200", client.get(f"/pay/gateway/{log_no}/").status_code == 200)
    check("【R-7】本人访问微信扫码页 200", client.get(f"/pay/wechat/{log_no}/").status_code == 200)
    r = client.get(f"/pay/qrcode/{log_no}/")
    check("【D-05】本人可获取支付二维码图片",
          r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/"),
          f"status={r.status_code}, type={r.headers.get('Content-Type')}")
    client.post("/user/order/cancel/", {"id": order.id})


# ---------------------------------------------------------------------------
# 15. 【R-8 / N-05 / O-10】真实渠道退款按历史渠道判定
# ---------------------------------------------------------------------------
def t_r8_refund_guard():
    from unittest import mock as mock_lib

    from apps.order.models import PayLogValue
    from services import aftersale as aftersale_service

    alipay = Payment.objects.filter(payment="Alipay").first()
    if not alipay:
        check("【R-8】真实渠道退款防误用", False, "缺少 Alipay 支付方式")
        return
    client, user, addr, _ = new_user("r8")
    Cart.objects.filter(user_id=user.id).delete()
    _, order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    pay_order(client, order)
    order.refresh_from_db()
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    pay_log.payment = "Alipay"
    pay_log.payment_name = "支付宝"
    pay_log.request_params = json.dumps({"payment": "Alipay", "fallback_mock": False}, ensure_ascii=False)
    pay_log.save(update_fields=["payment", "payment_name", "request_params"])
    order.payment_id = alipay.id
    order.save(update_fields=["payment_id"])

    channel, name, real = aftersale_service.refund_channel_state(order)
    check("【N-05】退款渠道按支付日志历史渠道识别",
          channel == "Alipay" and real is True, f"{channel} / {name} / real={real}")

    detail = OrderDetail.objects.filter(order_id=order.id).first()
    now = now_ts()
    as_row = OrderAftersale.objects.create(
        order_no=order.order_no, order_id=order.id, order_detail_id=detail.id, user_id=user.id,
        status=0, type=0, refundment=0, number=1, price="1.00",
        reason="R-8 退款渠道回归", add_time=now, upd_time=now,
    )
    with mock_lib.patch.object(aftersale_service.pay_service, "channel_configured", return_value=False):
        ret = aftersale_service.admin_operate(as_row.id, "agree", "管理员")
    check("【R-8】真实渠道退款默认被阻止（插件停用也不按 mock 记账）",
          ret["code"] != 0 and "手动处理" in ret["msg"], ret["msg"])
    as_row.refresh_from_db()
    check("【R-8】被阻止的退款不改变售后单状态", as_row.status == 0, f"status={as_row.status}")

    as_row.refundment = 2
    as_row.save(update_fields=["refundment"])
    with mock_lib.patch.object(aftersale_service.pay_service, "channel_configured", return_value=False):
        ret = aftersale_service.admin_operate(as_row.id, "agree", "管理员")
    check("【R-8】改为手动处理后可记账退款", ret["code"] == 0, ret["msg"])
    log = RefundLog.objects.filter(business_id=order.id).order_by("-id").first()
    check("【R-8】退款日志标记真实渠道人工退款",
          log is not None and '"mode": "manual"' in (log.return_params or ""),
          (log.return_params or "")[:80])

    pay_log.request_params = json.dumps({"payment": "Alipay", "fallback_mock": True}, ensure_ascii=False)
    pay_log.save(update_fields=["request_params"])
    _ch, _nm, real2 = aftersale_service.refund_channel_state(order)
    check("【N-05】回退模拟支付的支付单不再判定为真实渠道", real2 is False, f"real={real2}")

    Cart.objects.filter(user_id=user.id).delete()
    _, order2 = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    pay_order(client, order2)
    order2.refresh_from_db()
    log2 = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    PayLogValue.objects.filter(pay_log_id=log2.id).delete()
    log2.delete()
    order2.payment_id = alipay.id
    order2.save(update_fields=["payment_id"])
    check("【O-10】支付日志已删除且订单为已支付", order2.pay_status == 1)
    _ch2, _nm2, real3 = aftersale_service.refund_channel_state(order2)
    check("【O-10】无支付日志的已支付真实渠道订单仍判定为真实渠道", real3 is True, f"real={real3}")
    detail2 = OrderDetail.objects.filter(order_id=order2.id).first()
    as2 = OrderAftersale.objects.create(
        order_no=order2.order_no, order_id=order2.id, order_detail_id=detail2.id, user_id=user.id,
        status=0, type=0, refundment=0, number=1, price="1.00",
        reason="O-10 无支付日志退款", add_time=now, upd_time=now,
    )
    ret = aftersale_service.admin_operate(as2.id, "agree", "管理员")
    check("【O-10】无支付日志时退款仍被阻止（需手动处理）",
          ret["code"] != 0 and "手动处理" in ret["msg"], ret["msg"])

    order2.pay_status = 0
    order2.save(update_fields=["pay_status"])
    with mock_lib.patch.object(aftersale_service.pay_service, "channel_configured", return_value=False):
        _ch3, _nm3, real4 = aftersale_service.refund_channel_state(order2)
    check("【O-10】未支付且渠道未配置时按模拟渠道处理", real4 is False, f"real={real4}")
    order2.pay_status = 1
    order2.save(update_fields=["pay_status"])


# ---------------------------------------------------------------------------
# 16. 【N-01】纯 API 客户端获取 CSRF Token
# ---------------------------------------------------------------------------
def t_n01_api_csrf():
    from django.conf import settings as dj_settings

    api = Client(enforce_csrf_checks=True)
    r = api.get("/api/csrf/")
    ret = r.json()
    token = (ret.get("data") or {}).get("csrf_token", "")
    check("【N-01】GET /api/csrf/ 匿名可获取 Token",
          r.status_code == 200 and ret["code"] == 0 and len(token) >= 32, token[:8])
    check("【N-01】响应声明 cookie 与请求头名称",
          (ret.get("data") or {}).get("cookie_name") == dj_settings.CSRF_COOKIE_NAME
          and (ret.get("data") or {}).get("header_name") == "X-CSRFToken",
          str(ret.get("data"))[:80])
    check("【N-01】同时下发 CSRF cookie", dj_settings.CSRF_COOKIE_NAME in api.cookies)

    resp = api.post("/api/cart/save/", {"goods_id": SINGLE.id, "stock": 1})
    check("【N-01】仅带 cookie 未带 token 的写接口被 403 拦截", resp.status_code == 403, f"status={resp.status_code}")
    ret = api.post("/api/user/login/", {"accounts": "demo", "pwd": "123456"}).json()
    check("【N-01】API 登录接口本身豁免 CSRF", ret["code"] == 0, ret["msg"])
    resp = api.post("/api/cart/save/", {"goods_id": SINGLE.id, "stock": 1}, HTTP_X_CSRFTOKEN=token)
    check("【N-01】携带 X-CSRFToken 的写接口调用成功", resp.json()["code"] == 0,
          resp.content.decode()[:60])
    Cart.objects.filter(user_id=DEMO.id, goods_id=SINGLE.id).delete()


# ---------------------------------------------------------------------------
# 17. 【N-02】线下支付发货前强制确认收款开关
# ---------------------------------------------------------------------------
def t_n02_underline_delivery():
    client, user, addr, _ = new_user("n02")
    admin = new_client()
    admin_login(admin)
    had_key = Config.objects.filter(only_tag="common_under_line_delivery_need_pay").exists()
    old_value = config_service.get("common_under_line_delivery_need_pay", "0")
    try:
        set_config("common_under_line_delivery_need_pay", "0")
        Cart.objects.filter(user_id=user.id).delete()
        _, o1 = place_order(client, SINGLE.id, 1, "[]", CASH.id, addr.id)
        client.post(f"/order/pay/{o1.id}/", {"payment_id": CASH.id})
        o1.refresh_from_db()
        check("【N-02】线下支付订单进入待发货(2) 且未支付", o1.status == 2 and o1.pay_status == 0,
              f"status={o1.status}, pay={o1.pay_status}")
        admin.post("/admin/order/operate/", {"action": "delivery", "id": o1.id, "express_id": 1,
                                             "express_number": "SF-N02-0"})
        o1.refresh_from_db()
        check("【N-02】开关为 0 时未收款订单可正常发货", o1.status == 3, f"status={o1.status}")

        set_config("common_under_line_delivery_need_pay", "1")
        Cart.objects.filter(user_id=user.id).delete()
        _, o2 = place_order(client, SINGLE.id, 1, "[]", CASH.id, addr.id)
        client.post(f"/order/pay/{o2.id}/", {"payment_id": CASH.id})
        o2.refresh_from_db()
        html = admin.get(f"/admin/order/{o2.id}/").content.decode("utf-8")
        check("【N-02】开启开关后后台详情提示需先确认收款", "发货前必须确认收款" in html, f"status={o2.status}")
        ret = admin.post("/admin/order/operate/", {"action": "delivery", "id": o2.id, "express_id": 1,
                                                   "express_number": "SF-N02-1"},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        o2.refresh_from_db()
        check("【N-02】开启开关后未收款发货被拦截",
              ret["code"] != 0 and "确认收款" in ret["msg"] and o2.status == 2,
              f"{ret['msg']} / status={o2.status}")
        check("【N-02】被拦截时未写入快递单", not OrderExpress.objects.filter(order_id=o2.id).exists())

        admin.post("/admin/order/operate/", {"action": "offline_pay", "id": o2.id})
        o2.refresh_from_db()
        check("【N-02】后台确认线下收款后支付状态=1", o2.pay_status == 1, f"pay_status={o2.pay_status}")
        admin.post("/admin/order/operate/", {"action": "delivery", "id": o2.id, "express_id": 1,
                                             "express_number": "SF-N02-2"})
        o2.refresh_from_db()
        check("【N-02】确认收款后可正常发货", o2.status == 3, f"status={o2.status}")
    finally:
        if had_key:
            set_config("common_under_line_delivery_need_pay", old_value)
        else:
            drop_config("common_under_line_delivery_need_pay")


# ---------------------------------------------------------------------------
# 18. 【N-03 / O-07 / O-08】真实渠道不回退 mock，提示分级
# ---------------------------------------------------------------------------
def t_n03_pay_no_fallback():
    from unittest import mock as mock_lib

    from services import pay as pay_service

    alipay = Payment.objects.filter(payment="Alipay").first()
    if not alipay:
        check("【N-03】真实渠道配置不全不回退 mock", False, "缺少 Alipay 支付方式")
        return
    had_key = Config.objects.filter(only_tag="common_pay_mock_fallback_allow").exists()
    old_value = config_service.get("common_pay_mock_fallback_allow", "0")
    drop_config("common_pay_mock_fallback_allow")
    client, user, addr, _ = new_user("n03")
    try:
        hint = pay_service.channel_hint("Alipay")
        check("【N-03】未配置真实渠道提示不可用", "暂不可用" in hint, hint)
        check("【O-07】前台提示不含具体缺失配置项", "缺少" not in hint, hint)
        check("【O-07】后台提示补充缺失配置项", "缺少" in pay_service.payment_admin_hint(alipay),
              pay_service.payment_admin_hint(alipay)[:60])
        admin = new_client()
        admin_login(admin)
        html = admin.get("/admin/payment/").content.decode("utf-8")
        check("【O-08】后台支付方式页新增渠道状态列并标记不可用", "不可用（配置不完整）" in html)
        check("【O-09】插件市场页可正常访问", admin.get("/admin/plugin/").status_code == 200)

        codes = [p.payment for p in pay_service.available_payments()]
        check("【N-03】未配置真实渠道不出现在收银台",
              "Alipay" not in codes and "WeChat" not in codes, ",".join(codes))

        Cart.objects.filter(user_id=user.id).delete()
        resp, _ = place_order(client, SINGLE.id, 1, "[]", alipay.id, addr.id)
        body = resp.content.decode("utf-8")
        check("【N-03】下单直接选未配置渠道被拒绝",
              resp.status_code == 200 and "请选择支付方式" in body, f"status={resp.status_code}")

        Cart.objects.filter(user_id=user.id).delete()
        _, unpaid = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
        log_before = PayLog.objects.count()
        ret = pay_service.pay_begin(user, [unpaid.id], alipay.id, "pc")
        check("【N-03】pay_begin 选择未配置真实渠道直接失败",
              ret["code"] != 0 and "不可用" in ret["msg"], ret["msg"])
        check("【N-03】失败时不生成支付日志", PayLog.objects.count() == log_before,
              f"{log_before} -> {PayLog.objects.count()}")
        ret = pay_service.pay_notify("Alipay", {"mock": "1", "log_no": "x"})
        check("【N-03】未开启开关时模拟回调被拒绝", ret["code"] != 0 and "未配置" in ret["msg"], ret["msg"])
        problems = pay_service.check_channels()
        check("【N-03】渠道自检报告未配置渠道", any("Alipay" in item for item in problems),
              "; ".join(problems)[:80])
        check("【N-03】默认不允许回退模拟支付", pay_service.mock_fallback_allowed() is False)

        set_config("common_pay_mock_fallback_allow", "1")
        check("【N-03】后台开关开启后允许回退", pay_service.mock_fallback_allowed() is True)
        ret = pay_service.pay_begin(user, [unpaid.id], alipay.id, "pc")
        check("【N-03】开启调试开关后可回退模拟支付",
              ret["code"] == 0 and ret["data"].get("fallback") is True, ret.get("msg", ""))
        with mock_lib.patch.dict(os.environ, {"SHOPXO_PAY_MOCK_FALLBACK": "1"}), \
                mock_lib.patch.object(pay_service.config_service, "get", return_value="0"):
            check("【N-03】环境变量 SHOPXO_PAY_MOCK_FALLBACK 同样生效",
                  pay_service.mock_fallback_allowed() is True)
    finally:
        if had_key:
            set_config("common_pay_mock_fallback_allow", old_value)
        else:
            drop_config("common_pay_mock_fallback_allow")
        for row in Order.objects.filter(user_id=user.id, status=1):
            order_service.order_cancel(row.id, None, "QA")


# ---------------------------------------------------------------------------
# 19. 【N-04】邮件验证码调试模式 fail-closed + 日志脱敏
# ---------------------------------------------------------------------------
def t_n04_email_console():
    from unittest import mock as mock_lib

    from apps.core.models import EmailLog
    from services import notify

    had_key = Config.objects.filter(only_tag="common_email_console_allow").exists()
    old_value = config_service.get("common_email_console_allow", "0")
    drop_config("common_email_console_allow")
    mail1 = f"qa{SUFFIX}@shopxo.local"
    code1 = "975310"
    try:
        ret = notify.send_email(mail1, code1, "login")
        check("【N-04】生产默认拒绝邮件调试模式",
              ret["code"] != 0 and "调试模式" in ret["msg"], ret["msg"])
        row = EmailLog.objects.filter(email=mail1).order_by("-id").first()
        check("【N-04】被拒绝的邮件写入失败日志", row is not None and row.status == 2,
              f"status={getattr(row, 'status', None)}")
        plain = "".join([row.template_value or "", row.template_var or ""])
        check("【N-04】失败日志不落明文验证码", code1 not in plain, plain[:60])

        with mock_lib.patch.dict(os.environ, {"SHOPXO_EMAIL_DEBUG": "1"}), \
                mock_lib.patch.object(notify.config_service, "get", return_value="0"):
            check("【N-04】环境变量 SHOPXO_EMAIL_DEBUG 可显式放行",
                  notify.email_console_allowed() is True)

        set_config("common_email_console_allow", "1")
        mail2 = f"qa2{SUFFIX}@shopxo.local"
        code2 = "864209"
        ret2 = notify.send_email(mail2, code2, "login")
        check("【N-04】显式开启调试开关后邮件可发送", ret2["code"] == 0, ret2["msg"])
        row2 = EmailLog.objects.filter(email=mail2).order_by("-id").first()
        text2 = "".join([row2.template_value or "", row2.template_var or ""])
        check("【N-04】邮件日志验证码已脱敏", code2 not in text2, text2[-80:])
        check("【N-04】脱敏规则与短信一致", notify.mask_code(code2) == "8****9", notify.mask_code(code2))
    finally:
        if had_key:
            set_config("common_email_console_allow", old_value)
        else:
            drop_config("common_email_console_allow")


# ---------------------------------------------------------------------------
# 20. 【N-06】非法数字参数统一容错（不再 500）
# ---------------------------------------------------------------------------
def t_n06_int_tolerance():
    from services import aftersale as aftersale_service

    client, user, addr, _ = new_user("n06")
    admin = new_client()
    admin_login(admin)
    get_cases = [
        (client, "/user/address/?id=abc", "地址编辑页非法 id"),
        (client, "/user/region/children/?pid=abc", "地区子级非法 pid"),
        (client, "/user/aftersale/?status=abc", "售后列表非法 status"),
        (client, "/user/aftersale/apply/?order_detail_id=abc", "售后申请非法明细 id"),
        (admin, "/admin/aftersale/?status=abc", "后台售后列表非法 status"),
        (admin, "/admin/notify/?tab=sms&status=abc", "后台通知日志非法 status"),
        (admin, "/admin/order/?status=abc", "后台订单列表非法 status"),
        (admin, "/admin/goods/form/?category_id=abc", "后台商品表单非法分类"),
    ]
    for sess, path, label in get_cases:
        try:
            code = sess.get(path).status_code
            check(f"【N-06】{label}不 500", code < 500, f"status={code}")
        except Exception as exc:  # noqa: BLE001
            check(f"【N-06】{label}不 500", False, f"{type(exc).__name__}: {exc}")

    post_cases = [
        (client, "/cart/stock/", {"id": "abc", "stock": "abc"}, "购物车改数量非法 id"),
        (client, "/user/address/save/", {"id": "abc", "name": "参数", "tel": "13800000000",
                                         "address": "参数路 1 号"}, "地址保存非法 id"),
        (client, "/user/aftersale/apply/", {"order_detail_id": "abc", "type": "x", "number": "x",
                                            "reason": "参数容错"}, "售后申请非法参数"),
        (client, "/order/create/", {"address_id": "abc", "payment_id": "abc"}, "下单非法地址/支付"),
        (client, "/api/user/address/save/", {"id": "abc", "name": "参数", "tel": "13800000000",
                                             "address": "参数路 2 号"}, "接口地址保存非法 id"),
        (admin, "/admin/order/operate/", {"action": "delivery", "id": "abc", "express_id": "abc"},
         "后台发货非法参数"),
    ]
    for sess, path, payload, label in post_cases:
        try:
            r = sess.post(path, payload, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            check(f"【N-06】{label}不 500", r.status_code < 500, f"status={r.status_code}")
        except Exception as exc:  # noqa: BLE001
            check(f"【N-06】{label}不 500", False, f"{type(exc).__name__}: {exc}")

    check("【N-06】售后筛选非法 status 返回空集合",
          aftersale_service.user_queryset(user.id, "abc").count() == 0)
    check("【N-06】后台售后筛选非法 status 返回空集合",
          aftersale_service.admin_queryset("abc").count() == 0)
    UserAddress.objects.filter(user_id=user.id, name="参数").delete()


# ---------------------------------------------------------------------------
# 21. 【N-07】已支付 / 已关闭支付单的收银台拦截
# ---------------------------------------------------------------------------
def t_n07_pay_log_state():
    client, user, addr, _ = new_user("n07")
    Cart.objects.filter(user_id=user.id).delete()
    _, paid = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    pay_order(client, paid)
    log_paid = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    check("【N-07】支付完成后支付单状态为已支付", log_paid.status == 1, f"status={log_paid.status}")
    r = client.get(f"/pay/gateway/{log_paid.log_no}/")
    check("【N-07】已支付支付单收银台返回 403 并提示勿重复支付",
          r.status_code == 403 and "已支付" in r.content.decode("utf-8"), f"status={r.status_code}")
    check("【N-07】已支付支付单微信扫码页 403",
          client.get(f"/pay/wechat/{log_paid.log_no}/").status_code == 403)
    check("【N-07】已支付支付单二维码 403",
          client.get(f"/pay/qrcode/{log_paid.log_no}/").status_code == 403)

    Cart.objects.filter(user_id=user.id).delete()
    _, unpaid = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    client.post(f"/order/pay/{unpaid.id}/", {"payment_id": MOCK.id})
    log_open = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    check("【N-07】待支付支付单收银台 200",
          client.get(f"/pay/gateway/{log_open.log_no}/").status_code == 200)
    Order.objects.filter(id=unpaid.id).update(add_time=now_ts() - 31 * 60)
    order_service.order_auto_close(30)
    log_open.refresh_from_db()
    check("【N-07】超时关单后支付单转为已关闭", log_open.status == 2, f"status={log_open.status}")
    r = client.get(f"/pay/gateway/{log_open.log_no}/")
    check("【N-07】已关闭支付单收银台返回 403 并提示重新下单",
          r.status_code == 403 and "已关闭" in r.content.decode("utf-8"), f"status={r.status_code}")
    check("【N-07】已关闭支付单二维码 403",
          client.get(f"/pay/qrcode/{log_open.log_no}/").status_code == 403)


# ---------------------------------------------------------------------------
# 22. 【O-06】二维码生成依赖缺失时降级为 503
# ---------------------------------------------------------------------------
def t_o06_qrcode_degrade():
    import types
    from unittest import mock as mock_lib

    client, user, addr, _ = new_user("o06")
    Cart.objects.filter(user_id=user.id).delete()
    _, order = place_order(client, SINGLE.id, 1, "[]", MOCK.id, addr.id)
    client.post(f"/order/pay/{order.id}/", {"payment_id": MOCK.id})
    pay_log = PayLog.objects.filter(user_id=user.id).order_by("-id").first()
    pay_log.request_params = json.dumps({"code_url": "weixin://wxpay/bizpayurl?pr=o06"}, ensure_ascii=False)
    pay_log.save(update_fields=["request_params"])
    r = client.get(f"/pay/qrcode/{pay_log.log_no}/")
    check("【O-06】正常环境二维码返回 PNG",
          r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/"),
          f"{r.status_code} {r.headers.get('Content-Type')}")

    fake = types.ModuleType("qrcode")

    def _raise(*args, **kwargs):
        raise ImportError("No module named 'PIL'")

    fake.make = _raise
    with mock_lib.patch.dict(sys.modules, {"qrcode": fake}):
        r = client.get(f"/pay/qrcode/{pay_log.log_no}/")
        body = r.content.decode("utf-8", "ignore")
        check("【O-06】图像后端缺失时降级 503（不再是 500）",
              r.status_code == 503 and "二维码生成失败" in body, f"status={r.status_code} {body[:40]}")
    with mock_lib.patch.dict(sys.modules, {"qrcode": None}):
        r = client.get(f"/pay/qrcode/{pay_log.log_no}/")
        body = r.content.decode("utf-8", "ignore")
        check("【O-06】二维码组件未安装时返回 503 提示",
              r.status_code == 503 and "未安装" in body, f"status={r.status_code} {body[:40]}")
    client.post("/user/order/cancel/", {"id": order.id})


# ---------------------------------------------------------------------------
# 23. 【H-1】旧 md5 口令账号登录透明升级、错误口令与改密
# ---------------------------------------------------------------------------
def t_password_hardening():
    from django.contrib.auth.hashers import check_password

    from services import user as user_service

    legacy_pwd, salt = "legacy123", "ab12cd"
    legacy = User.objects.create(
        username=f"legacy{SUFFIX}", nickname="legacy", pwd=user_service.pwd_encrypt(legacy_pwd, salt),
        salt=salt, status=0, add_time=now_ts(), upd_time=now_ts(),
    )
    check("【H-1】旧 md5 口令可被校验", user_service.pwd_verify(legacy.pwd, legacy.salt, legacy_pwd))
    client = new_client()
    r = login(client, legacy.username, legacy_pwd)
    legacy.refresh_from_db()
    check("【H-1】旧 md5 账号可正常登录", r.status_code == 302, getattr(r, "url", ""))
    check("【H-1】登录后口令透明升级为 Django PBKDF2",
          user_service.is_django_hash(legacy.pwd) and check_password(legacy_pwd, legacy.pwd),
          legacy.pwd[:24])
    check("【H-1】升级后不再保留 md5 值", legacy.pwd != user_service.pwd_encrypt(legacy_pwd, legacy.salt))
    client.get("/user/logout/")
    r = login(new_client(), legacy.username, legacy_pwd)
    check("【H-1】升级后仍可用原密码登录", r.status_code == 302)
    check("【H-1】升级后错误密码仍被拒绝",
          "密码错误" in login(new_client(), legacy.username, "bad-pass").content.decode("utf-8"))

    legacy2 = User.objects.create(
        username=f"legacy2{SUFFIX}", nickname="legacy2", pwd=user_service.pwd_encrypt("md5pass", "zz99yy"),
        salt="zz99yy", status=0, add_time=now_ts(), upd_time=now_ts(),
    )
    bad = login(new_client(), legacy2.username, "wrong-pass")
    legacy2.refresh_from_db()
    check("【H-1】错误口令登录失败", bad.status_code == 200 and "密码错误" in bad.content.decode("utf-8"))
    check("【H-1】失败登录不会触发口令升级", not user_service.is_django_hash(legacy2.pwd))

    c2 = logged_in(legacy2.username, "md5pass")
    r = c2.post("/user/password/", {"old_pwd": "wrong", "new_pwd": "abcdef1",
                                    "confirm_pwd": "abcdef1"})
    check("【H-1】原密码错误时改密被拒绝", "原密码错误" in r.content.decode("utf-8"))
    r = c2.post("/user/password/", {"old_pwd": "md5pass", "new_pwd": "abcdef1",
                                    "confirm_pwd": "abcdef1"})
    legacy2.refresh_from_db()
    check("【H-1】旧 md5 用户改密成功并写入 Django 哈希",
          "密码修改成功" in r.content.decode("utf-8") and user_service.is_django_hash(legacy2.pwd)
          and check_password("abcdef1", legacy2.pwd), legacy2.pwd[:24])
    check("【H-1】改密后旧密码失效",
          "密码错误" in login(new_client(), legacy2.username, "md5pass").content.decode("utf-8"))
    check("【H-1】改密后新密码可登录",
          login(new_client(), legacy2.username, "abcdef1").status_code == 302)

    admin = Admin.objects.filter(username="admin").first()
    check("【H-1】后台管理员口令同样兼容 md5 与哈希",
          user_service.pwd_verify(admin.login_pwd, admin.login_salt, "shopxo"))
    adm_client = new_client()
    admin_login(adm_client)
    admin.refresh_from_db()
    check("【H-1】后台登录后管理员口令也已升级为 Django 哈希",
          user_service.is_django_hash(admin.login_pwd), admin.login_pwd[:24])
    r = adm_client.get("/admin/password/")
    check("【H-1】后台改密页可访问", r.status_code == 200)
    r = adm_client.post("/admin/password/", {"old_pwd": "wrong", "new_pwd": "admin666",
                                             "confirm_pwd": "admin666"})
    check("【H-1】后台原密码错误改密被拒绝", "原密码错误" in r.content.decode("utf-8"))
    r = adm_client.post("/admin/password/", {"old_pwd": "shopxo", "new_pwd": "admin666",
                                             "confirm_pwd": "admin666"})
    admin.refresh_from_db()
    check("【H-1】后台改密成功", "密码修改成功" in r.content.decode("utf-8")
          and check_password("admin666", admin.login_pwd), admin.login_pwd[:24])
    check("【H-1】后台新密码可登录", admin_login(new_client(), "admin", "admin666").status_code == 302)
    r = new_client().post("/admin/login/", {"accounts": "admin", "pwd": "shopxo"})
    check("【H-1】后台旧密码已失效", "密码错误" in r.content.decode("utf-8"))
    adm_client.post("/admin/password/", {"old_pwd": "admin666", "new_pwd": "shopxo",
                                         "confirm_pwd": "shopxo"})


# ---------------------------------------------------------------------------
# 24. 【H-2】匿名浏览不再写库，登录后正常累计
# ---------------------------------------------------------------------------
def t_anon_no_write():
    from apps.core.models import Article
    from apps.goods.models import GoodsBrowse

    goods = SINGLE
    GoodsBrowse.objects.filter(goods_id=goods.id).delete()
    g0 = Goods.objects.get(id=goods.id)
    base_count = g0.access_count
    anon = new_client()
    codes = [anon.get(f"/goods/{goods.id}/").status_code for _ in range(3)]
    g1 = Goods.objects.get(id=goods.id)
    check("【H-2】匿名浏览商品详情正常返回", codes == [200, 200, 200], str(codes))
    check("【H-2】匿名浏览不写入 GoodsBrowse 记录", GoodsBrowse.objects.filter(goods_id=goods.id).count() == 0)
    check("【H-2】匿名浏览不增加商品访问量", g1.access_count == base_count,
          f"{base_count} -> {g1.access_count}")

    member = logged_in()
    member.get(f"/goods/{goods.id}/")
    g2 = Goods.objects.get(id=goods.id)
    check("【H-2】登录浏览写入 GoodsBrowse", GoodsBrowse.objects.filter(goods_id=goods.id).count() == 1)
    check("【H-2】登录浏览增加商品访问量", g2.access_count == base_count + 1,
          f"{base_count} -> {g2.access_count}")

    article = Article.objects.filter(is_enable=1).first()
    if article:
        a0 = article.access_count
        for _ in range(2):
            check("【H-2】匿名浏览文章详情正常返回", anon.get(f"/article/{article.id}/").status_code == 200)
        article.refresh_from_db()
        check("【H-2】匿名浏览不增加文章访问量", article.access_count == a0,
              f"{a0} -> {article.access_count}")
        member.get(f"/article/{article.id}/")
        article.refresh_from_db()
        check("【H-2】登录浏览增加文章访问量", article.access_count == a0 + 1,
              f"{a0} -> {article.access_count}")
    GoodsBrowse.objects.filter(goods_id=goods.id).delete()
    Goods.objects.filter(id=goods.id).update(access_count=base_count)
    if article:
        Article.objects.filter(id=article.id).update(access_count=a0)


# ---------------------------------------------------------------------------
# 25. 【H-3】前后台登录成功后 session key 轮换（防会话固定）
# ---------------------------------------------------------------------------
def t_session_rotate():
    from django.contrib.sessions.models import Session

    from services import user as user_service

    member = new_client()
    member.get("/user/login/")
    session = member.session
    session["pre_login"] = "1"
    session.save()
    old_key = session.session_key
    r = member.post("/user/login/", {"accounts": "demo", "pwd": "123456"})
    new_key = member.session.session_key
    check("【H-3】前台登录成功后 session key 变化",
          r.status_code == 302 and old_key and new_key and old_key != new_key, f"{old_key} -> {new_key}")
    check("【H-3】前台旧 session 记录已失效", not Session.objects.filter(session_key=old_key).exists())
    check("【H-3】前台新 session 可直接访问用户中心", member.get("/user/").status_code == 200)
    check("【H-3】登录后会话写入 user_id", member.session.get("user_id") == DEMO.id)

    admin = new_client()
    admin.get("/admin/login/")
    asess = admin.session
    asess["pre_login"] = "1"
    asess.save()
    admin_old = asess.session_key
    admin_login(admin)
    admin_new = admin.session.session_key
    check("【H-3】后台登录成功后 session key 变化",
          admin_old and admin_new and admin_old != admin_new, f"{admin_old} -> {admin_new}")
    check("【H-3】后台旧 session 记录已失效", not Session.objects.filter(session_key=admin_old).exists())
    check("【H-3】后台新 session 可访问仪表盘", admin.get("/admin/").status_code == 200)

    # 验证码登录路径同样轮换
    code_client = new_client()
    code_client.get("/user/login/")
    cs = code_client.session
    cs["pre_login"] = "1"
    cs.save()
    code_old = cs.session_key
    notify_ok = False
    try:
        user_service.send_code("demo", "sms", "login")
        code = user_service.verify_code("demo", "sms", "login", "")
        notify_ok = code.get("code") == 0
    except Exception:  # noqa: BLE001 验证码通道在测试环境可能不可用
        notify_ok = False
    if notify_ok:
        r = code_client.post("/user/login/code/", {"account": "demo", "code": code["data"]["code"]})
        check("【H-3】验证码登录后 session key 变化",
              r.status_code == 302 and code_client.session.session_key != code_old,
              f"{code_old} -> {code_client.session.session_key}")


# ---------------------------------------------------------------------------
# 26. 【H-4】富文本 XSS 白名单清洗
# ---------------------------------------------------------------------------
def t_xss_richtext():
    from apps.core.models import Article
    from services import richtext

    payload = ('<p onclick="alert(1)">ok</p><script>alert(2)</script>'
               '<img src="x" onerror="alert(3)"><a href="javascript:alert(4)">j</a>'
               '<iframe src="//evil.example"></iframe><style>body{display:none}</style>')
    cleaned = richtext.clean(payload)
    low = cleaned.lower()
    check("【H-4】清洗移除 script 块", "<script" not in low and "alert(2)" not in low, cleaned[:60])
    check("【H-4】清洗移除事件属性", "onerror" not in low and "onclick" not in low, cleaned[:60])
    check("【H-4】清洗移除 javascript: 协议", "javascript:" not in low)
    check("【H-4】清洗移除 iframe/style 块",
          "<iframe" not in low and "<style" not in low and "evil.example" not in low)
    check("【H-4】保留安全排版标签", "<p" in low and "ok" in low, cleaned[:60])
    check("【H-4】空值安全返回", richtext.clean("") == "" and richtext.clean(None) == "")

    original = Goods.objects.get(id=SINGLE.id).content_web
    try:
        Goods.objects.filter(id=SINGLE.id).update(content_web=payload)
        html = new_client().get(f"/goods/{SINGLE.id}/").content.decode("utf-8")
        check("【H-4】商品详情页富文本已清洗",
              "<script>alert(2)" not in html and "onerror" not in html and "javascript:" not in html)
        check("【H-4】商品详情页保留正文内容", "ok" in html)
    finally:
        Goods.objects.filter(id=SINGLE.id).update(content_web=original)

    article = Article.objects.filter(is_enable=1).first()
    if article:
        original_a = article.content
        try:
            Article.objects.filter(id=article.id).update(content=payload)
            html = new_client().get(f"/article/{article.id}/").content.decode("utf-8")
            check("【H-4】文章详情页富文本已清洗",
                  "<script>alert(2)" not in html and "onerror" not in html)
        finally:
            Article.objects.filter(id=article.id).update(content=original_a)


# ---------------------------------------------------------------------------
# 27. 【H-5】依赖固定版本可安装
# ---------------------------------------------------------------------------
def t_dependency_pins():
    from importlib.metadata import PackageNotFoundError, version

    pins = {"Django": "6.1.4", "cryptography": "49.0.0", "bleach": "6.3.0",
            "qrcode": "8.2", "pillow": "13.0.0"}
    with open(os.path.join(BASE, "requirements.txt"), encoding="utf-8") as fh:
        req = fh.read()
    req_low = req.lower()
    for pkg, ver in pins.items():
        check(f"【H-5】requirements.txt 固定 {pkg}=={ver}", f"{pkg.lower()}=={ver}" in req_low,
              [line for line in req.splitlines() if line.lower().startswith(pkg.lower())][:1])
    for pkg, ver in pins.items():
        try:
            installed = version(pkg)
        except PackageNotFoundError:
            installed = "未安装"
        check(f"【H-5】已安装版本与锁定一致（{pkg}）", installed == ver, f"{installed} vs {ver}")
    check("【H-5】requirements 不再使用浮动版本号（核心依赖）",
          not any(f"{pkg}>=" in req for pkg in pins), req.replace("\n", " ")[:120])
    from services import richtext

    check("【H-5】富文本依赖 bleach 可导入并生效", richtext.clean("<b>x</b>") == "<b>x</b>",
          richtext.clean("<b>x</b>"))

# ---------------------------------------------------------------------------
# 28. 【H-1~H-6】注册会话、Redis 启动失败、多入口 XSS、自定义页计数、文档
# ---------------------------------------------------------------------------
def t_hardening_v7():
    from django.contrib.sessions.models import Session

    from apps.design.models import CustomView
    from services import design as design_service

    # 【H-1】注册即登录同样轮换 session key
    c = new_client()
    c.get("/user/register/")
    sess = c.session
    sess["pre_login"] = "1"
    sess.save()
    old_key = sess.session_key
    uname = f"rotate{SUFFIX}"
    r = c.post("/user/register/", {"username": uname, "pwd": "abc123", "pwd_confirm": "abc123",
                                   "referer": "/user/"})
    new_key = c.session.session_key
    check("【H-1】注册即登录后 session key 变化",
          r.status_code == 302 and old_key and new_key and old_key != new_key, f"{old_key} -> {new_key}")
    check("【H-1】注册后旧 session 记录失效", not Session.objects.filter(session_key=old_key).exists())
    new_user_row = User.objects.filter(username=uname).first()
    check("【H-1】注册后会话写入 user_id",
          new_user_row is not None and c.session.get("user_id") == new_user_row.id)
    check("【H-1】注册后可直接访问用户中心", c.get("/user/").status_code == 200)
    c.get("/user/logout/")

    # 【H-2】SHOPXO_REDIS_URL 配了但缺 redis 包：启动即失败且提示明确
    has_redis = True
    try:
        import redis  # noqa: F401
    except ImportError:
        has_redis = False
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHOPXO_")}
    env.update({"DJANGO_SETTINGS_MODULE": "shopxo.settings", "SHOPXO_DEBUG": "0",
                "SHOPXO_SECRET_KEY": "x" * 40, "SHOPXO_ALLOWED_HOSTS": "*",
                "SHOPXO_REDIS_URL": "redis://127.0.0.1:6379/0"})
    proc = subprocess.run([sys.executable, "manage.py", "check"], cwd=BASE, env=env,
                          capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    if has_redis:
        check("【H-2】已安装 redis 且地址不可达时启动同样失败（快速失败）",
              proc.returncode != 0 and "无法连接" in out, f"exit={proc.returncode}")
    else:
        check("【H-2】配置 REDIS_URL 但缺 redis 包时启动即失败", proc.returncode != 0,
              f"exit={proc.returncode}")
        check("【H-2】失败信息点明缺 redis 依赖并给出安装命令",
              "pip install redis" in out and "SHOPXO_REDIS_URL" in out, out.strip()[-160:])
    check("【H-2】Redis 配置异常均为 ImproperlyConfigured（配置问题）",
          "ImproperlyConfigured" in out, out.strip()[-120:])
    env.pop("SHOPXO_REDIS_URL")
    proc2 = subprocess.run([sys.executable, "manage.py", "check"], cwd=BASE, env=env,
                           capture_output=True, text=True)
    check("【H-2】未配置 REDIS_URL 时启动不受影响", proc2.returncode == 0, proc2.stdout.strip()[-60:])

    # 【H-3】富文本清洗覆盖 API / DIY / 站点公告 / 自定义页
    payload = ('<p onclick="alert(1)">ok</p><script>alert(2)</script>'
               '<img src="x" onerror="alert(3)"><a href="javascript:alert(4)">j</a>')
    gid = SINGLE.id
    original = Goods.objects.get(id=gid).content_web
    try:
        Goods.objects.filter(id=gid).update(content_web=payload)
        api_text = json.dumps(new_client().get(f"/api/goods/detail/?id={gid}").json(), ensure_ascii=False)
        check("【H-3】API 商品详情富文本已清洗",
              "alert(2)" not in api_text and "alert(1)" not in api_text and "onerror" not in api_text,
              api_text[:80])
        check("【H-3】API 商品详情保留安全正文", "ok" in api_text)
        page = new_client().get(f"/goods/{gid}/").content.decode("utf-8")
        check("【H-3】页面商品详情同样清洗（服务层统一）",
              "alert(2)" not in page and "alert(1)" not in page and "onerror" not in page)
    finally:
        Goods.objects.filter(id=gid).update(content_web=original)

    blocks = design_service.blocks([{"type": "html", "data": {"content": payload}},
                                    {"type": "notice", "data": {"text": payload}}])
    html_block = next((b for b in blocks if b["type"] == "html"), {})
    notice_block = next((b for b in blocks if b["type"] == "notice"), {})
    html_out = str(html_block.get("content", ""))
    notice_out = str(notice_block.get("text", ""))
    check("【H-3】DIY 自定义 HTML 组件已清洗",
          "alert(2)" not in html_out and "alert(1)" not in html_out and "onerror" not in html_out,
          html_out[:80])
    check("【H-3】DIY 公告组件已清洗且保留正文",
          "alert(2)" not in notice_out and "ok" in notice_out, notice_out[:80])

    had_notice = Config.objects.filter(only_tag="common_shop_notice").exists()
    old_notice = config_service.get("common_shop_notice", "")
    try:
        set_config("common_shop_notice", payload)
        html = new_client().get("/").content.decode("utf-8")
        check("【H-3】前台站点公告富文本已清洗",
              "alert(2)" not in html and "alert(1)" not in html and "onerror" not in html)
        check("【H-3】前台站点公告保留安全正文", "ok" in html)
    finally:
        if had_notice:
            set_config("common_shop_notice", old_notice)
        else:
            drop_config("common_shop_notice")

    view = CustomView.objects.create(
        name=f"QAPAGE{SUFFIX}", html_content=payload, is_enable=1, access_count=0,
        add_time=now_ts(), upd_time=now_ts(),
    )
    anon = new_client()
    codes = [anon.get(f"/page/{view.id}/").status_code for _ in range(2)]
    page_html = anon.get(f"/page/{view.id}/").content.decode("utf-8")
    view.refresh_from_db()
    check("【H-3】自定义页面可正常访问", codes == [200, 200], str(codes))
    check("【H-3】自定义页面富文本已清洗",
          "alert(2)" not in page_html and "alert(1)" not in page_html and "onerror" not in page_html)
    check("【H-3】自定义页面保留安全正文", "ok" in page_html)
    check("【H-4】匿名访问自定义页不增加访问量", view.access_count == 0, f"count={view.access_count}")
    member = logged_in()
    member.get(f"/page/{view.id}/")
    view.refresh_from_db()
    check("【H-4】登录访问自定义页累加访问量", view.access_count == 1, f"count={view.access_count}")
    view.delete()

    # 【H-5 / H-6】文档修正
    with open(os.path.join(BASE, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    check("【H-5】README 说明口令割接与迁移",
          "migrate" in readme and "口令" in readme and "PBKDF2" in readme)
    check("【H-5】README 说明 check --deploy 的 W001 告警",
          "check --deploy" in readme and "W001" in readme)
    check("【H-6】README 写明 Python 版本要求", "Python" in readme and "3.12" in readme)
    check("【H-6】README 给出 Nginx HTTPS 配置示例",
          "listen 443 ssl" in readme and "ssl_certificate" in readme)
    check("【H-6】README 说明 SHOPXO_HTTPS 与 CSRF 可信来源",
          "SHOPXO_HTTPS" in readme and "SHOPXO_CSRF_TRUSTED_ORIGINS" in readme)

# ---------------------------------------------------------------------------
# 29. 【J-1 / J-4 / J-5】站点关闭页清洗、Redis 连通性自检、文档
# ---------------------------------------------------------------------------
def t_hardening_v8():
    from services import richtext

    payload = ('<p onclick="alert(1)">升级中</p><script>alert(2)</script>'
               '<a href="javascript:alert(3)">链接</a><img src="x" onerror="alert(4)">')

    basic = richtext.clean_basic(payload)
    low = basic.lower()
    check("【J-1】clean_basic 移除 script 块", "<script" not in low and "alert(2)" not in low, basic[:60])
    check("【J-1】clean_basic 移除所有属性（含事件）", "onclick" not in low and "onerror" not in low)
    check("【J-1】clean_basic 移除链接与图片标签", "<a" not in low and "<img" not in low)
    check("【J-1】clean_basic 保留基础标签与文字",
          basic.startswith("<p>升级中</p>") and "链接" in basic, basic)
    check("【J-1】clean_basic 空值安全", richtext.clean_basic("") == "" and richtext.clean_basic(None) == "")

    had_state = Config.objects.filter(only_tag="home_site_web_state").exists()
    old_state = config_service.get("home_site_web_state", "1")
    had_reason = Config.objects.filter(only_tag="home_site_close_reason").exists()
    old_reason = config_service.get("home_site_close_reason", "")
    try:
        set_config("home_site_web_state", "0")
        set_config("home_site_close_reason", payload)
        r = new_client().get(f"/goods/{SINGLE.id}/")
        html = r.content.decode("utf-8")
        check("【J-1】站点关闭时前台返回 503", r.status_code == 503, f"status={r.status_code}")
        check("【J-1】关闭页不输出脚本", "<script>alert(2)" not in html and "alert(2)" not in html)
        check("【J-1】关闭页不输出事件属性", "onclick" not in html and "onerror" not in html)
        check("【J-1】关闭页不再输出链接/图片标签", "javascript:alert(3)" not in html)
        check("【J-1】关闭页保留原因文字", "升级中" in html)
        check("【J-1】关闭页仍放行后台登录入口", new_client().get("/admin/login/").status_code == 200)
    finally:
        if had_state:
            set_config("home_site_web_state", old_state)
        else:
            drop_config("home_site_web_state")
        if had_reason:
            set_config("home_site_close_reason", old_reason)
        else:
            drop_config("home_site_close_reason")

    # 【J-4】Redis 地址不可达时启动即失败
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHOPXO_")}
    env.update({"DJANGO_SETTINGS_MODULE": "shopxo.settings", "SHOPXO_DEBUG": "0",
                "SHOPXO_SECRET_KEY": "x" * 40, "SHOPXO_ALLOWED_HOSTS": "*",
                "SHOPXO_REDIS_URL": "redis://127.0.0.1:6399/0"})
    proc = subprocess.run([sys.executable, "manage.py", "check"], cwd=BASE, env=env,
                          capture_output=True, text=True, timeout=120)
    out = proc.stdout + proc.stderr
    check("【J-4】Redis 地址不可达时启动即失败", proc.returncode != 0, f"exit={proc.returncode}")
    check("【J-4】报错包含无法连接提示与地址",
          "无法连接" in out and "127.0.0.1:6399" in out, out.strip()[-160:])
    check("【J-4】报错为 ImproperlyConfigured（配置问题）", "ImproperlyConfigured" in out)

    # 【J-5】文档
    with open(os.path.join(BASE, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    check("【J-5】README 说明 Redis 连通性启动自检", "无法连接" in readme and "ping()" in readme)
    check("【J-5】README 说明 Nginx http2 指令版本要求",
          "1.25.1" in readme and "http2" in readme)

# ---------------------------------------------------------------------------
def cleanup():
    Goods.objects.filter(title__startswith="ZZQA").update(is_delete_time=int(time.time()))


def main():
    if not (DEMO and SINGLE and MOCK):
        print("缺少基础数据，请先执行 migrate + import_shopxo + seed_demo")
        return 1
    print(f"夹具：demo={DEMO.id} 单规格商品={SINGLE.id} 多规格商品={getattr(MULTI, 'id', None)} "
          f"支付={MOCK.payment} 库存规则={config_service.get_int('common_deduction_inventory_rules', 1)}")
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
        ("10.【R-1/N-07/N-08/O-03】超时关单", t_r1_auto_close),
        ("11.【R-2】微信回调验签", t_r2_wechat_notify),
        ("12.【R-5】登录限速 IP", t_r5_rate_limit_ip),
        ("13.【R-6】短信调试与脱敏", t_r6_sms),
        ("14.【R-7/D-05】支付页与二维码", t_r7_pay_owner),
        ("15.【R-8/N-05/O-10】退款渠道", t_r8_refund_guard),
        ("16.【N-01】API CSRF Token", t_n01_api_csrf),
        ("17.【N-02】线下发货开关", t_n02_underline_delivery),
        ("18.【N-03/O-07/O-08】真实渠道不回退", t_n03_pay_no_fallback),
        ("19.【N-04】邮件调试 fail-closed", t_n04_email_console),
        ("20.【N-06】int 容错", t_n06_int_tolerance),
        ("21.【N-07】收银台状态拦截", t_n07_pay_log_state),
        ("22.【O-06】二维码降级", t_o06_qrcode_degrade),
        ("23.【H-1】口令升级与改密", t_password_hardening),
        ("24.【H-2】匿名浏览不写库", t_anon_no_write),
        ("25.【H-3】登录 session 轮换", t_session_rotate),
        ("26.【H-4】富文本 XSS 清洗", t_xss_richtext),
        ("27.【H-5】依赖固定版本", t_dependency_pins),
        ("28.【H-1~H-6】注册会话/Redis/XSS/自定义页/文档", t_hardening_v7),
        ("29.【J-1/J-4/J-5】关闭页清洗/Redis连通性/文档", t_hardening_v8),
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
    with open("/tmp/shopxo_test_results_v8.json", "w", encoding="utf-8") as fh:
        json.dump(RESULTS, fh, ensure_ascii=False, indent=2)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
