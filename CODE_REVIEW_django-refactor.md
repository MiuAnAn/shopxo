# ShopXO Django 重构代码审查报告（v2 · 复审）

- 复审对象：`django-refactor` @ `7a9216841`（在原 `0a4db76` 之后新增 16 个提交，其中 **9 个修复提交** + 7 个功能提交）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review/django-refactor-7a92168-v2`
- 复审方式：逐提交读 diff + 重跑全链路（`check` / `migrate` / `import_shopxo` / `seed_demo` / `smoke_test`）+ 对上一轮每个阻断项重放攻击脚本
- 立场：只审查，未修改代码、未提交、未推送

## 复审结论

| 维度 | 结论 |
| --- | --- |
| 上一轮 6 个阻断 | **全部修复**，均有实测证据（见第 1 节） |
| 修复是否引入回归 | 发现 **1 处高影响设计副作用**（库存改为下载单即预占 + 仍无超时关单）、**1 处验签可降级**、若干中低风险项（见第 2 节） |
| 质量验证 | `check` 通过；生产变量下 `check --deploy` = **0 issues**；`makemigrations --check` 无漂移；`smoke_test` **173 项全 PASS** |
| 总体建议 | 阻断项已清零，具备演示与内部验收条件；**上线前需先解决 R-1（库存预占 + 无自动关单）与 R-2（微信验签可跳过）** |

本地实测数据（`import_shopxo`）：84 张表、5983 行、3447 条地区，与 v1 一致；功能面从 89 路由/94 视图扩展到 **125 路由 / 136 视图 / 17 个 service / 71 个模板**。

---

## 1. 6 个阻断项复核（逐项实测）

### P0-1 支付回调伪造 —— ✅ 已修复

修复方式：`/pay/notify/<channel>/` 与 `/api/pay/notify/<channel>/` 统一入口（[apps/order/views.py#L146-L175](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L146-L175)、[services/pay.py#L337-L351](file:///workspace/shopxo-lvj1bego/services/pay.py#L337-L351)）；模拟/回退渠道改为「会话用户 == 支付单归属人」校验（[services/pay.py#L108-L122](file:///workspace/shopxo-lvj1bego/services/pay.py#L108-L122)），真实渠道改为 RSA2/RSA2048 验签 + 金额校验。

实测（同一 `log_no` 四种身份）：

| 场景 | 结果 | 期望 |
| --- | --- | --- |
| 匿名 POST `/pay/notify/MockPay/` | `pay_status=0`，`pay_log.status=0` | 拒绝 ✅ |
| 匿名 POST `/api/pay/notify/MockPay/` | `pay_status=0` | 拒绝 ✅ |
| 他人登录会话 POST | `pay_status=0` | 拒绝 ✅ |
| 下单本人 POST | `pay_status=1`、`pay_log.status=1` | 成功 ✅ |
| 重复回调 | 幂等，仍为已支付 ✅ | 幂等 ✅ |
| 支付宝篡改金额/签名 | `支付宝回调验签失败`（smoke 断言） | 拒绝 ✅ |
| 微信错误签名 | 被拒绝（smoke 断言） | 拒绝 ✅ |

### P0-2 线下支付 500 且语义错误 —— ✅ 已修复

修复方式：`UnderLineGateway.pay()` 改为只推进订单到「待发货 + 未支付」并关闭在线支付日志（[services/pay.py#L125-L172](file:///workspace/shopxo-lvj1bego/services/pay.py#L125-L172)），与 `legacy/app/service/BuyService.php:843` 的原逻辑对齐。

实测：

```
选择货到付款 -> HTTP 302，order.status=2，pay_status=0，is_under_line=1，pay_log.status=2（已关闭）
后台「线下收款确认」 -> pay_status=1
```

不再 500，也不再「下单即已支付」。

### P0-3 生产配置不安全 —— ✅ 已修复

[shopxo/settings.py#L22-L40](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L22-L40)：`DEBUG` 默认 `0`；非 DEBUG 且缺 `SHOPXO_SECRET_KEY` 时抛 `ImproperlyConfigured`；`ALLOWED_HOSTS` 默认 `localhost,127.0.0.1,[::1]`；新增 `SHOPXO_HTTPS / HSTS / CSRF_TRUSTED_ORIGINS / SECURE_PROXY_SSL_HEADER` 等。

实测：

```
默认环境            -> ImproperlyConfigured（拒绝启动）✅
SHOPXO_DEBUG=1      -> System check identified no issues ✅
生产变量 + --deploy -> System check identified no issues（v1 为 6 warnings）✅
伪造 Host 头        -> DisallowedHost（v1 可直通）✅
```

README 与 `.env.example` 已同步说明（本地需 `export SHOPXO_DEBUG=1`）。

### P0-4 后台多规格商品编辑 500 / 价格区间被抹平 —— ✅ 已修复

修复方式：新增 `parse_price_range()` 兼容 `4500.00-5500.00` 写法，新增 `sync_goods_price_summary()` 按规格基础值回写区间与总库存（[apps/adminpanel/views.py#L172-L215](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L172-L215)）。

实测（多规格商品原值区间提交）：

```
编辑前 min/max/price: 4500.00 / 5500.00 / 4500.00-5500.00
保存(区间原值) -> 302
编辑后 min/max/price: 4500.00 / 5500.00 / 4500.00-5500.00   ← 不再 500，区间未被抹平
```

### P0-5 关闭已支付订单不退钱 —— ✅ 已修复

`order_close()` 对 `pay_status in (1,3)` 直接拒绝（[services/order.py#L504-L522](file:///workspace/shopxo-lvj1bego/services/order.py#L504-L522)），并新增完整售后/退款链路（[services/aftersale.py#L260-L330](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L260-L330)）写 `sxo_refund_log`、回写 `refund_price/pay_status`、全额退款自动关闭订单并回滚库存。

实测：

```
关闭已支付订单 -> "订单已支付，请通过售后/退款流程处理" ✅
售后申请 -> 后台同意 -> "退款完成"
订单 status=6、pay_status=2、refund_price=2100.12（全额）
库存 1502 -> 1503（回滚 1 件）、RefundLog=1 ✅
```

### P0-6 `import_shopxo --flush` 丢数据 —— ✅ 已修复

[apps/core/management/commands/import_shopxo.py#L178-L188](file:///workspace/shopxo-lvj1bego/apps/core/management/commands/import_shopxo.py#L178-L188)：先解析全部 INSERT，再按表去重清空，最后统一导入。

实测：`import_shopxo --flush --only region` → 清空后仍导入 **3447 行**（v1 为 247 行）。

---

## 2. 修复引入的回归 / 新风险

### R-1【重要·高】库存改为「下单即预占」，但订单超时自动关闭仍未实现 → 未支付订单可长期锁死库存

- 代码：[services/order.py#L309-L316](file:///workspace/shopxo-lvj1bego/services/order.py#L309-L316)（规则 0/1 在下单时即调用 `inventory_deduct` 预占）、[services/order.py#L115-L160](file:///workspace/shopxo-lvj1bego/services/order.py#L115-L160)（条件更新 `inventory__gte`）
- 现状：管理命令仍只有 `import_shopxo` / `seed_demo`，**没有** 原系统 `Crontab::OrderClose`（`common_order_close_limit_time`，默认 30 分钟）对应的实现
- 实测：

```
连续下 3 个未支付订单：库存 1502 -> 1499（预占 3 件），订单状态 (1,待付款)
2 小时后（无任何机制）库存仍被占用，只有用户主动取消或管理员关闭才释放
撤销后库存恢复 1502 ✅
```

- 影响：任意注册用户可反复下单不付款，逐步锁死全部库存（v1 中库存只在支付时扣减，不存在该放大效应）。这是本次"防超卖"修复带来的**新业务风险**。
- 建议（三选一）：
  1. 补 `order_close_timeout` 管理命令 + 调度（推荐，同时补齐原系统能力）：扫描 `status=1 and add_time < now - common_order_close_limit_time` → 复用 `order_close()` 回滚；
  2. 库存改为「预占表 + 过期时间」，超时自动释放；
  3. 库存仍在支付时扣减，用 `select_for_update()` / 条件更新防超卖（去掉下单预占）。
- 另：`inventory_deduct` 中商品级 `Goods.objects.filter(...).update(...)` 的返回值未校验（[services/order.py#L140-L146](file:///workspace/shopxo-lvj1bego/services/order.py#L140-L146)），当 `goods.inventory < need` 而规格库存充足时，规格已扣减、商品总库存不变，会出现两者漂移。

### R-2【重要】微信支付回调在未配置平台公钥时「跳过验签」

- 代码：[services/pay_wechat.py#L121-L126](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L121-L126)（`is_configured` 不包含 `platform_public_key`）、[services/pay_wechat.py#L176-L190](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L176-L190)（`if platform_key:` 才验签）
- 影响：生产若只填了 `app_id/mch_id/private_key/api_v3_key` 而漏填平台公钥，回调**不做签名校验**。目前仍靠 AES-256-GCM 解密（无 APIv3 密钥者无法构造合法密文）兜底，不能直接伪造，但缺少时间戳/重放防护，且不符合微信接入规范；同时未校验解密体里的 `mchid/appid`。
- 建议：`is_configured` 增加 `platform_public_key`，缺配置直接「未配置→回退/禁用」，不要静默降级；补 `Wechatpay-Timestamp` 5 分钟窗口校验与 `mchid/appid` 校验。

### R-3【建议】API 路径的 CSRF 失败返回 HTTP 200

[apps/core/views.py#L101-L107](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L101-L107) 对 `/api/` 返回 `JsonResponse(code=-101)` 但状态码 200；非 API 路径正确返回 403。实测：

```
POST /api/user/address/save/ （无 token）-> 200 {"code": -101}   ← 保护生效但状态码失真
POST /user/profile/         （无 token）-> 403
```

建议 API 分支返回 `status=403`，避免客户端/监控把「被拦截」当成功。

### R-4【建议】仍有 6 处未校验 `int()` 会 500

上一轮「7 个入口」已修（含 `/api/order/list/`、`/category/`、`/brand/` 等，实测已 200），但以下仍 500：

```
/region/children/?pid=abc            -> ValueError（apps/user/views.py#L251-L257）
/user/address/?id=abc                -> ValueError
/article/?category_id=abc            -> ValueError（apps/core/views.py）
/api/goods/detail/?id=abc            -> ValueError（apps/goods/views.py）
/admin/goods/?category_id=abc        -> ValueError（apps/adminpanel/views.py）
POST /order/pay/<id>/ payment_id=abc -> ValueError（services/pay.py#L297 pay_begin）
```

建议统一用已提供的 `services.common.safe_int()` 覆盖剩余入口（含 `pay_begin` 的 `payment_id`）。

### R-5【重要·中】登录限速可被 `X-Forwarded-For` 伪造绕过

- 代码：[services/security.py#L16-L24](file:///workspace/shopxo-lvj1bego/services/security.py#L16-L24) 无条件信任 `X-Forwarded-For`
- 实测：

```
同一账号连续失败 5 次 -> 锁定 600 秒，锁定期内正确密码也被拒 ✅（功能有效）
但每次请求换一个 XFF（10.0.0.1/2/3...）-> 永不触发锁定 ❌
```

- 建议：默认只取 `REMOTE_ADDR`；仅在显式配置 `TRUSTED_PROXY_IPS`/`USE_X_FORWARDED_FOR=1` 时解析 XFF 的**最右侧**可信地址；或限速键同时叠加「账号」维度（纯账号计数 + 账号+IP 双阈值）。

### R-6【重要·中】短信/邮件验证码默认「console 模式」把验证码打到 stdout 并明文落库

- 代码：[services/notify.py#L143-L149](file:///workspace/shopxo-lvj1bego/services/notify.py#L143-L149)、[services/notify.py#L235-L241](file:///workspace/shopxo-lvj1bego/services/notify.py#L235-L241)
- 现状：短信插件未配置或平台为 `console` 时，验证码 `print` 到标准输出，并写入 `sxo_sms_log.template_var` / `request_params`（明文）
- 影响：生产忘记配置短信渠道时，「手机验证码登录/注册」等于旁路——能从日志或库表读到验证码的人即可登录任意手机号
- 建议：非 DEBUG 且渠道未配置时 **fail closed**（返回「短信渠道未配置」，参考 P0-3 的 SECRET_KEY 策略）；日志脱敏验证码；`sxo_sms_log` 不落明文验证码或用可配置开关

### R-7【建议】支付单信息可匿名读取

`/pay/gateway/<log_no>/`、`/pay/wechat/<log_no>/`、`/pay/qrcode/<log_no>/` 均无登录/归属校验，实测匿名 `200`，页面含支付单号、金额、商品标题（微信页还下发 `code_url` 二维码）。
建议至少要求登录且 `pay_log.user_id == request.user.id`（真实渠道回调不受影响）。

### R-8【建议】真实渠道退款仍按「模拟」记账

[services/aftersale.py#L308-L318](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L308-L318) 的 `RefundLog.return_params` 固定写 `{"mode": "mock"}`，未调用支付宝 `alipay.trade.refund` / 微信退款接口 → 已接入真实渠道时会出现「系统显示已退款、渠道实际未退」。
建议在 `_refund()` 中按 `order.payment` 分派真实退款，失败则不落 `RefundLog` 成功态。

---

## 3. 上一轮 P1 / P2 状态跟踪

| 编号 | 上轮问题 | 状态 | 说明 |
| --- | --- | --- | --- |
| P1-1 | 库存/销量并发无锁、超卖 | ✅ 已修复 | 条件更新 + 预占日志幂等；实测不重复扣减、取消回滚正确（副作用见 R-1） |
| P1-2 | API 13 个 `csrf_exempt` | ✅ 已修复 | 仅保留 5 个必要端点（登录/注册/验证码/支付回调），实测写接口无 token 被拦（状态码见 R-3） |
| P1-3 | `md5(salt+pwd)` 弱口令 | ❌ 未修复 | 新注册仍用 MD5；建议保留兼容字段 + 登录后透明升级到 PBKDF2/Argon2 |
| P1-4 | 登录无限速/可枚举 | ✅ 基本修复 | 5 次锁定 10 分钟（前台/后台/验证码）；仍可被 XFF 绕过（R-5）；错误文案仍区分「帐号不存在」 |
| P1-5 | 开放重定向 | ✅ 已修复 | `safe_redirect_url()`；实测 `referer=https://evil.example` → `/user/` |
| P1-6 | 未校验 int 导致 500 | ⚠️ 部分修复 | 主要入口已修，仍有 6 处（R-4） |
| P1-7 | XSS（属性注入 + `|safe`） | ⚠️ 部分修复 | 规格数据改 `json_script`，实测 `</script><script>` 已转义 ✅；富文本/配置项（`goods.content_web`、`article.content`、公告、版权、DIY HTML、自定义页面 JS）仍 `|safe` 且无清洗 |
| P1-8 | 后台分类 771 条 SQL、商品卡 N+1 | ✅ 已修复 | `/admin/category/` 771 → **6** 条 SQL；商品卡批量取分类 |
| P1-9 | 详情页匿名写 `sxo_goods_browse` | ❌ 未修复 | 实测匿名访问仍新增 1 行（[apps/goods/views.py#L103](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L103)） |
| P1-10 | 缺订单超时关闭/自动收货任务 | ❌ 未修复 | 无新管理命令；叠加 R-1 后影响放大 |
| P1-11 | 配置缓存跨进程不一致 | ❌ 未修复 | [services/config.py](file:///workspace/shopxo-lvj1bego/services/config.py#L7-L16) 仍是模块级全局；且新增限速/验证码缓存同样依赖 LocMemCache（README 已提示需配 Redis） |
| P1-12 | 后台无法增删规格组合 | ⚠️ 部分修复 | 价格/库存维护与区间回写已完善；仍无规格类型/规格值/组合的增删 |
| P1-13 | 原 PHP 功能遗漏 | ✅ 大幅收敛 | 新增插件市场、多语言、DIY 装修、售后/退款、支付宝/微信真实渠道、短信/邮件验证码；**仍缺**：RBAC 权限（`sxo_role/power` 依旧无校验）、附件上传/富文本编辑器、商品评价提交、积分、多仓库拆单、物流轨迹、第三方登录、定时任务、安装向导 |
| P1-14 | 零元订单不扣库存 | ✅ 已修复 | 实测 0 元订单库存 -1 |
| P1-15 | 无自动化测试 | ⚠️ 部分修复 | `smoke_test` 扩到 **173 项断言**（含支付验签、超卖、限速、XSS 回归）；但仍直连业务库、无 `manage.py test` 用例 |
| P2-1 | 依赖未锁定 | ❌ | `requirements.txt` 仍为范围约束 |
| P2-2 | 分页 `query_suffix` 未传值 | ❌ | 翻页仍丢筛选条件 |
| P2-3 | `DEFAULT_AUTO_FIELD_WARNING` 无效项、常量重复 | ❌ | 未变 |
| P2-4 | 无 FK/约束 | ❌ | 未变（沿用旧库） |
| P2-5 | `cart`/`pay_log.log_no`/`user` 缺唯一约束 | ❌ | 未变 |
| P2-6 | 登录未 `cycle_key` | ❌ | 未变 |
| P2-7 | 缺安全响应头 | ✅ 已修复 | `HTTPS_ENABLED` 下开启 HSTS/Secure Cookie/SSL 重定向，`--deploy` 归零 |
| P2-8 | 缺 403/405 页面 | ⚠️ | CSRF 有自定义视图（状态码见 R-3）；后台对象不存在仍 200 |
| P2-9 | 站点关闭白名单缺 `/pay`、`/user/login` | ❌ | 未变 |
| P2-10 | `legacy/` 全量入库 | ❌ | 未变 |
| P2-11 | 金额 `float` 混算 | ❌ | 未变（新增渠道用 `_to_cents(round(float*100))`，同样依赖 float） |
| P2-12 | 94 字段 NULL 语义差异 | ❌ | 未变（导入器已做回落） |
| P2-13 | MySQL / 既有库迁移路径未验证 | ❌ | 仍未验证 |
| P2-14 | `import_shopxo` 文件缺失不报错 | ❌ | 仍 `return`，退出码 0 |
| P2-15 | `design/plugins` 无 view | ✅ 已修复 | 已补 `apps/design/views.py`、`apps/plugins/views.py` |

新增功能模块的权限抽查（本轮实测）：
- `/admin/plugin/`、`/admin/plugin/config/alipay/`、`/admin/i18n/`、`/admin/diy/`、`/admin/aftersale/`、`/admin/theme/`、`/admin/custom/` 未登录均 302 → 登录页 ✅
- 售后单越权：他人售后单详情 404、对他人订单明细申请被拒、取消他人售后单无效 ✅
- `/diy/preview/<id>/` 返回 `X-Frame-Options: SAMEORIGIN`（设计如此），其余页面 `DENY` ✅

---

## 4. 复核过程中的验证记录（可复现）

```bash
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=localhost,127.0.0.1
python manage.py migrate && python manage.py import_shopxo && python manage.py seed_demo
python tools/smoke_test.py                      # 173 PASS / 0 FAIL
python manage.py check --deploy                 # 生产变量下 0 issues
python manage.py makemigrations --check         # No changes detected
python manage.py import_shopxo --flush --only region   # 3447 行（v1 为 247）
```

攻击重放（本轮脚本，均已执行）：
1. 匿名/他人会话/本人 三态调用 `/pay/notify/MockPay/`、`/api/pay/notify/MockPay/`
2. 选择货到付款走完整 `/order/pay/<id>/`，再后台线下收款确认
3. 后台编辑多规格商品（原值区间 + 修改单价）
4. 已支付订单 `order_close()` + 售后退款全流程
5. 前/后台登录连错 5 次、锁定期内正确密码、每请求更换 `X-Forwarded-For`
6. 商品 `inventory_unit` 注入 `</script><script>alert(1)</script>` / `个' onmouseover=...`
7. 连续创建 3 个未支付订单观察库存占用与释放
8. 售后越权（他人售后单详情 / 申请 / 取消）

---

## 5. 上线前建议的处理顺序

**必须（阻断级残留）**
1. R-1：补订单超时关闭任务（或改库存预占策略），并校验商品级库存扣减返回值
2. R-2：微信 `platform_public_key` 纳入必填 + 时间戳/mchid 校验，禁止静默跳过验签

**强烈建议**
3. R-5 限速 IP 取值修正（否则限速形同虚设）
4. R-6 验证码渠道未配置时 fail closed + 日志脱敏
5. R-4 剩余 6 处 `safe_int` 覆盖；R-3 CSRF 失败返回 403
6. R-8 真实渠道退款对接（或明确标注「仅记账」）

**排期**
7. P1-3 口令哈希升级、P1-9 浏览记录写放大、P1-10（同 R-1）、P1-11 缓存外部化
8. P2 项按迭代处理（依赖锁定、分页筛选、唯一约束、cycle_key、MySQL 路径验证）

---

## 6. 本地状态

- 已从 bundle fetch 到本地分支 `review/django-refactor-7a92168-v2`（HEAD `7a9216841`），**无提交、无推送**；原 `review/django-refactor-0a4db76`（指向工作区快照提交 `ff6ceb6`）与 `master` 均未改动
- 重新生成了本地 `db.sqlite3`（已被 `.gitignore` 忽略），用于本轮全部实测
- 本报告为本分支工作区新增的未跟踪文件；v1 报告仍保存在旧提交 `ff6ceb6` 中
