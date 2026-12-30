# ShopXO Django 重构代码审查报告（v4 · 第四轮复审）

- 复审对象：`django-refactor` @ `f30b02b67`（在 `db49b71ad` 之后新增 **7 个提交**：N-03 ~ N-09 + D-05 / O-01）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review4-f30b02b6`
- 复审方式：逐提交读 diff → 重建数据库跑全链路（`check` / `check --deploy` / `migrate` / `import_shopxo` / `seed_demo` / `smoke_test`）→ 对上一轮 9 项问题逐条重放 → 全站参数模糊测试 + 支付/退款/库存/关单回归
- 立场：**只审查，未修改任何代码、未提交、未推送**

## 复审结论

| 维度 | 结论 |
| --- | --- |
| 上一轮问题 | **7 项完全修复**（N-03 / N-04 / N-05 / N-06 / N-08 / N-09 / D-05+O-01）、**1 项部分达成**（N-07：支付日志已关闭，但收银台页面仍可打开） |
| 阻断项 | **本轮无阻断项**：上一轮的资损级缺陷 N-03 已彻底关闭（实测配置不完整时渠道直接不可用、不生成支付日志、回调拒收） |
| 是否引入新问题 | 未发现功能/安全回归；新增 1 处工程性问题（`AppConfig.ready()` 内做数据库查询，触发 Django `RuntimeWarning`）与若干文档/一致性问题（见第 2 节） |
| 质量验证 | `check` 无问题；生产变量下 `check --deploy` = **0 issues**；`makemigrations --check` 无漂移；`smoke_test` **257 项全 PASS**（v3 为 226）；GET/POST 参数模糊测试 **0 个 500**（v3 为 10 处） |
| 总体建议 | 代码层面已可进入**内部验收 / 演示 / 小流量灰度**；上线前仍需完成运维侧事项（cron 或 systemd timer 调度超时关单、MySQL 实测）与历史遗留 P1-3 / P1-9 / P1-11 |

本轮数据：`import_shopxo` 5983 行、地区 3447 行；工程规模 **126 路由 / 128 视图 / 17 个 service / 71 个模板**；仓库共 35 个提交。

---

## 1. 上一轮问题逐项复核

### N-03 真实渠道配置不完整时静默回退模拟支付 —— ✅ 已修复（本轮最关键）

修复内容：[services/pay.py#L234-L280](file:///workspace/shopxo-lvj1bego/services/pay.py#L234-L280) 新增 `mock_fallback_allowed()`，`_resolve()` 增加 `available` 标记并对"真实渠道未配置 + 未开调试开关"返回 `gateway=None`；[#L321-L340](file:///workspace/shopxo-lvj1bego/services/pay.py#L321-L340) `pay_begin()` 直接报错且**不生成支付日志**；[#L297-L315](file:///workspace/shopxo-lvj1bego/services/pay.py#L297-L315) `available_payments()` 隐藏不可用渠道；[#L378-L400](file:///workspace/shopxo-lvj1bego/services/pay.py#L378-L400) `mock=1` 回调仅在调试开关开启时接受；[#L271-L285](file:///workspace/shopxo-lvj1bego/services/pay.py#L271-L285) 新增启动自检 `check_channels()`。

实测（微信配置了 5 项、仅缺 `platform_public_key`，即上一轮可"0 元支付成功"的场景）：

```
_resolve(WeChat): available=False, configured=False, gateway=None
hint: 微信支付渠道未配置（缺少：平台证书/公钥），暂不可用，请联系管理员
收银台展示渠道: ['MockPay', 'CashPayment']          ← 微信已隐藏
pay_begin: -1 …暂不可用… | 新增支付日志: 0 条        ← 不再产生可支付单
未开调试键时 mock=1 回调: {"code":-1,"msg":"微信支付渠道未配置，已拒绝回调"}
SHOPXO_PAY_MOCK_FALLBACK=1 后: available=True, gateway=MockGateway, pay_begin code=0 fallback=True
后台 common_pay_mock_fallback_allow=1 同样生效；恢复为 0 后渠道重新隐藏
```

结论：**上一轮的资损路径已闭环**，调试回退被收敛到显式开关（环境变量或后台开关），且默认关闭。

### N-04 邮件验证码 console 明文 —— ✅ 已修复

[services/notify.py#L144-L160](file:///workspace/shopxo-lvj1bego/services/notify.py#L144-L160) 新增 `email_console_allowed()`（DEBUG / `SHOPXO_EMAIL_DEBUG` / 后台 `common_email_console_allow`）；[#L260-L290](file:///workspace/shopxo-lvj1bego/services/notify.py#L260-L290) 生产未配 SMTP 直接失败并写 reason，`template_value` / `template_var` 一律 `mask_code()`。实测：

```
DEBUG=1 发送: 验证码已发送
EmailLog.template_var: {"code": "6****1", "masked": true} | 含明文: False
DEBUG=0 发送: 邮件发送失败：生产环境禁止邮件调试模式，请配置 SMTP 或显式开启调试开关
被拒日志 status=2，无明文
```

### N-05 退款按"当前配置"判定导致真实渠道误按 mock 记账 —— ✅ 已修复

[services/aftersale.py#L273](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L273) 渠道改为以 `pay_log.payment`（历史支付渠道）为准；[#L360-L377](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L360-L377) 新增 `_pay_log_fallback()` / `_real_channel_paid()`，`fallback_mock=true` 的模拟回退单才允许按模拟渠道退款；[#L378-L395](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L378-L395) `refund_channel_state()` 同步。

实测（支付宝订单、插件全部清空配置）：

```
refund_channel_state(order) -> True（识别为真实渠道）
后台同意退款 -> "「支付宝」为真实支付渠道，系统未接入渠道退款接口，请先在渠道后台完成原路退款…"
RefundLog 是否写入: False ✅（不再假记账）
fallback_mock=true 的订单 -> True→False，同意退款 "退款完成"（按模拟记账，符合预期）
```

### N-06 剩余入口非法数字参数 500 —— ✅ 已修复

本轮把地区 `pid`、地址 `id`、地址保存/删除、售后申请/取消/退货/后台操作、售后列表 `status`、下单 `address_id`、购物车 `cart_id`、通知日志 `status` 等统一改为 `safe_int()`（[apps/user/views.py#L186-L210](file:///workspace/shopxo-lvj1bego/apps/user/views.py#L186-L210)、[services/aftersale.py#L100-L110](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L100-L110)、[services/aftersale.py#L400-L415](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L400-L415)、[services/user.py#L252-L254](file:///workspace/shopxo-lvj1bego/services/user.py#L252-L254) 等），列表 `status` 非法值改为 `qs.none()`。

实测（与 v3 同一套脚本）：

```
GET 模糊测试：102 条路由 × 15 个非法参数 -> 500/异常 0（v3 为 4）
后台 GET 模糊测试 -> 0（v3 为 1）
前台/后台/API POST 非法参数 18 项 -> 全部 200/302/404，无 500（v3 为 6）
```

### N-07 自动关单同步关闭支付日志 / N-08 仅处理待付款 —— N-07 ⚠️ 部分达成，N-08 ✅

[services/order.py#L550-L580](file:///workspace/shopxo-lvj1bego/services/order.py#L550-L580) 新增 `_close_order_pay_logs()` 并在关单事务内调用；[#L581-L600](file:///workspace/shopxo-lvj1bego/services/order.py#L581-L600) 候选只取 `status=1`。实测：

```
关单前 pay_log.status: 0 -> 关单后: 2 ✅
待确认（status=0）订单: 未被关闭 ✅
```

⚠️ 但收银台页面**仍返回 200**（[apps/order/views.py#L152-L165](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L152-L165) 未校验 `pay_log.status`），仍展示"确认支付"按钮，点击后才被回调拦截；与 README「收银台不可再打开」的表述不符（见 O-04）。

### N-09 文档与配置样例 —— ✅ 已修复

[services/pay_wechat.py#L8-L16](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L8-L16) docstring 已改为"缺失即渠道不可用/回调拒收"；[.env.example](file:///workspace/shopxo-lvj1bego/.env.example#L22-L34) 补入 `SHOPXO_ORDER_AUTO_CLOSE_MINUTES`、`SHOPXO_TRUSTED_PROXIES`、`SHOPXO_SMS_DEBUG`、`SHOPXO_EMAIL_DEBUG`、`SHOPXO_PAY_MOCK_FALLBACK`；`settings.py` 头部说明同步。

### D-05 / O-01 依赖与部署说明 —— ✅ 已修复（有 1 处降级缺失）

[requirements.txt#L4-L6](file:///workspace/shopxo-lvj1bego/requirements.txt#L4-L6) 新增 `Pillow>=10.0`；README 补依赖后果与 cron / systemd timer 部署示例（[README.md#L171-L215](file:///workspace/shopxo-lvj1bego/README.md#L171-L215)）。

实测（安装 Pillow 13.0.0）：

```
/pay/qrcode/<log_no>/  owner -> 200, image/png, 725 bytes ✅
                       anon  -> 403 ✅
