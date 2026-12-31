# ShopXO Django 重构代码审查报告（v7 · 最终验收）

- 复审对象：`django-refactor` @ `343662413`（在 `6db21b004` 之后 5 个提交：H-1 ~ H-6 修复 + 回归断言 + 去重清理）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review7-34366241`
- 复审方式：逐提交读 diff → 用 `requirements.txt` 的 pin（Django 6.1.4）重建环境与数据库 → 定向复验 H-1~H-6 → 会话固定 / 富文本注入 / Redis 缺包 / 统计口径脚本 → 103 条路由模糊 + 全量回归
- 立场：**只审查，未修改任何代码、未提交、未推送**

## 最终结论

| 项 | 结论 | 实测证据 |
| --- | --- | --- |
| H-1 注册 cycle_key | ✅ 已修复 | 预置 sessionid 注册后 key 已更换，攻击者旧会话访问 `/user/` → 302 |
| H-2 Redis 缺包快速失败 | ✅ 已修复 | 设 `SHOPXO_REDIS_URL` 且无 `redis` 包 → 启动即 `ImproperlyConfigured` 并提示 `pip install redis` |
| H-3 富文本清洗下沉 | ⚠️ **基本到位，漏 2 个入口** | API/商品页/文章/DIY/自定义页 HTML/版权均已清洗；**首页公告 `notice` 与站点关闭原因 `close_reason` 仍原样输出**，实测注入成功 |
| H-4 浏览口径统一 | ✅ 已修复 | 商品、文章、自定义页匿名均不再累加；登录后正常 +1 |
| H-5 割接提示 | ✅ 已补齐 | README 新增「割接提示（口令与旧端）」+ 口令不 trim 说明 |
| H-6 部署文档修正 | ✅ 已修正 | Python ≥ 3.12、`check --deploy` 告警说明、Nginx 443 + TLS、Redis 缺包说明均已写入 |

**总体判定：可以推送上线（Go）。** 无阻断项、无功能回归；仅 H-3 有 2 个 `|safe` 入口漏清洗（管理员配置项，建议合并前补 2 行），其余为提示级。

质量门禁（Django 6.1.4 pin 环境）：`migrate` / `import_shopxo`(5983 行) / `seed_demo` 正常；`makemigrations --check` 无漂移；`check --deploy` exit 0（2 条预期 `shopxo.W001`）；`smoke_test` **299 PASS / 0 FAIL**（v6 为 291）；103 条静态路由 × 非法参数（前台+后台）**0 个 500**。仓库共 47 个提交。

---

## 1. H-1 注册后自动登录 cycle_key

实现：[services/user.py#L159-L164](file:///workspace/shopxo-lvj1bego/services/user.py#L159-L164) 在写 `user_id` 前调用 `cycle_key()`，与密码登录、验证码登录、后台登录三处保持一致。

实测（会话固定攻击复现）：

```
攻击者预置 sessionid=ul59hyp7yr（DB 中存在该会话）
受害者用它注册 -> 注册后 sessionid 变为 1lio25ik6a（已更换）✅
新会话访问 /user/ -> 200（正常登录态）
攻击者原会话访问 /user/ -> 302（已失效）✅
```

对照回归：旧 md5 账号登录仍正常升级为 PBKDF2 且 session 更换；后台登录、`/admin/payment/` 均 200。

## 2. H-2 Redis 缺包快速失败

实现：[shopxo/settings.py#L123-L136](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L123-L136)：设置 `SHOPXO_REDIS_URL` 时先 `import redis`，缺失即抛 `ImproperlyConfigured`。

实测：

```
SHOPXO_REDIS_URL=redis://127.0.0.1:6379/1 + 未装 redis 包
  -> manage.py check 直接抛：已设置 SHOPXO_REDIS_URL，但未安装 redis 依赖：请执行 pip install redis ✅
未设置 SHOPXO_REDIS_URL
  -> 正常启动（Sqlite/LocMem），check 仅 2 条支付渠道 W001 ✅
