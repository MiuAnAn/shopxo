# ShopXO Django 重构代码审查报告（v6 · 硬化提交复审）

- 复审对象：`django-refactor` @ `6db21b004`（在 `5ebc70d89` 之后 6 个提交：口令升级、匿名浏览、cycle_key、富文本清洗、依赖锁定、部署文档）
- 来源：共享 bundle `/home/trae/shopxo/django-refactor.bundle` → 本地分支 `review6-6db21b00`
- 复审方式：读 6 个提交 diff → **用 `requirements.txt` 的 pin 新建独立环境**（Django 6.1.4）重跑全链路 → 21 条 XSS payload / 口令新旧格式 / 会话固定 / 统计口径 / Redis 配置等针对性攻击脚本 → 103 条路由参数模糊测试 + 回归
- 立场：**只审查，未修改任何代码、未提交、未推送**

## 结论

| 项 | 结论 | 一句话说明 |
| --- | --- | --- |
| 口令哈希升级 | ✅ 达成，附 4 点注意 | 旧 `md5(salt+pwd)` 账号可正常登录并透明升级为 PBKDF2，未锁死；空口令账号未被旁路 |
| 匿名浏览不写库 | ✅ 达成 | 匿名访问商品/文章均不再写 `sxo_goods_browse` / `access_count`；统计口径有变化需产品确认 |
| cycle_key | ⚠️ **未覆盖全部路径** | 密码登录、验证码登录、后台登录已覆盖；**注册后自动登录未 cycle_key**，实测会话固定仍可复现 |
| 富文本清洗 | ⚠️ 仅页面层 | 21 条 payload 全部拦截；但 `/api/goods/detail/` 与订单快照仍返回原始 HTML，DIY/公告/版权仍 `|safe` |
| 依赖锁定 | ✅ 达成 | 5 个 pin 全部真实可安装，用 pin 建的环境 `smoke_test` 291 项全通过；但 Django 6.1.4 要求 **Python ≥ 3.12**，文档未写 |
| 部署文档 | ⚠️ 基本可执行 | `collectstatic` 实测 357 文件、systemd/nginx/cron 结构正确；3 处与实现不一致（见 H-6） |

**总体：无功能回归，无新阻断项。建议合并前补 2 个极小修复（H-1 注册 cycle_key、H-2 Redis 配置校验），并把 H-3 富文本清洗点作为决策项确认。**

质量门禁（Django 6.1.4 pinned 环境）：`migrate` / `import_shopxo`(5983 行) / `seed_demo` 正常；`makemigrations --check` 无漂移；`collectstatic` 357 文件；`check --deploy` exit 0（2 条预期 `shopxo.W001`）；`smoke_test` **291 PASS / 0 FAIL**（v5 为 270）。同一份代码在 Django 5.2.20 下同样 291 PASS（向后兼容）。

---

## 1. 口令双格式兼容与透明升级

