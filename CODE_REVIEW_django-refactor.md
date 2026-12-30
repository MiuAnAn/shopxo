# ShopXO Django 重构代码审查报告（v3 · 第三轮复审）

- 复审对象：`django-refactor` @ `db49b71ad`（在 `7a9216841` 之后新增 **10 个提交**：R-1 ~ R-8 修复 + N-01 / N-02）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review3-db49b71a`
- 复审方式：逐提交读 diff → 重建数据库跑全链路（`check` / `check --deploy` / `migrate` / `import_shopxo` / `seed_demo` / `smoke_test`）→ 对上一轮 8 项风险逐条重放攻击脚本 → 全站参数模糊测试 + 回归探测
- 立场：**只审查，未修改任何代码、未提交、未推送**（本地分支仅用于比对）

## 复审结论

| 维度 | 结论 |
| --- | --- |
| 上一轮 8 项风险 | **5 项完全修复**（R-1/R-2/R-3/R-5/R-7）、**2 项部分修复**（R-4、R-6）、**1 项改为"阻止误用"（R-8 仍非真退款）** |
| 修复是否引入新问题 | **是，1 处阻断级**：R-2 把 `platform_public_key` 纳入"是否已配置"后，微信只缺平台公钥的存量部署会**静默回退模拟支付**，买家可 0 元把订单支付成功（见 N-03） |
| 其他新增问题 | 邮件验证码仍是 console 明文 + `sxo_email_log` 明文落库（N-04，与 R-6 同类未修）；真实渠道在"当前未配置"时退款仍按 mock 记账（N-05）；仍有 **10 处** `int()` 参数可 500（N-06） |
| 质量验证 | `check` 无问题；生产变量下 `check --deploy` = **0 issues**；`makemigrations --check` 无漂移；`smoke_test` **226 项全 PASS**（v2 为 173） |
| 总体建议 | **暂不建议直接上线**：先修 N-03（生产禁止真实渠道回退模拟支付），再补 N-04/N-05/N-06。R-4/R-6 的"已修复"结论需下调 |

本轮验证数据：`import_shopxo` 导入 5983 行、地区 3447 行；工程规模 **126 路由 / 128 视图 / 17 个 service / 71 个模板 / 86 个模型**；仓库共 28 个提交。

---

## 1. 上一轮 8 项风险逐项复核

### R-1 库存预占 + 无超时关单 —— ✅ 已修复（有运维前置条件）

修复内容：[services/order.py#L542-L600](file:///workspace/shopxo-lvj1bego/services/order.py#L542-L600) 新增 `auto_close_minutes()` / `_auto_close_one()` / `order_auto_close()`；[apps/order/management/commands/order_auto_close.py](file:///workspace/shopxo-lvj1bego/apps/order/management/commands/order_auto_close.py) 提供 `--minutes/--limit/--dry-run`；配置项 `common_order_auto_close_time`（默认 30，0 关闭）支持 `SHOPXO_ORDER_AUTO_CLOSE_MINUTES` 覆盖；`seed_demo` 写入默认值，README 给出 crontab 示例。

实测（同一商品、连续 3 单未支付、把 `add_time` 回拨 60 分钟）：

```
下单 3 单后库存: 888888 -> 888885（预占 3 件）
python manage.py order_auto_close -> 已自动关闭 3 笔超时未支付订单
关闭后库存: 888888 ✅ 完全释放
订单状态: (6 已关闭, pay_status=0)；状态日志 1 条、站内消息 3 条
二次 order_cancel -> "当前订单状态不可取消"，库存未重复回滚 ✅
```

边界条件实测：

| 场景 | 结果 |
| --- | --- |
| 刚下单（未超时） | 不被关闭，库存不回滚 ✅ |
| 线下支付订单（已 `pay_begin`） | 跳过，status=2 保持 ✅ |
| 已支付订单 | 跳过 ✅ |
| `common_order_auto_close_time=0` | 返回"未启用订单超时自动关闭"，库存不退 ✅ |
| `--dry-run` / `--minutes 0` / 无参 | 三个入口均正常 ✅ |

遗留（不阻断，但需在部署文档中固化）：

1. **依赖外部调度**：进程内无兜底，未配 crontab 则风险回到 R-1 原状；
2. 闭单后 `pay_log.status` 仍为 0，收银台页面本人仍可打开（点击支付才被 `订单已取消或关闭` 拦住）——见 N-07；
3. 关闭范围包含 `status=0 待确认`（原系统 `Crontab::OrderClose` 只关 `status=1 待付款`），预约/询价模式下可能误关——见 N-08。

### R-2 微信回调跳过验签 —— ✅ 已修复（但引入 N-03）

[services/pay_wechat.py#L120-L130](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L120-L130) 把 `platform_public_key` 纳入 `is_configured`；[#L176-L225](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L176-L225) 缺平台公钥直接 FAIL、时间戳 ±300 秒校验、解密后校验 `mchid/appid`；[services/pay.py#L337-L360](file:///workspace/shopxo-lvj1bego/services/pay.py#L337-L360) 未配置的真实渠道默认拒收回调（仅 `mock=1` 且会话归属人可通过）；[services/plugins.py#L91-L93](file:///workspace/shopxo-lvj1bego/services/plugins.py#L91-L93) 插件必填项同步标记。

实测（smoke + 复核）：

```
微信缺平台公钥视为未配置        PASS
微信过期时间戳被拒绝            PASS（回调时间戳已过期）
微信商户号不匹配被拒绝          PASS（回调商户号不匹配）
微信错误签名被拒绝              PASS
支付宝/微信未配置拒绝回调        PASS
回退模拟回调仍可完成支付（本人）  PASS
匿名模拟回调被拒绝              PASS（无权操作该支付单）
```

⚠️ 但"缺平台公钥 = 未配置"这一改动与 `_resolve()` 的**回退模拟支付**叠加后产生资金风险，见第 2 节 **N-03**。

### R-3 API CSRF 返回 200 —— ✅ 已修复

[apps/core/views.py#L100-L108](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L100-L108) API 分支改为 `status=403` 并保留 `code=-101`。实测：

```
POST /api/cart/save/ （无 token）-> 403 {"code": -101, "msg": "CSRF 校验失败，请刷新页面后重试"}
POST /user/profile/  （无 token）-> 403
```

### R-4 未校验 int() 导致 500 —— ⚠️ 仅部分修复（仍有 10 处）

本轮把 20 余处 `int()` 换成 `safe_int()`（后台商品/分类/品牌/订单、`pay_begin` 的 `payment_id`、`/api/goods/detail/`、`/article/`、`/admin/goods/?category_id=` 等），实测这些入口已从 500 变 200。但全站参数模糊测试（102 条静态 GET 路由 × 15 个参数 + 前台/后台/API 的 POST）仍发现 **10 处未捕获的 `ValueError` → HTTP 500**：

| # | 入口 | 代码位置 |
| --- | --- | --- |
| 1 | `GET /region/children/?pid=abc` | [apps/user/views.py#L251-L258](file:///workspace/shopxo-lvj1bego/apps/user/views.py#L251-L258) |
| 2 | `GET /user/address/?id=abc` | [apps/user/views.py#L185-L195](file:///workspace/shopxo-lvj1bego/apps/user/views.py#L185-L195) |
| 3 | `POST /user/address/save/ id=abc` | [apps/user/views.py#L197-L210](file:///workspace/shopxo-lvj1bego/apps/user/views.py#L197-L210) |
| 4 | `POST /user/address/delete/ id=abc` | [services/user.py#L252-L254](file:///workspace/shopxo-lvj1bego/services/user.py#L252-L254) |
| 5 | `GET /user/aftersale/?status=abc` | [services/aftersale.py#L374-L378](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L374-L378) |
| 6 | `POST /user/aftersale/cancel/ id=abc` | [services/aftersale.py#L166-L168](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L166-L168) |
| 7 | `GET /admin/aftersale/?status=abc` | [services/aftersale.py#L381-L387](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L381-L387) |
| 8 | `POST /admin/aftersale/operate/ id=abc` | [services/aftersale.py#L207](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L207) |
| 9 | `POST /api/user/address/save/ id=abc` | 同 #3（API 复用同一 service） |
| 10 | `POST /api/user/address/delete/ id=abc` | 同 #4 |

建议：这 3 个模块（`apps/user/views.py`、`services/user.py` 地址相关、`services/aftersale.py`）统一改用 `services.common.safe_int()`，并在 smoke 里把"地址/售后/地区"参数化断言补上（当前 smoke 只覆盖了商品/分类/品牌）。

### R-5 XFF 伪造绕过登录限速 —— ✅ 已修复

[services/security.py#L20-L38](file:///workspace/shopxo-lvj1bego/services/security.py#L20-L38) 默认只取 `REMOTE_ADDR`，仅当 `REMOTE_ADDR ∈ SHOPXO_TRUSTED_PROXIES` 时才读 XFF；[shopxo/settings.py#L145-L155](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L145-L155) 新增该配置。实测：

```
每次换 XFF 连续失败 12 次 -> "登录失败次数过多，请 600 秒后再试" ✅（v2 可无限绕过）
不换 XFF 连续失败 12 次   -> 同样锁定 ✅
默认 client_ip(XFF=1.2.3.4, REMOTE_ADDR=127.0.0.1) -> 127.0.0.1 ✅
SHOPXO_TRUSTED_PROXIES=['127.0.0.1'] 时           -> 1.2.3.4 ✅
```

遗留：`.env.example` 未收录该变量（见 N-09）；XFF 取首段而非最右可信段，多级代理下仍可被前置代理污染（配置正确时可接受）。

### R-6 短信/邮件验证码 console 明文 —— ⚠️ 仅短信修复，邮件仍明文

短信侧：[services/notify.py#L121-L140](file:///workspace/shopxo-lvj1bego/services/notify.py#L121-L140) 新增 `mask_code()` / `console_mode_allowed()`，非 DEBUG 且未显式开启时**拒绝发送**；[#L153-L190](file:///workspace/shopxo-lvj1bego/services/notify.py#L153-L190) 日志全面脱敏。实测：

```
短信日志验证码脱敏              {"code": "5****9", "masked": true} ✅
生产环境拒绝短信调试模式        "生产环境禁止短信调试模式…" ✅
被拒绝的调试短信不落明文验证码  status=2 ✅
```

邮件侧**未同步**：[services/notify.py#L249-L275](file:///workspace/shopxo-lvj1bego/services/notify.py#L249-L275) 仍是"SMTP 未配置 → 无条件 `print` 验证码"，且 `EmailLog.template_var` / `template_value` 写明文。实测：

```
EmailLog.template_var:   {"code": "471019"}                      ← 明文
EmailLog.template_value: …<strong …>471019</strong>…              ← 明文
SmsLog.template_var:     {"code": "3****6", "masked": true}       ← 已脱敏
```

影响与 R-6 原描述完全等价（生产忘配 SMTP 时，能读库/日志者可登录任意邮箱），见 N-04。

### R-7 支付单匿名可读 —— ✅ 已修复

[apps/order/views.py#L136-L160](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L136-L160) 新增 `_pay_log_for_user()`，三个页面统一校验归属。实测（本人 / 他人 / 匿名 / 不存在）：

```
/pay/gateway/<log_no>/   anon=403  other=403  owner=200
/pay/wechat/<log_no>/    anon=403  other=403  owner=200
/pay/qrcode/<log_no>/    anon=403  other=403  owner=404（模拟支付无 code_url，符合预期）
不存在支付单             404
```

### R-8 真实渠道退款按 mock 记账 —— ⚠️ 已阻止误用，但仍未接入真实退款

[services/aftersale.py#L261-L290](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L261-L290)：已配置的真实渠道默认拒绝退款，要求先到渠道后台原路退款、再把退款方式改为"手动处理"；[#L320-L335](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L320-L335) `RefundLog.return_params` 标记 `mode=manual/real_channel`；后台售后页红字提示（[templates/admin/aftersale_detail.html](file:///workspace/shopxo-lvj1bego/templates/admin/aftersale_detail.html)）。

实测（smoke 4 条 + 复核）：`渠道已配置=真` 时拒绝并提示"请先…改为「手动处理」"；`refundment=2` 后可记账且 `mode=manual`。

⚠️ 残留：判定依据是**"当前是否已配置"**（`channel_configured()`），渠道被停用/密钥被清空/迁移到未配密钥的环境后，真实渠道订单退款会**直接按 mock 记账并显示"退款完成"**。实测（支付宝订单、当前插件未配置）：

```
退款结果: 退款完成
RefundLog: {"mode": "mock", "channel": "Alipay", "real_channel": false, "refund_price": "2100.12", …}
```

建议按 `pay_log.payment`（历史支付渠道）而非当前配置判定，见 N-05。

---

## 2. 本轮新发现

### N-03【阻断·高】R-2 副作用：微信只缺平台公钥时静默回退"模拟支付"，买家可 0 元下单成功

- 代码：[services/pay.py#L226-L245](file:///workspace/shopxo-lvj1bego/services/pay.py#L226-L245)（`_resolve()` 未配置即返回 `MockGateway`、`configured=False`）、[services/pay.py#L283-L333](file:///workspace/shopxo-lvj1bego/services/pay.py#L283-L333)（`pay_begin()` 照样放行并把 `fallback_mock` 记入日志）、[services/pay.py#L337-L360](file:///workspace/shopxo-lvj1bego/services/pay.py#L337-L360)（未配置真实渠道只放行 `mock=1` 回调）
- 变化点：R-2 之前，微信只要配好 `app_id/mch_id/merchant_serial_no/merchant_private_key/api_v3_key` 就是"已配置"，走真实下单；现在**多要求 `platform_public_key`**，缺它即判为未配置 → 收银台回退模拟支付
- 实测（配置 5 项、仅缺平台公钥）：

```
网关 is_configured: False
missing_fields: ['平台证书/公钥']
_resolve(): configured=False, gateway=MockGateway, hint=微信支付未配置（缺少：平台证书/公钥），已回退模拟支付
pay_begin(): code=0, fallback=True
本人 POST /pay/notify/WeChat/ {log_no, mock=1} -> {"code":0,"msg":"支付成功"}
订单 pay_status=1, status=2（待发货）   ← 未收到任何真实货款
```

- 影响：**升级即触发**。存量部署（此前正常收微信款）升级后，若管理员没补平台证书，所有微信订单会变成"点一下就支付成功"，且前端只显示一行"已回退模拟支付"提示；这属于资损级缺陷，且比原 R-2（仅验签可降级）更严重。
- 建议：
  1. 非 DEBUG 环境下，**真实渠道未配置时不得回退模拟支付**：`_resolve()` 对 `is_real_channel(code)` 直接返回失败（"渠道未配置，请联系商家"），或仅在显式 `SHOPXO_PAY_ALLOW_MOCK=1` 时回退；
  2. `pay_notify` 中"未配置真实渠道 + mock=1"的旁路同样应受该开关限制；
  3. 启动自检：生产环境检测到"启用的真实支付方式未配置齐全"时输出 warning（或用 `check` 命令报 issue）。

### N-04【重要·中】邮件验证码仍是 console 明文 + 入库明文（R-6 同类问题未覆盖）

- 代码：[services/notify.py#L249-L275](file:///workspace/shopxo-lvj1bego/services/notify.py#L249-L275)
- 现状：SMTP 未配置时无条件 `print(f"[EMAIL] … {code}")` 并 `status=1`（发送"成功"）；`EmailLog.template_var/template_value` 明文保存验证码；未复用 `console_mode_allowed()`
- 实测：见 R-6 小节（`{"code": "471019"}` 明文）
- 建议：邮件复用 `console_mode_allowed()` 做 fail-closed；`EmailLog` 用 `mask_code()`；与短信保持一致的脱敏字段约定

### N-05【重要·中】真实渠道退款判定依赖"当前配置"，渠道停用后退款仍按 mock 记账（R-8 残留）

- 代码：[services/aftersale.py#L261-L280](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L261-L280)、[services/aftersale.py#L357-L370](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L357-L370)
- 实测：支付宝订单在插件未配置时退款成功，`RefundLog.mode=mock`、`real_channel=false`
- 建议：真实渠道判定改用支付凭证 `pay_log.payment`（或订单 `payment`）+ 白名单常量，而不是 `channel_configured()`；真实渠道单一律要求"手动处理"确认

### N-06【建议】仍有 10 处参数可导致 HTTP 500（R-4 残留）

见 1-R-4 表；建议统一 `safe_int()` 并补 smoke 断言（地址/售后/地区三块）。

### N-07【建议·低】自动关单未关闭对应支付单

- 现象：`order_auto_close` 后订单 `status=6`，但 `pay_log.status` 仍为 0，收银台 `/pay/gateway/<log_no>/` 本人仍可打开并展示"支付"按钮，点击才返回"订单已取消或关闭，不能支付"
- 实测：关单后本人回调 → `{"code":-1,"msg":"订单已取消或关闭，不能支付"}`（资金安全，仅体验/状态一致性）
- 建议：`_auto_close_one()` 内同步把该订单的未支付 `PayLog.status` 置 2，并在收银台对已关闭订单直接展示终态

### N-08【建议·低】自动关单范围包含 `status=0 待确认`

原系统 `OrderClose` 只处理 `status=1 待付款`；本项目 `order_auto_close` 过滤条件为 `status__in=(0,1)`（[services/order.py#L570-L585](file:///workspace/shopxo-lvj1bego/services/order.py#L570-L585)）。若启用"预约/询价"模式（下单待人工确认），未确认订单会被自动关闭。建议限定 `status=1` 或增加开关。

### N-09【建议·低】文档与代码细节不一致

- [services/pay_wechat.py#L12](file:///workspace/shopxo-lvj1bego/services/pay_wechat.py#L12) 模块 docstring 仍写"platform_public_key … 缺失时跳过验签"，与现在的"缺失即拒收"矛盾；
- `.env.example` 未收录新增的 `SHOPXO_TRUSTED_PROXIES`、`SHOPXO_SMS_DEBUG`、`SHOPXO_ORDER_AUTO_CLOSE_MINUTES`（README 有说明）；
- [services/cart.py](file:///workspace/shopxo-lvj1bego/services/cart.py#L86) 存在 `from services.common import safe_int,  fail, ok` 双空格（无功能影响，两处）。

---

## 3. 前两轮 P1 / P2 状态跟踪

| 编号 | 问题 | v3 状态 | 说明 |
| --- | --- | --- | --- |
| P1-1 | 库存并发/超卖 | ✅ | 条件更新 + 预占日志幂等；回归实测下单 -1、支付不重复扣、取消 +1 |
| P1-2 | API 大量 `csrf_exempt` | ✅ | 仅保留登录/注册/验证码/回调；新增 `GET /api/csrf/` 供纯 API 客户端取 Token |
| P1-3 | `md5(salt+pwd)` 弱口令 | ❌ | 未变（[services/user.py#L22-L23](file:///workspace/shopxo-lvj1bego/services/user.py#L22-L23)）；建议登录后透明升级 |
| P1-4 | 登录限速/可枚举 | ⚠️ | 限速已不可用 XFF 绕过；错误文案仍区分"帐号不存在/密码错误" |
| P1-5 | 开放重定向 | ✅ | 未变，仍有效 |
| P1-6 | int() 500 | ⚠️ | 主要入口已修，仍 10 处（N-06） |
| P1-7 | XSS（富文本 `|safe`） | ⚠️ | 规格数据已 `json_script`（回归实测转义正常）；`goods.content_web`/`article.content`/公告/DIY HTML 仍免清洗 |
| P1-8 | 后台 N+1 | ✅ | `/admin/category/` 实测 **6 条 SQL** |
| P1-9 | 详情页匿名写浏览记录 | ❌ | [apps/goods/views.py#L101-L104](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L101-L104) 仍每次访问 `GoodsBrowse.objects.create`（匿名 user_id=0） |
| P1-10 | 缺定时任务 | ⚠️ | **订单超时关单已补**（R-1）；自动收货、其它原系统 crontab 仍缺 |
| P1-11 | 配置缓存跨进程 | ❌ | [services/config.py#L7-L16](file:///workspace/shopxo-lvj1bego/services/config.py#L7-L16) 仍是进程内全局；限速/验证码同样依赖 LocMemCache |
| P1-12 | 后台规格增删 | ❌ | 仍只有价格/库存维护与区间回写 |
| P1-13 | 原 PHP 功能遗漏 | ⚠️ | 仍缺：RBAC 权限校验、附件上传/富文本编辑器、评价提交、积分、多仓拆单、物流轨迹、第三方登录、安装向导 |
| P1-14 | 零元订单库存 | ✅ | 实测 0 元订单库存 -1 |
| P1-15 | 自动化测试 | ⚠️ | `smoke_test` 226 项断言；仍无 `manage.py test` 用例（直连业务库） |
| P2-1 | 依赖未锁定 | ❌ | `requirements.txt` 仍为 `>=` 范围 |
| P2-2 | 分页丢筛选 | ❌ | 仍无 `query_suffix` 传参 |
| P2-3 | 无效 check 项/常量重复 | ❌ | 未变 |
| P2-4 / P2-5 | 无 FK、缺唯一约束 | ❌ | 沿用旧库结构 |
| P2-6 | 登录未 `cycle_key` | ❌ | [services/user.py#L42-L68](file:///workspace/shopxo-lvj1bego/services/user.py#L42-L68) 直接写 `session["user_id"]`，存在会话固定风险 |
| P2-7 | MySQL 路径 | ⚠️ | 仍未在 MySQL 下实测 |

---

## 4. 结论与建议顺序

1. **N-03（阻断）**：生产禁止真实渠道回退模拟支付（或加显式开关 + 启动自检），这是本轮唯一会造成资金损失的项；
2. **N-04 / N-05（重要）**：邮件验证码 fail-closed + 脱敏；真实渠道退款判定改用历史支付渠道；
3. **N-06（建议）**：剩余 10 处 `int()` 换 `safe_int()`，并补 3 组 smoke 断言；
4. **R-1 运维闭环**：把 `python manage.py order_auto_close` 写进部署清单（crontab 每分钟），并在 README 的"上线检查"里做为必做项；
5. **N-07 / N-08 / N-09（建议）**：关单同步关支付单、收窄自动关单状态范围、修正文档与 `.env.example`。

修复 N-03 后，本项目即可达到"内部验收 + 演示"标准；完成 N-04/N-05 并具备托管化定时任务后，可进入小流量灰度。

---

## 5. 本地验证环境（可复现）

```bash
# 环境
python3 -m venv /tmp/venv && /tmp/venv/bin/pip install "Django>=5.2,<6.0" cryptography qrcode
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=testserver,localhost,127.0.0.1