```

文档同步：[README.md#L453](file:///workspace/shopxo-lvj1bego/README.md#L453) 已说明该 fail-fast 行为。

> 提示（J-4）：仅校验"包是否安装"，若 Redis 服务不可达仍会在请求期报错（Django 标准行为），如需更强保障可加连接自检或缓存降级。

## 3. H-3 富文本清洗下沉（逐入口实测）

| 入口 | 实现位置 | 注入 `<script>alert(2)</script><img onerror>` 后 |
| --- | --- | --- |
| 商品详情页 | [services/goods.py#L196-L203](file:///workspace/shopxo-lvj1bego/services/goods.py#L196-L203)（页面与 API 共用） | ✅ 已清洗，正文保留 |
| `/api/goods/detail/` | 同上 | ✅ 返回 `<p>正文</p><img src="x">`，无 script/onerror |
| 文章正文 | [apps/core/views.py#L81-L86](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L81-L86) | ✅ 已清洗 |
| DIY 公告组件 | [services/design.py#L307-L311](file:///workspace/shopxo-lvj1bego/services/design.py#L307-L311) | ✅ `blocks()` 输出已清洗 |
| DIY 自定义 HTML 组件 | [services/design.py#L336-L339](file:///workspace/shopxo-lvj1bego/services/design.py#L336-L339) | ✅ 已清洗 |
| 自定义页 HTML | [apps/design/views.py#L226-L240](file:///workspace/shopxo-lvj1bego/apps/design/views.py#L226-L240) | ✅ 已清洗，正文保留 |
| 站点版权 | [apps/core/context_processors.py#L12-L18](file:///workspace/shopxo-lvj1bego/apps/core/context_processors.py#L12-L18) + [#L45-L46](file:///workspace/shopxo-lvj1bego/apps/core/context_processors.py#L45-L46) | ✅ 实测版权区块仅剩 `<b>C</b>` |
| **首页公告** | [apps/core/views.py#L56](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L56) → [templates/index.html#L5](file:///workspace/shopxo-lvj1bego/templates/index.html#L5) | ❌ **未清洗**，实测输出 `<span><b>N</b><script>alert("N")</script></span>` |
| **站点关闭原因** | [apps/core/views.py#L103](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L103)、[apps/core/middleware.py#L31](file:///workspace/shopxo-lvj1bego/apps/core/middleware.py#L31) → [templates/closed.html#L8](file:///workspace/shopxo-lvj1bego/templates/closed.html#L8) | ❌ **未清洗**（同为 `|safe`） |

### J-1【建议·中】首页公告与站点关闭原因两处 `|safe` 漏清洗

`shop_context` 里的 `site.notice` 已清洗，但首页视图另取了一份未清洗的 `notice` 传给 [templates/index.html#L5](file:///workspace/shopxo-lvj1bego/templates/index.html#L5)，导致后台"店铺公告"配置可直接注入脚本（关闭原因同理）。二者均为管理员可写配置，风险面与已修复项一致，建议补 2 行：

```python
# apps/core/views.py:56
"notice": richtext_service.clean(config_service.get("common_shop_notice", "")),
# apps/core/views.py:103 与 apps/core/middleware.py:31
"close_reason": richtext_service.clean(config_service.get("home_site_close_reason", "站点升级中...")),
```

其余剩余面（提示级）：

- **J-2** 自定义页 `css_content` / `js_content` 仍原样输出（[templates/custom_view.html#L10-L14](file:///workspace/shopxo-lvj1bego/templates/custom_view.html#L10-L14)）——这是"自定义页允许写 JS"的功能前提，只能管理员填写；建议后台页面标注风险，并考虑加 CSP 限制。
- **J-3** 清洗会剥除 inline `style` 与 `data:` 图片：实测 27 条商品富文本中 2 条含 `style=`、0 条含 `data:image`，样例长度 596→589（影响小，但导入的老版详情页排版可能走样）；README 已说明 `data:` 会被剥离。
- 21 条 XSS payload 复测（script/onerror/javascript:/svg/iframe/style/实体编码/嵌套）仍 **0 绕过**，清洗器本身未回退。

## 4. H-4 统计口径统一

实现：[apps/design/views.py#L235-L238](file:///workspace/shopxo-lvj1bego/apps/design/views.py#L235-L238) 自定义页访问量改为仅登录用户累加，与商品/文章一致。

实测：

```
自定义页：匿名后 access 0（不变）→ 登录后访问 access 1 ✅
商品详情：匿名 6175 -> 6175；登录 +1（由 299 项 smoke 覆盖）✅
文章正文：匿名 267 -> 267 ✅
```

口径统一后，"浏览量/热门排序"只反映登录用户行为，这一点已在 v6 报告中提示，仍建议运营侧知悉（如需游客 PV，可后续加异步访问日志表，不影响当前正确性）。

## 5. H-5 / H-6 文档

- 新增 [README.md#L345-L350](file:///workspace/shopxo-lvj1bego/README.md#L345-L350)「割接提示（口令与旧端）」：透明升级不可逆、旧 PHP 同库无法登录、建议停用旧端或独立库；并明确"口令不做 trim"（J-6：含首尾空格的极少数旧账号需重置，已在文档说明）。
- [README.md#L16](file:///workspace/shopxo-lvj1bego/README.md#L16) 标注 **Python ≥ 3.12**（Python 3.13 + Django 6.1.4 为验证组合）。
- [README.md#L57](file:///workspace/shopxo-lvj1bego/README.md#L57) 把 `check --deploy # 0 issues` 改为"应无 ERROR；未配置支付渠道会有 2 条 `shopxo.W001` 告警"，与实际输出一致。
- [README.md#L420-L447](file:///workspace/shopxo-lvj1bego/README.md#L420-L447) Nginx 示例改为 80 跳转 + 443 TLS，并提示 `SHOPXO_HTTPS` / `CSRF_TRUSTED_ORIGINS`（J-5：`http2 on;` 需 nginx ≥ 1.25.1，旧版本写成 `listen 443 ssl http2;`）。
- [README.md#L453](file:///workspace/shopxo-lvj1bego/README.md#L453) 补充 Redis 缺包启动失败说明。

## 6. 回归与门禁

| 项目 | 结果 |
| --- | --- |
| `smoke_test`（299 项断言，含新增 H-1~H-4 回归） | **299 PASS / 0 FAIL** |
| 103 条静态路由 × 非法参数（前台 + 后台） | **0 个 500 / 异常** |
| `makemigrations --check` | No changes detected |
| `check --deploy`（生产变量） | exit 0（2 条预期 `shopxo.W001`） |
| 口令链路（旧 md5 → 升级 → 复登 → 改密 → 后台登录/改密） | 全部通过 |
| 支付/库存/售后/超时关单/CSRF/限速/支付页归属 | 由 299 项断言覆盖，无回归 |
| 富文本 XSS（21 payload + 各入口端到端） | 清洗器 0 绕过；2 个 `|safe` 入口见 J-1 |

## 7. 上线建议（最终）

**Go —— 可以推送上线。** 合并前建议顺手补 J-1（2 处 `richtext.clean`，避免"公告注入"这一遗留面），上线时按下表执行运维项：

| # | 事项 |
| --- | --- |
| 1 | 环境变量：`SHOPXO_DEBUG=0`、`SHOPXO_SECRET_KEY`、`SHOPXO_ALLOWED_HOSTS`、`SHOPXO_HTTPS=1`、`SHOPXO_CSRF_TRUSTED_ORIGINS`、`SHOPXO_TRUSTED_PROXIES` |
| 2 | 支付渠道参数齐全（否则收银台不可用 + `shopxo.W001`），`common_pay_mock_fallback_allow=0` |
| 3 | cron/systemd timer 每分钟执行 `manage.py order_auto_close` |
| 4 | Redis：先 `pip install redis` 再设 `SHOPXO_REDIS_URL`；Redis 不可用会直接影响登录限速与验证码 |
| 5 | 割接：整站切换后停用旧 PHP，或 Django 使用独立库（口令升级不可逆） |
| 6 | MySQL 环境重跑 `migrate` + `tools/smoke_test.py`（当前验证为 SQLite） |
| 7 | 后续排期：J-1 公告/关闭原因清洗、J-2 CSP、P1-12 规格组合增删、P1-13 剩余功能（RBAC、评价、积分等） |

## 8. 本地验证环境与状态

```bash
python3 -m venv /tmp/venv614 && /tmp/venv614/bin/pip install -r requirements.txt   # Django 6.1.4
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=testserver,localhost,127.0.0.1
rm -f db.sqlite3 && python manage.py migrate && python manage.py import_shopxo && python manage.py seed_demo
python manage.py makemigrations --check --dry-run     # No changes detected
python tools/smoke_test.py                            # 299 PASS / 0 FAIL
SHOPXO_REDIS_URL=redis://127.0.0.1:6379/1 python manage.py check   # ImproperlyConfigured（未装 redis）
SHOPXO_DEBUG=0 SHOPXO_SECRET_KEY='<50+ 位随机>' SHOPXO_ALLOWED_HOSTS=example.com SHOPXO_HTTPS=1 \
  python manage.py check --deploy                     # exit 0（2 条 W001）
```

本轮脚本（临时目录，不入库）：`/tmp/v17.py`（H-1/H-3/H-4 定向复验）、`/tmp/fuzz3.py`（103 路由参数模糊）。

- 工作分支：`review7-34366241`（指向 `343662413`），**无新增提交、未推送**；
- 代码零改动（`git status` 干净，报告为唯一新增文件）；仓库共 47 个提交；
- 历史基线：`/home/trae/review/report_v2_7a92168.md`、`report_v3_db49b71a.md`、`report_v4_f30b02b6.md`、`report_v5_5ebc70d8.md`、`report_v6_6db21b00.md`。