```

⚠️ 未安装 Pillow 时该接口抛 `ModuleNotFoundError: No module named 'PIL'` → HTTP 500（实测），建议改为 503/占位图（见 O-06）。

---

## 2. 本轮新发现（无阻断项）

### O-02【建议·中】`AppConfig.ready()` 内执行数据库查询，触发 Django 官方告警

- 代码：[apps/core/apps.py#L9-L16](file:///workspace/shopxo-lvj1bego/apps/core/apps.py#L9-L16) 在 `ready()` 调用 `check_channels()`，[services/pay.py#L271-L285](file:///workspace/shopxo-lvj1bego/services/pay.py#L271-L285) 会查 `sxo_payment` 与插件配置表
- 实测（`python -X dev manage.py check`）：

```
RuntimeWarning: Accessing the database during app initialization is discouraged.
To fix this warning, avoid executing queries in AppConfig.ready() or when your app modules are imported.
```

- 影响：每条 `manage.py` 命令、每个 gunicorn worker 启动都会多一次 DB 往返并输出 2 条告警日志；数据库未就绪时异常被 `except Exception` 静默吞掉（功能不错，但会掩盖自检自身的问题）；若线上用 `-W error::RuntimeWarning` 启动，自检会被完全跳过。
- 建议：改为 Django system check（`@register(Tags.security)`）或独立管理命令 `manage.py check_pay_channels`，由部署流程/健康检查调用；至少要放到首次请求懒执行。

### O-03【建议】`order_auto_close --dry-run` 与真实执行的过滤条件不一致

- 代码：[apps/order/management/commands/order_auto_close.py#L39](file:///workspace/shopxo-lvj1bego/apps/order/management/commands/order_auto_close.py#L39) 仍为 `status__in=(0, 1)`，而真实执行（[services/order.py#L590](file:///workspace/shopxo-lvj1bego/services/order.py#L590)）已是 `status=1`
- 实测：

```
--dry-run   -> 待关闭：2026…362118 / 2026…3808488（两笔 status=0 待确认）
实际执行    -> 已自动关闭 0 笔
```

- 建议：dry-run 同步改为 `status=1`，避免运维按预览判断关单量。

### O-04【建议】N-07 收银台仍可打开（README 表述过强）

- 现象：超时关单后 `pay_log.status=2`，但 `/pay/gateway/<log_no>/` 对本人仍返回 **200** 并显示"确认支付"按钮，点击后回调返回"支付单已关闭，不能重复支付"
- 代码：[apps/order/views.py#L152-L165](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L152-L165) 只校验归属，未校验 `pay_log.status`
- 建议：`status != 0` 时直接渲染"支付已关闭/已完成"终态（或 404），并把 README 措辞与实现对齐

### O-05【建议】README 依赖说明与 N-03 策略冲突

[README.md#L37-L38](file:///workspace/shopxo-lvj1bego/README.md#L37-L38) 仍写"未安装时真实渠道**自动回退为模拟支付**，演示链路不受影响"；N-03 之后未配置渠道是**不可用**（除显式开启调试开关）。建议改为"未安装/未配置时该渠道在收银台不可用；调试可开启 `SHOPXO_PAY_MOCK_FALLBACK=1` 回退模拟支付"。

### O-06【建议】缺少 Pillow 时二维码接口 500

- 实测：卸载 Pillow 后 `/pay/qrcode/<log_no>/` 抛 `ModuleNotFoundError`（HTTP 500）；D-05 仅在 README 说明"会报错"，未做降级
- 建议：`try: import qrcode / PIL` 失败时返回 503 或文字提示页，避免白屏 500；`cryptography` 缺失同理（此时渠道已 fail-closed，不会误放行）

### O-07【建议·低】前台错误文案回显内部配置项

`pay_begin()` 失败时直接返回 `_resolve()` 的 hint（含"缺少：应用 APPID、应用私钥、支付宝公钥"等），会把后端配置缺项暴露给买家（[services/pay.py#L321-L340](file:///workspace/shopxo-lvj1bego/services/pay.py#L321-L340)）。建议前台只回"该支付方式暂不可用，请选择其他方式"，详情仅进日志/后台。

### O-08【建议·低】后台支付方式页未标注"渠道不可用"

`/admin/payment/` 实测 200 但页面无"未配置/暂不可用"提示（插件页有 hint，支付方式页没有）；运营可能误以为通道可用。建议在支付方式列表增加可用性标记（数据源：`_resolve(payment.payment)["available"]`）。

### O-09【建议·低】文档/实现小不一致

- [services/aftersale.py#L371-L373](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L371-L373) docstring 仍写"（受当前插件配置影响）"，实际已改为不受当前配置影响；
- [services/cart.py#L86](file:///workspace/shopxo-lvj1bego/services/cart.py#L86)、[#L147](file:///workspace/shopxo-lvj1bego/services/cart.py#L147) `from services.common import safe_int,  fail, ok` 仍有双空格。

### O-10【建议·低】无支付日志的已支付真实渠道订单仍走旧判定

`_refund()` 仅在 `pay_log` 存在时按历史渠道判定（[services/aftersale.py#L273-L276](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L273-L276)）；若订单"已支付 + 支付方式=Alipay"但找不到 `sxo_pay_log`（历史迁移缺行、后台改单、异常补单），仍回退"当前配置"判定。实测此类订单退款直接"退款完成"且 `RefundLog.mode=mock`。建议对 `payment.payment ∈ 真实渠道白名单` 一律按真实渠道处理（无需看配置）。

---

## 3. 前几轮 P1 / P2 状态跟踪

| 编号 | 问题 | v4 状态 | 说明 |
| --- | --- | --- | --- |
| P1-1 | 库存并发/超卖 | ✅ | 条件更新 + 预占日志幂等；本轮回归：3 单预占 1513→1510，关单后回到 1513 |
| P1-2 | API 大量 `csrf_exempt` | ✅ | 仅保留登录/注册/验证码/回调；`GET /api/csrf/` 供纯 API 客户端 |
| P1-3 | `md5(salt+pwd)` 弱口令 | ❌ | 未变（[services/user.py#L22-L23](file:///workspace/shopxo-lvj1bego/services/user.py#L22-L23)），建议登录后透明升级 |
| P1-4 | 登录限速/可枚举 | ⚠️ | 换 8 个 XFF 仍锁定 600 秒；错误文案仍区分"帐号不存在/密码错误" |
| P1-5 | 开放重定向 | ✅ | 未变 |
| P1-6 | int() 500 | ✅ | 本轮清零（GET/POST 模糊测试 0 异常） |
| P1-7 | XSS 富文本 `|safe` | ⚠️ | 规格数据走 `json_script`；`goods.content_web`/`article.content`/公告/DIY HTML 仍免清洗 |
| P1-8 | 后台 N+1 | ✅ | `/admin/category/` 6 条 SQL |
| P1-9 | 匿名写浏览记录 | ❌ | 实测匿名访问仍新增 1 行 `sxo_goods_browse`（[apps/goods/views.py#L101-L104](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L101-L104)） |
| P1-10 | 缺定时任务 | ⚠️ | 超时关单已有命令 + 部署说明（需运维落地）；自动收货等仍缺 |
| P1-11 | 配置缓存跨进程 | ❌ | 仍为进程内全局缓存；限速/验证码依赖 LocMemCache |
| P1-12 | 后台规格增删 | ❌ | 仍只有价格/库存维护与区间回写 |
| P1-13 | 原 PHP 功能遗漏 | ⚠️ | 仍缺 RBAC 权限校验、附件上传/富文本编辑器、评价提交、积分、多仓拆单、物流轨迹、第三方登录、安装向导 |
| P1-14 | 零元订单库存 | ✅ | 未回归 |
| P1-15 | 自动化测试 | ⚠️ | `smoke_test` 257 项断言；仍无 `manage.py test` 用例 |
| P2-1 | 依赖未锁定 | ❌ | 仍为 `>=` 范围（新增 Pillow 同样未锁） |
| P2-2 | 分页丢筛选 | ❌ | 仍无 `query_suffix` |
| P2-3 | 无效 check 项/常量重复 | ❌ | `DEFAULT_AUTO_FIELD_WARNING = None` 仍在（[shopxo/settings.py#L178](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L178)） |
| P2-4 / P2-5 | 无 FK、缺唯一约束 | ❌ | 沿用旧库 |
| P2-6 | 登录未 `cycle_key` | ❌ | 仍直接写 `session["user_id"]`，存在会话固定风险 |
| P2-7 | MySQL 路径 | ⚠️ | 本轮仍只在 SQLite 验证 |

---

## 4. 结论与建议顺序

1. **运维闭环（上线前置）**：按 README 配置 cron 或 systemd timer 执行 `order_auto_close`；生产设置 `SHOPXO_DEBUG=0`、`SHOPXO_TRUSTED_PROXIES`、`SHOPXO_SECRET_KEY`，并确认 `common_pay_mock_fallback_allow=0`；
2. **O-02**：把启动自检从 `AppConfig.ready()` 挪到 system check / 独立命令，消除 `RuntimeWarning` 与每进程 DB 往返；
3. **O-04 / O-05 / O-03**：收银台终态、README 依赖表述、dry-run 过滤条件三处一致性修正（改动量都很小）；
4. **O-06 / O-07 / O-08**：二维码缺依赖降级、前台错误文案泛化、后台支付方式可用性标记；
5. **历史遗留**：P1-3（口令升级）、P1-9（匿名浏览写库）、P1-11（配置缓存）、P2-6（`cycle_key`）建议排入下一迭代；P2-7 需在 MySQL 上跑一遍 `migrate` + `smoke_test`。

综合判断：**本轮修复质量高、无回归、无阻断**；代码层面达到内部验收与灰度标准，剩余问题均为工程性/一致性/历史遗留项。

---

## 5. 本地验证环境（可复现）

```bash
python3 -m venv /tmp/venv && /tmp/venv/bin/pip install "Django>=5.2,<6.0" cryptography qrcode "Pillow>=10.0"
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=testserver,localhost,127.0.0.1