# 重建数据（db.sqlite3 已被 .gitignore，不进入版本库）
rm -f db.sqlite3
python manage.py migrate --noinput
python manage.py import_shopxo        # 5983 行 / 地区 3447 行
python manage.py seed_demo

# 质量门禁
python manage.py check                                          # no issues
SHOPXO_DEBUG=0 SHOPXO_SECRET_KEY='<50+ 位随机>' SHOPXO_ALLOWED_HOSTS=example.com SHOPXO_HTTPS=1 \
  python manage.py check --deploy                               # 0 issues
python manage.py makemigrations --check --dry-run               # No changes detected
python tools/smoke_test.py                                      # 226 PASS / 0 FAIL

# 关键复现
python manage.py order_auto_close --dry-run
python manage.py order_auto_close --minutes 30
python manage.py import_shopxo --flush --only region            # 3447 行（P0-6 未回归）
```

本轮使用的审查脚本（临时目录，不入库）：`/tmp/v11.py`（R-1/R-3/R-4/R-5/R-7 重放）、`/tmp/v12.py`（POST 参数 500 扫描）、`/tmp/fuzz.py`（102 条路由参数模糊测试）。

## 6. 本次审查的本地状态

- 工作分支：`review3-db49b71a`（指向 `db49b71ad`），**未新增提交、未推送**；
- 代码零改动（`git status` 仅 `db.sqlite3` 等被忽略文件）；
- 本报告的上一版基线保留在 `/home/trae/review/report_v2_7a92168.md`。
