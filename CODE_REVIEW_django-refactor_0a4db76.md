# ShopXO Django 重构代码审查报告

- 审查对象：`https://github.com/MiuAnAn/shopxo` 分支 `django-refactor`，提交 `0a4db76`（`重构：ThinkPHP 电商系统完整迁移为 Django 工程`）
- 审查方式：逐文件静态审查 + 本地实跑（`check` / `migrate` / `import_shopxo` / `seed_demo` / `tools/smoke_test.py`）+ 针对性攻击脚本验证
- 审查立场：只审查、不修改、不提交、不推送。报告内给出的补丁均为建议，未落到分支
- 结论摘要：**工程骨架与模型映射质量高（84/84 表、字段级 0 缺失、迁移无漂移、冒烟链路全通），但支付链路、并发与生产配置存在阻断级缺陷，不能按当前状态上线**

本地复核环境（已在本工作区实跑通过）：Django 5.2.20 + Python 3.13 + 默认 SQLite，`migrate → import_shopxo（5983 行）→ seed_demo → smoke_test` 全部成功，`smoke_test` 43 项全 PASS。

---

## 0. 问题统计

| 级别 | 数量 | 含义 |
| --- | --- | --- |
| 阻断（P0） | 6 | 资金/数据/明显不可用，必须修复后才能对外提供服务 |
| 重要（P1） | 15 | 安全与正确性风险，应在合并前修复 |
| 建议（P2） | 15 | 可维护性、性能与体验改进 |

---

## 1. 做得好的部分（先明确基线，避免误判）

