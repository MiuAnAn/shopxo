# ShopXO Django 重构代码审查报告（v5 · 最终复审）

- 复审对象：`django-refactor` @ `5ebc70d89`（在 `f30b02b67` 之后新增 1 个收尾提交，覆盖 N-07 与 O-02 ~ O-10）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review5-5ebc70d8`
- 复审方式：读全量 diff → 清库重建（`migrate` / `import_shopxo` / `seed_demo`）→ `check` / `check --deploy` / `makemigrations --check` / `smoke_test` → 逐条重放 N-07、O-02~O-10 → GET/POST 参数模糊测试 + 库存/支付/退款/关单回归
- 立场：**只审查，未修改任何代码、未提交、未推送**

## 最终结论

| 维度 | 结论 |
| --- | --- |
| 上一轮 9 项 | **全部修复**（N-07、O-02~O-10 均实测通过，无"部分达成"项） |
| 是否引入新问题 | 无功能/安全回归；仅 2 处运维层小噪音（W001 告警、未配置渠道的每请求 WARNING 日志）与 1 处 UX 提示，均为建议级 |
| 质量门禁 | `check` 通过（未配置渠道时 2 条 `shopxo.W001` 告警）；`check --deploy` exit 0；`makemigrations --check` 无漂移；`smoke_test` **270 PASS / 0 FAIL**；GET/POST 模糊测试 **0 个 500** |
| 上线判定 | **可以推送上线（Go）**，附带第 3 节的运维必做清单；代码层面无阻断项 |

本轮数据：`import_shopxo` 5983 行、地区 3447 行；工程规模 126 路由 / 128 视图 / 17 个 service / 71 个模板；仓库共 **36 个提交**。

---

## 1. 上一轮问题逐项复核

### N-07 / O-04 支付单状态与收银台 —— ✅ 已修复

[apps/order/views.py#L152-L159](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L152-L159) 新增 `_pay_log_state_message()`，[#L161-L175](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L161-L175) 收银台、[#L200-L220](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L200-L220) 微信扫码页、[#L226-L240](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L226-L240) 二维码统一校验支付单状态。实测：

```
待支付（status=0）本人   -> 200（正常收银台）
支付成功（status=1）本人 -> 403「支付单已支付，请勿重复支付」
超时关单（status=2）本人 -> 403「支付单已关闭，请重新下单」
扫码页 / 二维码同样 403；匿名/他人仍 403、不存在仍 404
```

O-04 与 README「收银台不可再打开」的表述现已一致。

### O-02 启动自检不再查库 —— ✅ 已修复

[apps/core/apps.py#L9-L11](file:///workspace/shopxo-lvj1bego/apps/core/apps.py#L9-L11) 只做 `from apps.core import checks` 注册；[apps/core/checks.py#L12-L27](file:///workspace/shopxo-lvj1bego/apps/core/checks.py#L12-L27) 改为 system check `shopxo.W001`，数据库不可用时返回 `[]` 静默跳过。实测：

```
python -X dev manage.py check   -> RuntimeWarning 数量：0（v4 为 1，每次启动都会出现）
首次 migrate（db 不存在）        -> 正常完成（自检异常被吞，不影响启动）
卸载 alipay/weixin 插件后 check  -> "System check identified no issues"（Payment 行被置 is_enable=0，不误报）
```

### O-03 `--dry-run` 与真实执行一致 —— ✅ 已修复

[apps/order/management/commands/order_auto_close.py#L40](file:///workspace/shopxo-lvj1bego/apps/order/management/commands/order_auto_close.py#L40) 已改为 `status=1`。实测：

```
仅存在 status=0 待确认超时订单 -> dry-run 输出为空（v4 会列出）
存在 status=1 待付款超时订单   -> dry-run 输出 1 行，与实际关闭一致
```

### O-05 README 依赖说明 —— ✅ 已修复

[README.md#L37-L38](file:///workspace/shopxo-lvj1bego/README.md#L37-L38) 改为"未安装时真实渠道在收银台**不可用（不会自动回退模拟支付）**，缺少 Pillow 时二维码接口返回 503"；[#L65-L68](file:///workspace/shopxo-lvj1bego/README.md#L65-L68)、[#L253-L257](file:///workspace/shopxo-lvj1bego/README.md#L253-L257) 的渠道策略说明同步为 system check `shopxo.W001`。

### O-06 二维码缺少依赖降级 —— ✅ 已修复

[apps/order/views.py#L243-L256](file:///workspace/shopxo-lvj1bego/apps/order/views.py#L243-L256) 捕获 `ImportError` 与生成异常。实测：

```
正常安装 Pillow -> 200 image/png（458 bytes）
卸载 Pillow     -> 503 text/plain「二维码生成失败，请联系管理员」（v4 为 HTTP 500 异常）
```

### O-07 前台文案不暴露配置项 —— ✅ 已修复

[services/pay.py#L242-L282](file:///workspace/shopxo-lvj1bego/services/pay.py#L242-L282) `_resolve()` 拆分 `hint`（通用）与 `missing`（仅供后台/日志）；[#L288-L310](file:///workspace/shopxo-lvj1bego/services/pay.py#L288-L310) 新增 `payment_admin_hint()`。实测：

```
pay_begin / 前台提示 : 该支付渠道暂不可用，请联系管理员
后台插件页提示        : 该支付渠道暂不可用，请联系管理员（缺少：应用 APPID、商户号、…）
channel_status('WeChat') -> {'configured': False, 'available': False}
```

### O-08 后台支付方式页可用性标记 —— ✅ 已修复

[apps/adminpanel/views.py#L583-L592](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L583-L592) + [templates/admin/payment_list.html](file:///workspace/shopxo-lvj1bego/templates/admin/payment_list.html) 增加渠道状态列。实测 `/admin/payment/` 200，页面同时出现「已配置」（MockPay/CashPayment）与「不可用（配置不完整）」（Alipay/WeChat）。

### O-09 文档与代码细节 —— ✅ 已修复

[services/aftersale.py#L373](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L373) docstring 已改为"不受当前插件停用/配置变更影响"；[services/cart.py](file:///workspace/shopxo-lvj1bego/services/cart.py#L85) 三处 `import safe_int,  fail, ok` 双空格已清理。

### O-10 无支付日志的真实渠道订单 —— ✅ 已修复

[services/aftersale.py#L273-L277](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L273-L277)、[#L391-L397](file:///workspace/shopxo-lvj1bego/services/aftersale.py#L391-L397) 在无 `pay_log` 时按「订单已支付事实」判定真实渠道。实测（支付宝订单、`pay_status=1`、无支付日志、插件未配置）：

```
后台同意退款 -> 被拦截：「支付宝」为真实支付渠道…请先在渠道后台原路退款…
RefundLog 写入数 -> 0（v4 会按 mock 记账并显示"退款完成"）
```

---

## 2. 本轮新观察（均为建议级，不阻断上线）

### O-11【建议·低】未配置渠道在每次渲染支付页时打 WARNING 日志

- 代码：[services/pay.py#L259-L265](file:///workspace/shopxo-lvj1bego/services/pay.py#L259-L265) `_resolve()` 内 `logger.warning(...)`
- 实测：连续 3 次打开"选择支付方式"页（`/order/pay/?ids=…`）产生 **6 条** WARNING（Alipay、WeChat 各 3 条）
- 影响：渠道长期未配置（如只用货到付款的店铺）时，访问量越大日志越多；配置齐全后不再出现
- 建议：降为 `logger.debug`，或对该渠道打一次标记后静默（system check `shopxo.W001` 已覆盖"配置不完整"提示，无需每请求重复）

### O-12【建议·低】`check --deploy` 在有未配置渠道时不再"0 issues"

- 现状：启用但未配置的支付宝/微信会产生 2 条 `shopxo.W001` 告警（这是新自检的预期行为）
- 实测：

```
manage.py check --deploy                      -> 2 warnings, exit 0
manage.py check --deploy --fail-level WARNING -> exit 1
```

- 建议：在上线检查清单中明确"渠道配置齐全后应为 0 warning"；若 CI 使用 `--fail-level WARNING`，需先配好渠道或按需关闭该检查

### O-13【提示·低】已支付/已关闭支付单访问收银台显示错误页

支付完成后从浏览器历史进入 `/pay/gateway/<log_no>/` 会看到 403「支付单已支付，请勿重复支付」，而非"支付已完成"友好页。符合安全设计，如需更友好可后续做终态页。

---

## 3. 上线判定与必做清单

**判定：可以推送上线（Go）。** 代码层面自 v1 的 6 个阻断、v2 的 8 项风险、v3 的 N-03~N-09、v4 的 O-02~O-10 已全部闭环，本轮无阻断、无回归。

上线前请完成下列运维项（非代码问题）：

| # | 事项 | 说明 |
| --- | --- | --- |
| 1 | 生产环境变量 | `SHOPXO_DEBUG=0`、`SHOPXO_SECRET_KEY`（50+ 位随机）、`SHOPXO_ALLOWED_HOSTS`、`SHOPXO_HTTPS=1`、`SHOPXO_CSRF_TRUSTED_ORIGINS`；反向代理场景配 `SHOPXO_TRUSTED_PROXIES` |
| 2 | 支付渠道配置 | 支付宝/微信参数齐全，否则渠道在收银台不可用并出现 `shopxo.W001`；联调期如需回退模拟支付，用 `SHOPXO_PAY_MOCK_FALLBACK=1` 或后台 `common_pay_mock_fallback_allow=1`，**上线必须为 0** |
| 3 | 超时关单调度 | 配 cron 或 systemd timer 每分钟执行 `manage.py order_auto_close`（README 已给示例），否则未支付订单会持续占用预占库存 |
| 4 | 缓存后端 | 站点配置、登录限速、验证码使用进程内/LocMemCache；多进程/多实例部署需切 Redis（遗留 P1-11） |
| 5 | MySQL 验证 | 当前所有验证均在 SQLite 完成；切换 MySQL 后请重跑 `migrate` + `tools/smoke_test.py`（遗留 P2-7） |
| 6 | 依赖锁定 | `requirements.txt` 仍为版本范围（Django / cryptography / qrcode / Pillow），建议 `pip freeze` 出 lock 文件（遗留 P2-1） |
| 7 | 安全遗留排期 | P1-3 口令 md5 透明升级、P1-9 详情页匿名写 `sxo_goods_browse`、P2-6 登录 `cycle_key`、P1-7 富文本清洗，建议列入下一迭代 |

---

## 4. 历轮问题状态汇总（截至本轮）

| 轮次 | 问题 | 本轮状态 |
| --- | --- | --- |
| v1 | 6 个阻断（支付回调伪造、线下支付 500、生产配置不安全、多规格编辑 500、关单不退钱、import --flush 丢数据） | ✅ 全部已修复并持续回归通过 |
| v2 | R-1 库存预占无超时关单 | ✅ 已修复（命令 + 配置 + 部署文档；需运维落地调度） |
| v2 | R-2/R-3/R-5/R-7 | ✅ 已修复 |
| v2 | R-4 非法参数 500 / R-6 验证码明文 / R-8 真实渠道退款 | ✅ 已修复（本轮全部复验） |
| v3 | N-03 静默回退模拟支付（阻断级） | ✅ 已修复 |
| v3 | N-04 邮件验证码明文 / N-05 退款判定 / N-06 int() / N-07 关单支付日志 / N-08 关单范围 / N-09 文档 | ✅ 已修复 |
| v3 | D-05 Pillow / O-01 部署说明 | ✅ 已修复 |
| v4 | O-02 ready() 查库 / O-03 dry-run / O-04 收银台 / O-05 README / O-06 二维码降级 / O-07 前台文案 / O-08 后台标记 / O-09 细节 / O-10 无支付日志退款 | ✅ 本轮全部修复 |
| 遗留 | P1-3、P1-7、P1-9、P1-11、P1-12、P1-13、P1-15、P2-1~P2-7 | ⚠️ 未变（详见第 3 节第 4-7 项） |

---

## 5. 本地验证与复现

```bash
python3 -m venv /tmp/venv && /tmp/venv/bin/pip install "Django>=5.2,<6.0" cryptography qrcode "Pillow>=10.0"
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=testserver,localhost,127.0.0.1