实现：[services/user.py#L27-L58](file:///workspace/shopxo-lvj1bego/services/user.py#L27-L58) 新增 `is_django_hash()` / `pwd_make()` / `pwd_verify()` / `pwd_upgrade_if_needed()`；登录 [#L79-L113](file:///workspace/shopxo-lvj1bego/services/user.py#L79-L113)、注册 [#L114-L165](file:///workspace/shopxo-lvj1bego/services/user.py#L114-L165)、改密 [#L233-L244](file:///workspace/shopxo-lvj1bego/services/user.py#L233-L244)、后台登录与 [#L101-L128](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L101-L128) 改密页；字段扩至 128（[apps/user/models.py#L61](file:///workspace/shopxo-lvj1bego/apps/user/models.py#L61) + 迁移 `0002_alter_user_pwd` / `0002_alter_admin_login_pwd`，实测迁移正常应用）。

实测（构造真实旧数据：`md5(salt + pwd)`、32 位）：

```
旧账号登录            -> 通过；pwd 变为 pbkdf2_sha256$…
升级后再次登录        -> 通过（新哈希可正常校验）
错误密码              -> 拒绝（无异常）
空口令账号 + 空密码    -> 拒绝（md5(salt) ≠ ""，未被旁路）
新注册                -> pbkdf2_sha256$…（salt 仍写入但已不参与校验）
前台改密（旧 md5 用户）-> "密码修改成功"，新口令 PBKDF2
后台旧 md5 管理员登录  -> 302，login_pwd 升级为 PBKDF2
/admin/password/      -> 200；原密码错误被拦截；改密后为 PBKDF2
```

与 legacy 对齐性核对：[legacy/app/common.php#L5141-L5144](file:///workspace/shopxo-lvj1bego/legacy/app/common.php#L5141-L5144) 为 `md5($salt.trim($pwd))`，本项目为 `md5(salt + pwd)`（**未 trim**）。

需要注意（不阻断，但建议记录/处理）：

1. **混跑割接风险（H-5）**：透明升级会把 `sxo_user.pwd` 改成 PBKDF2。若割接期 Django 与旧 PHP 同时连同一个库，**已升级用户在旧 PHP 后台将无法登录**（旧端只认 md5）。建议割接窗口内 PHP 侧只读，或升级前统一重置口令。
2. **首尾空格口令**：legacy 会 `trim()`，Django 侧不 trim，极少数口令含首尾空格的旧账号会校验失败（可加 `pwd.strip()` 兼容）。
3. `salt` 字段升级后已无用途但仍写入（数据冗余，可后续清理）；`pwd_upgrade_if_needed` 落库未做异常兜底，写库失败会让登录 500（低概率）。
4. `is_django_hash` 未覆盖 Django 的 `md5$…`/`sha1$…` 旧哈希前缀——本项目从未产生这两种，导入数据也不会有，可忽略。

---

## 2. 匿名浏览不写库与统计口径

实现：[apps/goods/views.py#L103-L112](file:///workspace/shopxo-lvj1bego/apps/goods/views.py#L103-L112)、[apps/core/views.py#L77-L82](file:///workspace/shopxo-lvj1bego/apps/core/views.py#L77-L82) 仅在登录时写 `GoodsBrowse` / 自增 `access_count`。

实测：

```
匿名浏览商品：browse 8 -> 8，access 6175 -> 6175   ✅ 不写库
登录浏览商品：browse 8 -> 9，access 6175 -> 6176   ✅ 正常累加
匿名浏览文章：access 267 -> 267                     ✅
登录浏览文章：access 267 -> 268                     ✅
```

口径影响（需产品确认）：

1. 商品/文章的"浏览量"从此**只统计登录用户**，后台报表与 `sort=access` 热门排序（[services/goods.py#L29](file:///workspace/shopxo-lvj1bego/services/goods.py#L29)）不再包含游客，与 PHP 原系统口径不同；
2. 自定义页面仍对匿名 +1（[apps/design/views.py#L235](file:///workspace/shopxo-lvj1bego/apps/design/views.py#L235)），同一站点内统计规则不一致（H-4，建议统一或改为 PV 表异步统计）；
3. 若运营依赖"浏览记录"做推荐/足迹，"游客浏览"从此不可见（原系统同样以 `user_id=0` 记录）。

---

## 3. cycle_key 覆盖情况

覆盖情况：密码登录 [services/user.py#L104-L110](file:///workspace/shopxo-lvj1bego/services/user.py#L104-L110)、验证码登录 [#L200-L206](file:///workspace/shopxo-lvj1bego/services/user.py#L200-L206)、后台登录 [apps/adminpanel/views.py#L84-L90](file:///workspace/shopxo-lvj1bego/apps/adminpanel/views.py#L84-L90) 均已 `cycle_key()`。

**未覆盖：注册后自动登录**（[services/user.py#L161-L163](file:///workspace/shopxo-lvj1bego/services/user.py#L161-L163) 直接写 `session["user_id"]`）。实测会话固定攻击：

```
攻击者预置 sessionid=vwdx6ko8gn（已写入 DB 会话）
受害者用该会话注册 -> 注册后 sessionid 仍为 vwdx6ko8gn（未更换）
访问 /user/ -> 200（该会话已成为受害者账号的登录态）  ❌
对照：密码登录 旧 10ftn0ylbs -> 新 gcfjg9s8v4（已更换）✅
```

### H-1【重要】注册路径缺 cycle_key，会话固定可复现

建议在 [services/user.py#L161](file:///workspace/shopxo-lvj1bego/services/user.py#L161) 补一行（与其它三条路径保持一致）：

```python
    request.session.cycle_key()          # 防会话固定：注册自动登录同样更换 session key
    request.session["user_id"] = user.id
```

影响面：攻击者需先让受害者使用其预设的 session cookie（子域注入/中间人/共享域名场景），属经典会话固定；README 已宣称"防会话固定"，此为声明与实现不一致，建议合并前修复。

---

## 4. 富文本白名单清洗（是否可绕过）

实现：[services/richtext.py#L26-L53](file:///workspace/shopxo-lvj1bego/services/richtext.py#L26-L53)，先正则剔除 `script/style/iframe/object/embed/form` 块，再用 bleach 白名单（协议限 http/https/mailto），最后 `strip=True`。

实测 21 条 payload，**绕过数 0**：

| 输入 | 输出 |
| --- | --- |
| `<script>alert(1)</script>` | 空 |
| `<img src=x onerror=alert(1)>` | `<img src="x">` |
| `<a href="javascript:alert(1)">` / `JaVaScRiPt:` / `jav&#x09;ascript:` | `<a>x</a>` |
| `<svg onload=…>` / `<iframe>` / `<style>` / `<form>` / `<object><embed>` | 全部剔除 |
| `<div style="…javascript:…">` / `<p onclick=…>` / `<td background=…>` | 属性被剥除 |
| `<img src="data:image/svg+xml;base64,…">` | `<img>`（协议不在白名单） |
| `<scr<script>ipt>` / `</script><script>` / `<math><mtext><script>` | 输出转义文本或空 |

端到端：把 `<img src=x onerror=…><script>` 写入 `content_web` 后请求 `/goods/<id>/`，响应中 `onerror` 与 `<script>alert` 均为 `False`，正文正常保留。

剩余面（H-3，建议做决策）：

1. **清洗只在 HTML 页面层**：[apps/api/views.py#L163](file:///workspace/shopxo-lvj1bego/apps/api/views.py#L163) 的 `/api/goods/detail/` 仍原样返回 `content_web`，实测返回 `<p>ok</p><script>alert(3)</script>`；订单快照 `goods_content_web`（[apps/order/models.py#L212](file:///workspace/shopxo-lvj1bego/apps/order/models.py#L212)）同样存原始内容。若 APP/小程序把该字段当 HTML 渲染，存储型 XSS 依然存在。建议改为**写入时清洗**（后台保存/导入），或在 service 层统一 DTO 清洗。
2. 其余 `|safe` 富文本仍免清洗：DIY 组件 HTML（[templates/includes/diy/html.html#L1](file:///workspace/shopxo-lvj1bego/templates/includes/diy/html.html#L1)）、公告（[templates/index.html#L5](file:///workspace/shopxo-lvj1bego/templates/index.html#L5)）、版权（[templates/base.html#L96](file:///workspace/shopxo-lvj1bego/templates/base.html#L96)）、自定义页面 `css/html/js_content`（[templates/custom_view.html#L10-L14](file:///workspace/shopxo-lvj1bego/templates/custom_view.html#L10-L14)）。这些均只能由管理员填写，属"可信输入"，但一旦管理员账号被劫持即成存储型 XSS 通道，建议至少对公告/版权做与商品详情一致的清洗，自定义页面明确标注风险。
3. `class` 属性对所有标签放开：可用站点既有工具类（如 `fixed-top w-100`）做覆盖层遮挡（钓鱼点击），属低危 UI 欺骗，建议收窄到白名单类名或直接禁用。
4. `data:` 图片被剥离：历史富文本若用 base64 内联图片会显示空白（内容损失，非安全问题），建议对 `img/src` 单独允许 `data:image/`。

---

## 5. 依赖锁定一致性

[requirements.txt](file:///workspace/shopxo-lvj1bego/requirements.txt#L1-L14) 现全部使用 `==`：

| 包 | pin | 实测可安装 | 备注 |
| --- | --- | --- | --- |
| Django | 6.1.4 | ✅ | **Requires-Python ≥ 3.12**（实测用 Python 3.13.5）；此前各轮验证环境为 5.2.20 |
| cryptography | 49.0.0 | ✅ | 支付宝/微信验签 |
| bleach | 6.3.0 | ✅ | 富文本清洗 |
| qrcode | 8.2 | ✅ | 微信 Native 二维码 |
| Pillow | 13.0.0 | ✅ | 二维码 PNG |
| mysqlclient / redis / gunicorn | 注释（可选） | — | 未锁定；与"版本已锁定"表述略有出入 |

实测（用 pin 新建 `/tmp/venv614`）：`pip install -r requirements.txt` 成功 → `migrate` / `import_shopxo` / `seed_demo` / `makemigrations --check` / `check --deploy` / `collectstatic` / `smoke_test` **291 PASS** 全部通过；同代码在 Django 5.2.20 下亦 291 PASS，说明依赖升级未破坏兼容。

补充：`Django==6.1.4` 把最低 Python 从 3.10 抬到 **3.12**，而 README 未注明（H-6）。

---

## 6. 部署文档可执行性

实测可执行部分：`collectstatic --noinput` → 357 文件；`check --deploy`（生产变量）→ exit 0；`order_auto_close` 调度说明与 [README.md#L380-L430](file:///workspace/shopxo-lvj1bego/README.md#L380-L430) 一致；systemd 单元、Nginx 反代、环境变量表结构正确，`SHOPXO_DB_*` 与 [shopxo/settings.py#L88-L104](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L88-L104) 对应。

### H-2【重要·部署】设置了 `SHOPXO_REDIS_URL` 但未安装 `redis` 包 → 登录直接 500

[shopxo/settings.py#L121-L131](file:///workspace/shopxo-lvj1bego/shopxo/settings.py#L121-L131) 按环境变量切 `django.core.cache.backends.redis.RedisCache`；而 `requirements.txt` 中 `redis` 仍是注释，README 6.1 表格把它标为"建议"却未在该行提示需要装包。实测（未安装 redis、仅设置 `SHOPXO_REDIS_URL`）：

```
POST /api/user/login/ -> ModuleNotFoundError: No module named 'redis'（HTTP 500）
security.record_failure(...) -> 同上
```

建议：① 在 6.1 表格该行标注"需 `pip install redis`"；② 启动时校验 `SHOPXO_REDIS_URL` 与包可用性，缺失直接用 `ImproperlyConfigured` 快速失败（参考 SECRET_KEY 的 fail-closed 策略），避免上线后登录报 500；③ 或把 `redis` 取消注释并纳入锁定。

### H-6【建议】文档 3 处与实现不一致

1. [README.md#L55](file:///workspace/shopxo-lvj1bego/README.md#L55) `python manage.py check --deploy  # 0 issues`：实测有 2 条 `shopxo.W001`（支付宝/微信未配置时），应为"渠道配置完整后 0 issue"或说明告警含义；
2. 未注明 **Python ≥ 3.12**（Django 6.1.4 要求），只写了 `python3 -m venv`；
3. Nginx 示例只给 `listen 80`，但上线清单要求"全站 HTTPS"，缺 443/证书与 `SECURE_PROXY_SSL_HEADER` 的对应说明（settings 支持 `SHOPXO_HTTPS`，文档未给示例）。

---

## 7. 回归验证

| 项目 | 结果 |
| --- | --- |
| 路由参数模糊测试（103 条静态路由 × 15 个非法参数，前台 + 后台） | **0 个 500 / 异常** |
| POST 非法参数（地址/售后/改密/后台运营 8 项） | 全部 200/302，无 500 |
| 口令链路（旧 md5 → 升级 → 复登 → 改密 → 后台升级/改密） | 全部通过 |
| 会话固定（登录/后台登录/注册） | 登录侧通过，**注册侧仍可复现（H-1）** |
| 富文本注入（21 payload + 页面端到端） | 页面层 0 绕过；API/快照仍原始（H-3） |
| 匿名/登录统计 | 商品、文章行为符合预期；自定义页面口径不一致（H-4） |
| `smoke_test` | 291 PASS / 0 FAIL（6.1.4 与 5.2.20 均通过） |
| 支付/库存/售后/关单 | 由 291 项断言覆盖，无回归 |

---

## 8. 结论与建议

**可以推送（无回归、无新阻断）**，但建议在合并前完成 2 个极小修复，并把 1 个策略项定下来：

| 优先级 | 项 | 改动量 |
| --- | --- | --- |
| 建议合并前 | H-1 注册路径补 `cycle_key()`（[services/user.py#L161](file:///workspace/shopxo-lvj1bego/services/user.py#L161)） | 1 行 |
| 建议合并前 | H-2 `SHOPXO_REDIS_URL` 与 `redis` 包做启动校验 / 文档标注 | 3-5 行 + 文档 |
| 需产品决策 | H-3 富文本改为写入时清洗（覆盖 API 与订单快照），并明确 DIY/公告/版权/自定义页面的信任边界 | 中 |
| 建议排期 | H-4 统计口径统一（自定义页面/游客 PV） | 小 |
| 建议排期 | H-5 割接期口令升级与旧 PHP 共存策略、legacy `trim` 兼容 | 小 |
| 建议排期 | H-6 文档 3 处修正（0 issues / Python ≥3.12 / HTTPS 示例） | 文档 |

## 9. 本地验证环境与状态

```bash
# 用仓库 pin 新建环境（本轮所有结论均在该环境复现）
python3 -m venv /tmp/venv614 && /tmp/venv614/bin/pip install -r requirements.txt
export SHOPXO_DEBUG=1 SHOPXO_ALLOWED_HOSTS=testserver,localhost,127.0.0.1
rm -f db.sqlite3 && python manage.py migrate && python manage.py import_shopxo && python manage.py seed_demo
python manage.py makemigrations --check --dry-run   # No changes detected
python manage.py collectstatic --noinput            # 357 files
python tools/smoke_test.py                          # 291 PASS / 0 FAIL
SHOPXO_DEBUG=0 SHOPXO_SECRET_KEY='<50+ 位随机>' SHOPXO_ALLOWED_HOSTS=example.com SHOPXO_HTTPS=1 \
  python manage.py check --deploy                   # exit 0（2 条 shopxo.W001）
```

本轮脚本（临时目录，不入库）：`/tmp/v15.py`（口令/富文本/cycle_key/统计）、`/tmp/fuzz2.py`（103 路由 + POST 参数模糊）。

- 工作分支：`review6-6db21b00`（指向 `6db21b004`），**无新增提交、未推送**；
- 代码零改动（`git status` 干净，报告为新增文件）；仓库共 42 个提交；
- 历史基线：`/home/trae/review/report_v2_7a92168.md`、`report_v3_db49b71a.md`、`report_v4_f30b02b6.md`、`report_v5_5ebc70d8.md`。