1. **模型映射完整度极高**：脚本比对 `legacy/config/shopxo.sql` 与 `apps/*/models.py`，`sxo_*` 表 **84/84 全覆盖**，且**字段级差异为 0**（SQL 字段全部存在、模型未凭空造字段）；`manage.py makemigrations --check --dry-run` → `No changes detected`，迁移与模型无漂移。
2. **无 SQL 注入面**：全仓库无 `raw()` / `RawSQL` / `extra()` / `cursor().execute()`，也无字符串拼接 SQL；列表排序走白名单 `SORT_MAP`（[services/goods.py](file:///workspace/shopxo-lvj1bego/services/goods.py#L26-L33)），未把 `order_by` 直接拼进查询。
3. **模板默认自动转义**，JS 里仅有静态 `<option>` 的 `innerHTML`，未发现把接口数据写入 `innerHTML` 的 XSS 汇聚点。
4. **业务分层清晰**：`apps/*/views.py`（接入层）→ `services/*.py`（业务层）→ `apps/*/models.py`（数据层），与 README 的映射表一致；下单、支付、取消等关键路径用 `transaction.atomic()` 包裹。
5. **订单状态机与原系统 0~6 语义一致**，`sxo_order_status_history`、`sxo_order_goods_inventory_log`、`sxo_pay_log(_value)` 等关键流水表都被真实写入，不是空壳。
6. **文档诚实**：README 明确列出"未迁移部分"（插件、多语言、DIY、售后、真实支付渠道、短信邮件等），没有把未实现说成已实现（个别例外见 P1-12）。

---

## 2. 阻断问题（P0）

### P0-1 支付回调可被任意匿名请求伪造（最严重，直接造成资金损失）

**位置**：[/pay/gateway/ 与 /pay/notify/](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L131-L158)、[services/pay.py::pay_notify](file:///workspace/shopxo-lvj1bego/services/pay.py#L109-L119)

**问题**：收银台页与支付回调都没有任何身份校验、签名校验或权限校验；回调只凭 `log_no` 就调用 `order_pay_success()` 把订单置为"已支付"。

**实测证据**（匿名 Client，未登录、无支付行为）：

```
[A] 匿名打开收银台 status=200 csrf cookie=True
[A] 匿名 POST /pay/notify/MockPay/ -> 302，订单 pay_status 0 → 1，status 1 → 2（待发货）
```

**影响**：任何拿到/猜到 `log_no` 的人可把他人订单刷成"已支付"；`log_no` 形如 `20261231 + 6 位随机数`（[services/order.py::order_no_create](file:///workspace/shopxo-lvj1bego/services/order.py#L53-L54)），同秒内仅 10^6 空间且无唯一约束，可枚举/碰撞。

**修改建议**：
1. 回调必须验签：`BaseGateway.notify()` 内按渠道校验签名/证书，校验 `total_price`、`log_no` 存在且未支付、`pay_log.user_id` 归属；验签失败直接拒绝。
2. 收银台页 `/pay/gateway/<log_no>/` 改为 `@login_required` 且校验 `pay_log.user_id == request.user.id`（或仅 DEBUG 环境开放）。
3. 真实渠道回调需要 `@csrf_exempt`（外部 POST 无法带 CSRF token），因此**不能用 CSRF 当作回调的安全边界**，必须以签名 + 金额校验为准（当前反而没 `csrf_exempt`，真实渠道会 403，见 P1-2 附注）。
4. `log_no` 用不可预测值（`secrets.token_urlsafe` / UUID4），并给 `sxo_pay_log.log_no` 加唯一约束。

---

### P0-2 线下支付（货到付款/门店付款/挂账）发起支付必然 500

**位置**：[services/pay.py#L46-L60](file:///workspace/shopxo-lvj1bego/services/pay.py#L46-L60) + [services/pay.py#L101-L106](file:///workspace/shopxo-lvj1bego/services/pay.py#L101-L106)

**问题**：`UnderLineGateway.pay()` 直接 `return self.notify(...)`，返回的是 `order_pay_success()` 的 `ok(msg="支付成功")`，其 `data` 为 `None`；随后 `pay_begin()` 执行 `result["data"]["pay_log_id"] = pay_log.id` → `TypeError`。

**实测证据**：

```
TypeError: 'NoneType' object does not support item assignment
  services/pay.py:104 in pay_begin
  apps/order/views.py:113 in order_pay
POST /order/pay/<id>/ 选货到付款 -> 500
```

**附带业务语义错误**：原系统线下支付订单在 `common_is_under_line_order_normal=1` 时状态直接进 `2 待发货` 且 **`pay_status` 保持 0**，由后台"线下收款确认"再置 1（见 `legacy/app/service/BuyService.php:843`、`legacy/app/service/OrderService.php:713`）。当前实现要么 500，要么（修掉 TypeError 后）会把"货到付款"直接标成"已支付"，语义相反。

**修改建议**：

```python
class UnderLineGateway(BaseGateway):
    def pay(self, pay_log: PayLog) -> dict:
        return ok({"log_no": pay_log.log_no, "gateway_url": ""}, "线下支付订单已创建，等待收款确认")
    def notify(self, pay_log, params):  # 仅后台"线下收款确认"调用
        ...
```

并在 `create_order()` 里补：`is_under_line == 1 and cfg.common_is_under_line_order_normal == 1` → `status = 2`、`pay_status = 0`。

---

### P0-3 生产安全默认值不可上线（密钥/DEBUG/ALLOWED_HOSTS）

**位置**：[shopxo/settings.py#L18-L23](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L18-L23)

```python
SECRET_KEY = os.environ.get("SHOPXO_SECRET_KEY", "django-insecure-shopxo-refactor-...")
DEBUG = env_bool("SHOPXO_DEBUG", True)
ALLOWED_HOSTS = [... os.environ.get("SHOPXO_ALLOWED_HOSTS", "*") ...]
```

**实测证据**：`manage.py check --deploy` 报 6 项警告（W004 HSTS、W008 SSL 重定向、W009 SECRET_KEY、W012 SESSION_COOKIE_SECURE、W016 CSRF_COOKIE_SECURE、W018 DEBUG=True）；`GET /no-such-page/` 在默认配置下返回带调试信息的 404 页。

**影响**：默认启动即"开发模式对外"，任意 URL 参数异常（见 P1-6）都会把完整 traceback、局部变量、SQL、settings 片段返回给攻击者；硬编码 SECRET_KEY 一旦被复用，会话/CSRF 签名可伪造。

**修改建议**：`DEBUG` 默认改 `False`；`SECRET_KEY` 无环境变量时**启动即 `ImproperlyConfigured`**（不要兜底）；`ALLOWED_HOSTS` 默认 `localhost,127.0.0.1`；补 `SECURE_SSL_REDIRECT / SECURE_HSTS_SECONDS / SESSION_COOKIE_SECURE / CSRF_COOKIE_SECURE / SECURE_PROXY_SSL_HEADER`（按部署形态开关），并在 README 增加"生产检查清单"。

---

### P0-4 后台编辑多规格商品直接 500，且会破坏价格区间

**位置**：[apps/adminpanel/views.py#L198-L205](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L198-L205)、表单模板 `templates/admin/goods_form.html`

**问题**：原库多规格商品 `sxo_goods.price` 存的是区间字符串（如 `4500.00-5500.00`），表单用 `<input name="price" value="{{ goods.price }}">` 回填，管理员不改价格直接保存 → `decimal` 校验失败。

**实测证据**：

```
编辑前: min_price=4500.00 max_price=5500.00 price=4500.00-5500.00
表单 price 输入框: name="price" value="4500.00-5500.00"
保存异常: ValidationError ['“4500.00-5500.00” value must be a decimal number.'] -> 500
```

即使手工改成合法数字，代码里 `goods.min_price = payload["price"]`、`max_price = payload["price"]` 会把 4500~5500 的区间**抹成同一个值**，导致列表价格展示、价格排序、价格区间筛选全部失真（`services/goods.py::goods_queryset` 依赖 `min_price`）。

**修改建议**：多规格商品不直接写 `price/min_price/max_price`，改为按 `GoodsSpecBase` 聚合：

```python
agg = GoodsSpecBase.objects.filter(goods_id=goods.id).aggregate(mn=Min("price"), mx=Max("price"))
goods.min_price, goods.max_price = agg["mn"], agg["mx"]
goods.price = f"{agg['mn']}-{agg['mx']}" if agg["mn"] != agg["mx"] else str(agg["mn"])
```

单规格才用表单值；表单 `price` 字段对多规格商品置 `readonly` 并显示区间。

---

### P0-5 关闭"已支付"订单不校验退款、照常回滚库存

**位置**：[services/order.py::order_close](file:///workspace/shopxo-lvj1bego/services/order.py#L475-L490)

**实测证据**：

```
支付后 status=2 pay_status=1
order_close() -> "订单关闭成功"，status=6，pay_status 仍为 1（未退款、无退款日志），库存被回滚
```

**影响**：管理员一次"关闭"动作即可造成"用户已付款、订单关闭、库存回补、钱没退"的账实不符；`sxo_refund_log` / `sxo_order_aftersale` 表已有模型但无任何服务层调用，风险无法追溯。

**修改建议**：`order_close` 增加 `if order.pay_status == 1: return fail("已支付订单请走退款流程")`；或接入退款服务后再关闭，并写 `RefundLog` 与 `pay_status=2`。同时 `inventory_rollback` 应在退款成功后才执行。

---

### P0-6 `import_shopxo --flush` 会把已导入数据删掉（README 推荐用法即踩坑）

**位置**：[apps/core/management/commands/import_shopxo.py#L178-L180](file:///workspace/shopxo-lvj1bego/apps/core/management/commands/import_shopxo.py#L178-L180)

`if options["flush"]: model.objects.all().delete()` 被放在**逐条 INSERT 语句的循环体内**，同一张表有多条 INSERT 时，后一条会删掉前一条刚写入的数据。

**实测证据**（`sxo_region` 有 6 条 INSERT）：

```
before: 3447
python manage.py import_shopxo --flush --only region
after --flush: 247   （只剩最后一条 INSERT 的 247 行）
```

**修改建议**：把清理动作提到循环外，按表去重后统一清空：

```python
flushed = set()
...
if options["flush"] and table not in flushed:
    model.objects.all().delete()
    flushed.add(table)
```

并给 `--flush` 加二次确认或 `--yes`。此外 `SQL 文件不存在` 时 `handle()` 直接 `return`，退出码为 0，自动化脚本无法感知失败，建议 `raise CommandError`。

---

## 3. 重要问题（P1）

### P1-1 库存 / 销量并发更新无锁 → 超卖、销量丢失

**位置**：[services/order.py#L111-L137](file:///workspace/shopxo-lvj1bego/services/order.py#L111-L137)、[#L163-L173](file:///workspace/shopxo-lvj1bego/services/order.py#L163-L173)、[#L341-L378](file:///workspace/shopxo-lvj1bego/services/order.py#L341-L378)

`spec_base.inventory = original - buy_number; save(update_fields=...)` 是典型 read-modify-write；下单校验（`_build_item` 里的 `base["inventory"] < stock`）与支付扣减之间无锁。并发下两个请求可同时通过校验，最终超卖；`goods.sales_count` 同理丢更新。支付回调的幂等只靠 `if order.pay_status != 0: continue`，两个并发回调可能同时进入。

**建议**：`GoodsSpecBase.objects.select_for_update().get(...)` + `F("inventory") - n`，并 `filter(inventory__gte=n).update(...)` 判影响行数；支付入口对 `Order` 行 `select_for_update()`；或引入库存预占表。SQLite 下需注意 `select_for_update` 无效（生产用 MySQL 才会生效），应在 MySQL 上做并发压测验证。

### P1-2 API 层 13 个写接口 `@csrf_exempt`

**位置**：[apps/api/views.py](file:///workspace/shopxo-lvj1bego/apps/api/views.py#L172-L445)（L172、L188、L198、L231、L323、L332、L344、L364、L373、L381、L396、L434、L445）

**实测证据**（`Client(enforce_csrf_checks=True)`，无 token）：

```
[C]  POST /api/user/login/          -> 200 {"code":0,...登录成功}
[C2] POST /api/user/address/save/   -> 200 {"code":0,...保存成功}
[C3] POST /user/profile/（对照）    -> 403
```

**影响**：这些接口用的是 **Session Cookie 认证**，豁免 CSRF 后：① 登录型 CSRF（把受害者登入攻击者账号，之后受害者下单/地址都落在攻击者账号）；② 若部署时把 `SESSION_COOKIE_SAMESITE` 设为 `None`（跨端 H5/内嵌 WebView 常见需求），地址增删、下单、取消订单等都可被跨站表单直接触发。当前默认 `Lax` 只是"侥幸缓解"，不是设计保障。

**建议**：前端 API 已有 `X-CSRFToken` 逻辑（[static/js/shop.js#L10](file:///workspace/shopxo-lvj1bego/static/js/shop.js#L10)），可全部去掉 `csrf_exempt`；确需免 CSRF 的（App/小程序）改用 Token 鉴权（`Authorization`）+ 独立装饰器，不要把 Session 认证暴露给免 CSRF 的端点。另注：`/pay/notify/` 反而**没有** `csrf_exempt`，真实渠道回调会 403，需按 P0-1 的签名方案处理。

### P1-3 口令存储弱：`md5(salt + 明文)` + 6 位数字盐

**位置**：[services/user.py#L17-L23](file:///workspace/shopxo-lvj1bego/services/user.py#L17-L23)

为兼容原库用户可登录而保留旧算法可以理解，但新注册用户也沿用（`register()` 同一 `pwd_encrypt`），且无密码强度/黑名单校验（仅长度 ≥6）；MD5 单轮 + 10^6 盐空间，离线爆破成本极低。

**建议**：新增 `password_v2`（`django.contrib.auth.hashers.make_password`，PBKDF2/Argon2）字段或复用 `pwd` 前缀标识（`pbkdf2_sha256$...`）；登录时若为旧 MD5 则校验通过后**透明升级**并落库；后台/前台增加最小长度、弱口令拦截。

### P1-4 登录无限速、无验证码、账号可枚举

**位置**：[services/user.py::login](file:///workspace/shopxo-lvj1bego/services/user.py#L42-L59)、[apps/adminpanel/views.py::login_view](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L49-L73)

无失败计数/锁定/节流；`find_user()` 分别按 username/mobile/email 三次查询（3 条 SQL）且先返回"帐号不存在"、再返回"密码错误"，可直接枚举账号；注册接口也通过"手机号码已存在/邮箱已存在"泄露信息。原系统有 `common_img_verify_state`、`common_verify_interval_time` 等配置，当前完全未接入。

**建议**：统一错误文案"帐号或密码错误"；按 IP+账号做速率限制（如 `django-ratelimit` 或缓存计数）；后台登录叠加验证码/二次验证；`find_user` 改为一次 `Q(username=...) | Q(mobile=...) | Q(email=...)` 查询。

### P1-5 开放重定向（`referer` 参数）

**位置**：[apps/user/views.py#L23-L32](file:///workspace/shopxo-lvj1bego/apps/user/views.py#L23-L32)（注册页同理 L35-L48）

`referer = request.GET.get("referer")` 直接进 `HttpResponseRedirect`。

**实测证据**：

```
POST /user/login/ referer=https://evil.example/phish -> 302 Location: https://evil.example/phish
```

**建议**：`django.utils.http.url_has_allowed_host_and_scheme(referer, allowed_hosts={request.get_host()})` 校验，不通过则回落 `/user/`。

### P1-6 大量未校验的 `int()` 导致 500 + 异常回显

**实测证据**（均返回 500 `ValueError: invalid literal for int()`）：

```
/api/goods/list/?page=abc      /api/order/list/?status=abc   /api/order/list/?page=abc
/category/?category_id=abc     /brand/?brand_id=abc          /user/address/?id=abc
/region/children/?pid=abc      /article/?category_id=abc     /admin/goods/?category_id=abc
/api/goods/detail/?id=abc      /api/order/create/ address_id=abc
```

另外 [services/order.py#L306-L307](file:///workspace/shopxo-lvj1bego/services/order.py#L306-L307) 把内部异常文本直接返回给用户（`fail(f"订单提交失败：{exc}")`），异常里可能带 SQL/表名。

**建议**：统一入口做参数清洗（`services/common.py` 增 `to_int(value, default=0)` / `to_ids(csv)`），视图层改用 `get_object_or_404` 语义；兜底 `except Exception` 只记日志（`logger.exception`），对外返回固定文案。这是"任何扫描器一碰就 500"的系统性问题，建议一次性全量替换。

### P1-7 XSS：属性注入已可复现 + 富文本配置项 `|safe` 无过滤

**① 属性注入（可复现）**：[templates/goods_detail.html#L5](file:///workspace/shopxo-lvj1bego/templates/goods_detail.html#L5)

```django
data-spec-bases='{{ spec_bases_json|safe }}'
```

`spec_bases_json` 由 `json.dumps` 生成（[apps/goods/views.py#L102-L105](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L102-L105)），JSON 不转义单引号，塞进单引号属性即断链。实测把商品 `inventory_unit` 设为 `个' onmouseover='alert(1)` 后页面渲染出：

```
data-spec-bases='[{"id":6331,...,"inventory_unit":"个' onmouseover='alert(1)", ...}]'
```

**② 富文本/配置 `|safe`**：[templates/goods_detail.html#L112](file:///workspace/shopxo-lvj1bego/templates/goods_detail.html#L112)、[templates/article_detail.html#L8](file:///workspace/shopxo-lvj1bego/templates/article_detail.html#L8)、[templates/index.html#L5](file:///workspace/shopxo-lvj1bego/templates/index.html#L5)、[templates/base.html#L90](file:///workspace/shopxo-lvj1bego/templates/base.html#L90)、[templates/closed.html#L8](file:///workspace/shopxo-lvj1bego/templates/closed.html#L8)（公告/版权/关闭原因均来自 `sxo_config`，后台可写）。

**建议**：① 用 `{{ spec_bases_json|json_script:"spec-bases" }}` 输出 `<script type="application/json">` 再在 JS 里 `JSON.parse`，或 `escapejs` + 双引号属性；② 富文本入库时做白名单清洗（`bleach`，只留 `p/br/img/a/table/strong...` 与 `href/src` 白名单），配置项（公告/版权/关闭原因）改为纯文本 + `linebreaksbr`，不要 `|safe`。

### P1-8 性能：后台分类页 771 条 SQL、商品卡片 N+1、首页 38 条 SQL

实测（SQLite，本地数据量）：

| URL | SQL 条数 |
| --- | --- |
| `/admin/category/` | **771** |
| `/`（首页） | 38 |
| `/category/` | 27 |
| `/api/goods/list/?page_size=20` | 23（20 条 → 每件 1 条 `GoodsCategoryJoin` 查询） |
| `/admin/` | 25 |

根因：
- [apps/adminpanel/views.py#L289-L299](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L289-L299)：循环内 `GoodsCategoryJoin.objects.filter(category_id=c.id).count()`（766 个分类 → 766 次）；
- [services/goods.py::goods_card](file:///workspace/shopxo-lvj1bego/services/goods.py#L122-L144)：每件商品单独查分类关联，`goods_cards()` 传入的 `categories` 只省了分类名称，没省关联查询；
- [apps/core/context_processors.py#L15-L23](file:///workspace/shopxo-lvj1bego/apps/core/context_processors.py#L15-L23)：每个渲染页都跑 `category_tree()`（全量分类）+ 导航查询 + 购物车计数。

**建议**：分类商品数用 `values("category_id").annotate(c=Count("goods_id"))` 一次聚合；商品卡片改为 `GoodsCategoryJoin.objects.filter(goods_id__in=ids)` 批量取再拼装（或 `prefetch_related`）；上下文处理器把导航/分类树做 60s 级缓存。

### P1-9 商品详情页"写库放大"：匿名访问也插 `sxo_goods_browse`

**位置**：[apps/goods/views.py#L90-L94](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L90-L94)

每次 GET 都 `GoodsBrowse.objects.create(...)`（匿名写 `user_id=0`）并更新 `goods.access_count`。原系统是**登录用户按 (goods_id,user_id) upsert**（`legacy/app/service/GoodsBrowseService.php`），匿名不写。当前实现：① 表无界增长；② 详情页从"只读"变"每请求一次 INSERT + 一次 UPDATE"，热点商品行锁竞争；③ 爬虫一扫即写爆。

**建议**：仅登录用户 upsert（`update_or_create` 加唯一约束），匿名只做计数缓存（Redis/内存 + 定时落库）；`access_count` 用 `F("access_count") + 1`。

### P1-10 缺少订单超时自动关闭/自动收货定时任务

原系统有 `legacy/app/api/controller/Crontab.php`（`OrderClose` / `OrderSuccess` / `PayLogOrderClose` / `GoodsGiveIntegral`），依据 `common_order_close_limit_time`（默认 30 分钟）、`common_order_success_limit_time`。Django 侧只有 `import_shopxo`、`seed_demo` 两个命令，无任何定时任务。

**影响**：未支付订单永不关闭。若 `common_deduction_inventory_rules=0`（下单即扣库存），库存会被长期占用直至人工干预。

**建议**：新增 `apps/order/management/commands/order_close_timeout.py`（或 Django-Q/Celery beat），按配置扫描 `status=1 and add_time < now-limit` → 关闭 + 回滚库存 + 站内消息，并复用 `order_close()` 保证日志一致；README 补充 crontab 示例。

### P1-11 配置缓存进程内、跨进程不失效

**位置**：[services/config.py#L7-L16](file:///workspace/shopxo-lvj1bego/services/config.py#L7-L16)

`_cache` 是模块级全局，`set_value()` 只 `force=True` 刷新当前进程。多 worker（gunicorn/uwsgi）下后台改"站点开关/SEO"只有 1/N 个进程生效，且无 TTL。

**建议**：用 Django cache 框架（Redis/Memcached）存 `sxo_config` 字典并设短 TTL（如 300s），或版本号失效；`set_value` 后 `cache.delete`。

### P1-12 后台多规格能力缺失（不能增删规格组合）

`goods_form` 只能改已存在 `GoodsSpecBase` 的价格/库存；新增商品强写 `is_exist_many_spec=0`（[apps/adminpanel/views.py#L186](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L186)），无规格类型/规格值/组合的增删逻辑，也无 `sxo_goods_spec_type`、`sxo_goods_spec_value` 的写入路径。README "含多规格价格库存维护"的说法偏乐观，建议在文档中限定为"仅维护既有规格基础值"。

### P1-13 原 PHP 功能遗漏（量化 + 分级）

| 维度 | 原系统 | Django 版 | 覆盖率 |
| --- | --- | --- | --- |
| 控制器 action | 674（index+admin+api） | 94 个视图函数 / 89 条路由 | ~13% |
| Service 文件 | 94 个 `app/service/*.php` | 8 个 `services/*.py` | — |
| 系统配置项（`common_*/home_*`） | 318 个 | 代码中引用 14 个 | ~4% |
| 数据表 | 84 | 84（字段全对齐） | 100% |

**README 已声明未迁移**（可接受，但交付前需与需求方确认）：插件市场与支付插件、多语言 i18n、DIY 页面装修、售后/退款工单、真实支付渠道、短信/邮件验证码、小程序/APP、SQL 控制台与数据导出。

**README 未声明、但实际缺失且影响可用性**（建议补文档或排期）：

| 缺失能力 | 影响 | 关联原实现 |
| --- | --- | --- |
| 权限/角色（RBAC） | `sxo_role`、`sxo_power`、`sxo_role_power`（377 条权限）已导入但**无任何校验**，任何管理员全权限（含删商品、关订单、改配置） | `app/admin/controller/Power.php`、`Role.php` |
| 订单超时关闭/自动完成 | 见 P1-10 | `Crontab.php` |
| 售后/退款 | 已支付订单无法退款，只能"关闭"（见 P0-5） | `OrderaftersaleService.php`、`RefundLog` |
| 附件上传 / 富文本编辑器 | 后台商品图只能手填 URL，无上传、无 `sxo_attachment` 写入 | `Attachment.php`、`Ueditor.php` |
| 商品评价提交 | 只能看不能发；`user_is_comments` 永远是 0 | `Usergoodscomments.php` |
| 用户积分 | 积分表/日志表已建模，无获取/消耗/兑换链路 | `Integrallog.php`、`GoodsGiveIntegral` |
| 多仓库拆单 | 单订单写死 `default_warehouse_id()`，`sxo_warehouse_goods(_spec)` 库存未参与 | `BuyService` 按仓拆单 |
| 物流轨迹 | 只记快递单号，无 `sxo_order_trace_source` 查询 | `Express.php` |
| 第三方登录 | `sxo_user_platform` 未用 | `UserPlatform` |
| 自定义页面/表单 | `sxo_custom_view`、`sxo_form_input*` 未接入 | `Customview.php`、`Forminput.php` |
| 后台内容配置 | 轮播/导航/友链/快捷导航/筛选价格/文章 CRUD 均无后台（只有文章只读列表），`sxo_slider` 等只能改库 | `Slider.php`、`Navigation.php`、`Link.php`、`Article.php` |
| 安全中心 | 无手机/邮箱绑定、无支付密码 | `Safety.php` |
| 站点主开关联动 | 关闭后不阻断 `/pay/notify`，支付成功回调丢失（见 P2-9） | — |

### P1-14 零元订单在"支付成功扣库存"规则下永不扣库存

**实测证据**：`common_deduction_inventory_rules=1` 时下 0 元订单 → `status=2, pay_status=1`，库存 `1512 -> 1512`（未扣减）。因为 0 元单直接置为已支付，之后不会再触发 `pay` 事件。**建议**：0 元订单创建时显式调用 `inventory_deduct(order, "pay")` 与 `sales_count_inc`。

### P1-15 无自动化测试，冒烟脚本直接跑业务库

仓库内无 `apps/*/tests.py`、无 pytest 配置；唯一验证手段 `tools/smoke_test.py` 直连 `db.sqlite3`（非测试库）、写真实订单、跑完不回滚，且用固定金额/固定商品，无法覆盖并发、权限、支付异常分支。

**建议**：把 smoke 改造成 `django.test.TestCase`/pytest-django（`Client` + `transactional_db`），至少补：下单金额/库存边界、支付回调验签与幂等、越权访问（他人订单/地址）、后台各 CRUD、CSRF/未登录拦截。CI 里 `manage.py test` + `check --deploy` 作为门禁。

---

## 4. 建议（P2）

| 编号 | 问题 | 建议 |
| --- | --- | --- |
| P2-1 | `requirements.txt` 仅 `Django>=5.2,<7.0`，无锁文件 | 固定 `Django==5.2.x`，补 `requirements.lock`/`uv.lock`，CI 与生产一致 |
| P2-2 | 分页模板引用 `query_suffix` 但无视图传值 | `?page=2` 会丢 `keyword/status/order_by/category_id`；在各列表视图拼 `query_suffix`（`urllib.parse.urlencode` 去掉 page） |
| P2-3 | `settings.DEFAULT_AUTO_FIELD_WARNING = None` 不是 Django 配置项；`settings.SHOPXO` 与 `services/order.py::STATUS_TEXT` 常量重复 | 删除无效项；常量单一来源（放 `services/order.py`，settings 只留可配置项） |
| P2-4 | 模型无任何 FK/约束（全部裸 `*_id` 整型） | 沿用旧库可理解；建议加 `ForeignKey(..., db_constraint=False, related_name=...)` 获得 ORM 关联能力而不改库结构，或在 service 层补引用校验 |
| P2-5 | 缺关键唯一约束：`sxo_cart(user_id,goods_id,spec)`、`sxo_pay_log.log_no`、`sxo_user.username/mobile/email` | 并发下会产生重复购物车行 / 重复支付单 / 重复注册；先 `exists()` 再 `create()` 不是原子操作 |
| P2-6 | 登录后未轮换 session key | `request.session.cycle_key()`（对应 Django `login()` 行为），降低会话固定风险 |
| P2-7 | 无安全响应头配置（HSTS/SSL 重定向/Secure Cookie/`SECURE_PROXY_SSL_HEADER`/`CSRF_TRUSTED_ORIGINS`） | 见 P0-3；`X_FRAME_OPTIONS` 已是默认 DENY，无需额外处理 |
| P2-8 | 只有 404/500 handler，无 403/405；后台对象不存在时返回 200 + `admin/error.html`（实测 `/admin/goods/form/999999/` → 200） | 补 `handler403/handler405`；后台不存在对象用 `status=404`，避免监控与缓存误判 |
| P2-9 | 站点关闭中间件白名单缺 `/pay`、`/user/login`（[middleware.py#L24-L32](file:///workspace/shopxo-lvj1bego/apps/core/middleware.py#L24-L32)） | 关闭站点时支付回调被 503 拦掉，已付款订单不会置为已支付；白名单加 `/pay/`、`/user/login`、`/user/register` |
| P2-10 | `legacy/` 全量入库（6764 文件，其中 `legacy/vendor` 1891 个、`legacy/public` 2833 个） | 建议移到独立参考仓库或 submodule；至少 `.gitattributes` 标记，避免 clone 与 CI 变慢 |
| P2-11 | 金额全程 `float` 混算（`price_float` → `round(sum(...), 2)` → `Decimal(str(...))`） | 全链路 `Decimal` + `quantize(Decimal("0.01"), ROUND_HALF_UP)`，仅在模板展示层转字符串 |
| P2-12 | `Null` 语义与旧库不一致：94 个字段 SQL 允许 NULL、模型为 `NOT NULL DEFAULT ''` | 当前 `import_shopxo` 已做 NULL→默认值回落（第 192-195 行），Django 独占库时无碍；但**与 PHP 共库**或 MySQL 严格模式下由旧系统写 NULL 会失败。建议核对后统一 `null=True` 或明确"只允许 Django 写入" |
| P2-13 | MySQL 切换与"既有库升级"路径未验证 | README 只给了全新建库流程；对已有 84 张表的线上库需 `migrate --fake-initial` + 数据校验，建议补一节并加 `SHOPXO_DB_ENGINE=mysql` 的 CI 冒烟 |
| P2-14 | `import_shopxo` 失败不报错（SQL 不存在时 `return`） | `raise CommandError`，并对"行数≠预期"给出告警 |
| P2-15 | `apps/design`、`apps/plugins` 仅有模型与迁移，无 view/service/url | 在 README 或 `apps.py` 注明"占位，未接入"，避免误认为已实现 |

---

## 5. 修复优先级建议

**上线前必须（P0 + P1-1/P1-2/P1-3/P1-4）**
1. P0-1 支付回调验签 + 归属校验 + 不可猜 `log_no` + 唯一约束
2. P0-2 线下支付链路修复 + 线下订单状态语义对齐原系统
3. P0-3 配置默认值收紧 + `check --deploy` 归零
4. P0-4 多规格商品价格聚合
5. P0-5 已支付订单关闭/退款约束
6. P0-6 `--flush` 修复
7. P1-1 库存 `select_for_update`/`F()` + 支付幂等
8. P1-2 API 去 `csrf_exempt`（保留 Token 通道）
9. P1-3 密码升级策略、P1-4 登录限速

**可并行（P1 其余 + P2）**：参数清洗防 500（P1-6）、XSS（P1-7）、N+1 与写放大（P1-8/9）、超时关单任务（P1-10）、配置缓存（P1-11）、测试体系（P1-15）。

---

## 6. 关于"极小修复"

按要求本次**未改动任何代码**。以下 3 处属于"一行级"极小修复，若需要我可以单独提交（仍不推送）：

1. `services/pay.py:104`：`result.get("data")` 为 `None` 时先补 `result["data"] = {}`（止血 P0-2 的 500，但不解决语义问题）。
2. `apps/core/management/commands/import_shopxo.py:179-180`：把 flush 移出循环并用 `flushed` 集合去重（P0-6，约 4 行）。
3. `apps/adminpanel/views.py:201-203`：多规格商品用 `Min/Max` 聚合替代 `payload["price"]`（P0-4 的最小改法，需同时改模板 `readonly`）。

其余问题（支付验签、并发锁、CSRF、密码升级、XSS 清洗、N+1、定时任务）均需设计取舍，不属于"极小修复"，建议单独立项。

---

## 附录 A：复现命令

```bash
# 环境
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt

# 基线验证（已通过）
python manage.py check
python manage.py makemigrations --check --dry-run   # No changes detected
python manage.py migrate
python manage.py import_shopxo                       # 5983 行
python manage.py seed_demo
python tools/smoke_test.py                           # 43 项全 PASS

# 安全基线
python manage.py check --deploy                      # 6 warnings

# P0-1 匿名伪造支付（示例，登录后先建单获取 log_no）
#   GET  /pay/gateway/<log_no>/        （匿名，200）
#   POST /pay/notify/<payment>/ log_no=<log_no>&csrfmiddlewaretoken=<cookie 值>
#   → 订单 pay_status 0→1
# P0-2 选择"货到付款"发起支付 → 500 TypeError（services/pay.py:104）
# P0-4 后台编辑任一 is_exist_many_spec=1 的商品并保存 → ValidationError → 500
# P0-6 python manage.py import_shopxo --flush --only region → sxo_region 3447 → 247
```

## 附录 B：本地状态说明

- 已在本地创建并切出审查用分支 `review/django-refactor-0a4db76`（父提交 `f9b99df`，即 `0a4db76`），**未产生任何提交、未推送**；原分支 `trae/agent-0e02c82d019c7c26`、`master` 未动。
- 工作区 `db.sqlite3` 为上述验证生成的本地库，已被 `.gitignore` 忽略，`git status` 干净。
- 报告内所有代码引用均指向该提交的检出文件。