rm -f db.sqlite3
python manage.py migrate --noinput
python manage.py import_shopxo      # 5983 行 / 地区 3447 行
python manage.py seed_demo

python -X dev manage.py check                       # RuntimeWarning = 0
python manage.py check                              # 未配置渠道时 2 条 shopxo.W001
SHOPXO_DEBUG=0 SHOPXO_SECRET_KEY='<50+ 位随机>' SHOPXO_ALLOWED_HOSTS=example.com SHOPXO_HTTPS=1 \
  python manage.py check --deploy                   # exit 0（2 warnings）
python manage.py makemigrations --check --dry-run    # No changes detected
python tools/smoke_test.py                           # 270 PASS / 0 FAIL
python manage.py order_auto_close --dry-run
```

本轮脚本（临时目录，不入库）：`/tmp/v14.py`（N-07 + O-02~O-10 全部断言）、`/tmp/fuzz.py`（102 路由参数模糊）、`/tmp/v12.py`（18 项 POST 非法参数）。

## 6. 本次审查的本地状态

- 工作分支：`review5-5ebc70d8`（指向 `5ebc70d89`），**无新增提交、未推送**；
- 代码零改动（`git status` 干净，仅本报告为新增文件）；
- 历史基线：`/home/trae/review/report_v2_7a92168.md`、`report_v3_db49b71a.md`、`report_v4_f30b02b6.md`（均在共享目录）。