rm -f db.sqlite3
python manage.py migrate --noinput
python manage.py import_shopxo      # 5983 行 / 地区 3447 行
python manage.py seed_demo

python manage.py check                                                    # no issues
SHOPXO_DEBUG=0 SHOPXO_SECRET_KEY='<50+ 位随机>' SHOPXO_ALLOWED_HOSTS=example.com SHOPXO_HTTPS=1 \
  python manage.py check --deploy                                         # 0 issues
python manage.py makemigrations --check --dry-run                         # No changes detected
python tools/smoke_test.py                                                # 257 PASS / 0 FAIL

python manage.py order_auto_close --dry-run
python manage.py order_auto_close
python -X dev manage.py check                                             # 可见 ready() 的 RuntimeWarning
```

本轮审查脚本（临时目录，不入库）：`/tmp/v13.py`（N-03/N-04/N-05/N-07/N-08/D-05 + 回归）、`/tmp/fuzz.py`（102 条路由参数模糊测试）、`/tmp/v12.py`（POST 非法参数）。

## 6. 本次审查的本地状态

- 工作分支：`review4-f30b02b6`（指向 `f30b02b67`），**未新增提交、未推送**；
- 代码零改动（`git status` 除被忽略的 `db.sqlite3` 外无变更）；
- 历史基线：v2 `/home/trae/review/report_v2_7a92168.md`、v3 `/home/trae/review/report_v3_db49b71a.md`。
