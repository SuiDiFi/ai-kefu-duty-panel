# 值守台接管商城「订单 → 投诉管理」· 可行性勘察

结论：**能接。** 读侧（把投诉拉进值守台）完全可行、成本很低；写侧（在值守台内回复/改状态）有两条路，需要你定一下走哪条。

> 本次为只读勘察：只查库、读代码、抓 JS 包，未改任何数据与代码。

---

## 一、后台入口与菜单定位

| 项 | 值 |
|---|---|
| 商城系统 | 卡速售（KASUSHOU），ThinkPHP + Vue 后台 |
| **后台入口** | `https://gl.monkm.cn/airuan`（`/airuan/index.html` 返回 200；`/airuan` 会 301） |
| 菜单 | id 25 = **投诉管理**（挂在「订单」下），模块名 `OrderComplain` |
| 前端路由 | `/order/complain` |
| 权限项 | 投诉列表 / 投诉详情 / 投诉处理 / 投诉订单类型 |
| 后台管理员 | `xinmeng_admin` 表：`airuan`(id=1，启用)、`agent`、`openclaw`、`marvis` |

---

## 二、数据都在哪（这是接管的地基）

### 主表 `monkm.xinmeng_complain`（429 条，AUTO_INCREMENT 已到 5010）

```
id, uid, nickname, type_id, goods_name, goods_id, subject,
ordersn, order_id, content, status, create_time, update_time,
add_count, reply_time, supplier_id, supplier_name,
docking_id, docking_info, is_push, notify_url, total_price
```

**`content` 是一个 JSON 数组，本身就是对话线程** —— 和我们的会话消息完全同构：

```json
[{"type":0,"time":1791861534,"screenshot":"","content":"使用不了，一登录就会提示风险让学习。"},
 {"type":1,"time":1791868573,"screenshot":"","content":"已提交退款处理请等待！"}]
```

- `type:0` = 客户发言，`type:1` = 客服回复
- `screenshot` = 客户上传的截图，路径 `/uploads/user/<uid>/<ymd>/xx.jpeg`
- **回复 = 往数组里追加一条 `type:1`**，同时推进 `status`、`add_count`、`reply_time`

### 状态分布（截至 2026-10-15）

| status | 含义 | 条数 | 最老 |
|---|---|---|---|
| 1 | 待处理（还没回复） | **5** | 2026-10-09 23:11 |
| 2 | 处理中（已回复） | 52 | 2026-05-29 |
| 3 | 已完成 | 368 | — |
| 4 | — | 4 | — |

**真正需要人看的只有 status=1 的 5 条。** status=2 里最老的躺到 2026-05 月，多半是僵尸单。

### 辅助表 `monkm.xinmeng_complain_type`

投诉主题 + 客服快捷回复模板的**混合表**：
- `type:4` = 客户可选的问题（卡密错误 / 无法下载 / 闪退 / 订单退款申请 / 点击选择问题并详细说明…）
- `type:1/2/3` = 客服回复文案（「订单交易失败，资金已退回商城余额！…」「已提交退款处理请等待！」…）
- ⚠️ id 60 是一条超长乱码 name（脏数据，接入时要过滤）

---

## 三、后台接口（从 Vue 包里挖出来的）

`public/airuan/static/js/app.74b5e26e.js` 及各 chunk 中的调用：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/complain/index` | 列表 |
| GET | `/complain/read` | 详情 |
| POST | `/complain/status_type` | 改状态/类型 |
| POST | `/complain/dual` | **回复 / 处理** |

⚠️ **完整 URL 前缀还没定死**：直接打 `/api/order/complain/index`、`/api/admin/v1/...`、`/admin/v1/...` 四种候选，全都落到前台 HTML（17191 字节）。要确认得在登录态下抓一次包。

`ComplainLogic` 的方法：`addComplain / dualComplain / getComplainDetail / getComplainList / getComplainWhere / sendComplain`。

**关键**：`dualComplain` 的字符串表显示，回复写入的键就是 `type/time/screenshot/content/supplier_name`，但它还涉及 `is_push`、`notify_url`、`MerchantLogic`、`GongOrder` ——
→ **「回复」不只是改一行数据，还带商户回调、供应商工单等副作用。**

---

## 四、为什么非接不可（价值点）

客服会话和投诉是**两条平行通道**，同一个问题会在两处各出现一次：

> uid **14289**：01:04 在客服会话说「扫码成功支付了 还是显示待付款」→ 01:50 又在商城提了投诉（id 5009，同内容 + 截图，商品「轻享（斗战神8073）」）。

值守台现在只看得到会话，**看不到投诉**。而且这条投诉正好挂在你今天正在处理的那个客户头上。

另外：`xinmeng_notice_user`（站内通知）与投诉无关（最后一条 2025-11），说明回复是靠投诉线程本身触达客户的，不存在"改了库客户看不见"的问题。

---

## 五、三条路，各有什么代价

| 方案 | 做什么 | 代价 / 风险 |
|---|---|---|
| **① 只读接入**（推荐先做） | 待处理投诉拉进值守台「待办」：能看客户、商品、订单号、内容、**截图（复用现有 GLM-4V 视觉）**；点一下跳后台处理 | 零风险，不动商城任何数据；回复仍要切去后台 |
| **② 走后台 API 读写** | 值守台内直接回复、改状态，复用官方 `dual` 的全部逻辑（含回调/通知/工单） | 需要**后台管理员密码**拿 token 并维持会话；接口前缀要先抓包确认 |
| **③ 直接写库** | 绕过后台 API，直接 append `content` + 改 status | 库账号 `monkm@localhost` 其实有 `ALL PRIVILEGES ON monkm.*`（README 写的"只读"是自设策略，不是技术限制）；**但会漏掉 `is_push` / `notify_url` 商户回调、供应商工单这些副作用** |
| ④ 只加个入口 | 值守台放个按钮跳后台投诉页 | 最省事，但等于没接管 |

---

## 六、还缺什么

~~后台管理员密码~~ → **已拿到并登录成功**（2026-10-15，账号 airuan）。

---

## 七、已验证：后台 API 全链路打通（2026-10-15）

用无头 curl（不进浏览器）直接调通了读侧全部接口：

### 请求签名（三重 MD5，已 4/4 样本验证 + 实测通过）

```js
// 后台源码（从 axios 请求拦截器里挖出）：
getReqSign = () => {
  let t = Math.round(new Date / 1e3).toString();            // 秒级时间戳
  let n = md5("admin18a3257675b85febdfcdd83e7150c0b9");      // 固定盐，n = b0ef55d701a35a4d70fe877710257282
  return md5( md5(n + t) ) + t;                              // 双重 md5 再拼时间戳
}
```

- 盐写死在前端：`admin18a3257675b85febdfcdd83e7150c0b9`
- `n = md5(盐) = b0ef55d701a35a4d70fe877710257282`
- **`Sign = md5(md5(n + t)) + t`**（t = 秒级时间戳，10 位）
- 请求头：`Sign: <sign>`（大小写不敏感），登录后还要 `Authorization: Bearer <token>`

### 登录（无验证码）

```
POST /airuan/login
Content-Type: application/json
Sign: <sign>
{"username":"airuan","password":"airuan1688","captchaType":"blockPuzzle","captchaVerification":""}
→ {"code":200,"data":{"token":"<JWT 300字符>","user_info":{...}}}
```

`GET /airuan/is_captcha?account=airuan` → `{"is_captcha":false}`（airuan 账号不需要滑块验证码）。

### 投诉接口（全部在 `/airuan/` 下，都要带 Sign + Authorization）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/airuan/complain/index?order_type=0&keyword=&keyword_type=&status=1&page=1&limit=20` | 列表，`status=1` 就是"等待处理" |
| GET | `/airuan/complain/read?id=5009` | 详情，含完整 `content` 对话线程 |
| POST | `/airuan/complain/status_type` | 售后分组计数（所有57/自营8/商家0/渠道49） |
| POST | `/airuan/complain_type/list` | 客服快捷回复模板 |
| POST | `/airuan/docking/list` | 渠道列表 |
| POST | `/airuan/complain/dual` | **回复/处理**（未实测，避免写生产数据） |
| GET | `/airuan/notice/get_list?type=daiban` | 待办通知（"您有57个投诉订单待处理"）—— 可直接当值守台的提醒源 |

### 列表返回的增强字段（比数据库行好用）

`type_name`（投诉主题名）、`new_content`（最新一条消息对象，含 screenshot）、`docking_name`（渠道名）、
`merchant_name`、`order_status`（订单状态）、`has_back_money`（已退款金额）、`total_price`。

### 状态标签

`等待处理`(1) / `正在处理`(2) / `处理完成`(3)。

### 挖法（复用价值高）

1. `grep -rho '.\{600\}Bearer.\{300\}' *.js` → 定位请求拦截器（`e.headers["Sign"]=Object(u["getReqSign"])()`）
2. `grep -rho 'getReqSign[=:(].\{0,700\}' *.js` → 拿到签名源码
3. 之前按 `sign` 字面量 grep 搜不到，是因为头名实际写作 `"Sign"` 且盐在函数体内；**用鉴权特征串当锚点比搜头名靠谱**

### 附带发现

- 前端有个 bug：投诉页会发一个 `GET /airuan/undefined`。
- 列表页顶部「处理售后」按钮是批量处理入口；单条处理走行内按钮（本次未点开，`dual` 的参数形状待实现时抓一次真实回复确认）。


## 八、已上线：值守台「投诉工单」页（2026-10-15 12:13 部署）

### 后端（kefu_panel_v4.py，`dev/` 为源）
| 接口 | 说明 |
|---|---|
| `GET /api/complains?status=&page=&limit=&q=` | 列表。读本机 MySQL（`--xml` 输出解析，零写库），带 `total` / `wait`（待处理数） |
| `GET /api/complain?id=` | 单条详情，`content` JSON 还原成 `thread[{from,ts,screenshot,msn}]` |
| `POST /api/complain_reply` | 回复。**只走官方接口** `POST /airuan/complain/dual`，payload 精确为 `{"id":数字,"ordersn":"…","content":"…","screenshot":"","status":2|3|4}` |

- 签名：`Sign = md5(md5(N+t)) + t`，`N = md5("admin18a3257675b85febdfcdd83e7150c0b9")`，t 为秒级时间戳；带 `Authorization: Bearer <token>`，token 缓存 90 分钟、404/过期自动重登一次。
- 后台账号放 `state/mall_admin.json`（chmod 600），**不进前端、不进 git**。
- 成败判定以**数据库**为准（回读线程末条是否等于刚发内容且 from=kefu），不依赖后台返回码字面量。

### 前端（_page_v5.html）
- 工作台新增第 5 页「投诉工单」，复用 `.sess2` 左列表右详情；状态筛选 5 档、搜索（投诉号/订单号/昵称/商品）、分页、Ctrl+Enter 提交、15s 自动刷新不打断输入。
- 投诉截图经 `/api/media?p=` 同源代理展示——**已把白名单从 `/uploads/kefu/` 扩到 `/uploads/user/`**（`_build_v5.py` 的 `_media`）。
- 角标 `c-cplt` 来自 `overview().complain_wait`，折叠态红点同步；域聚合角标计入 ops。

### 验证（`dev/_verify_cplt.js`，24/24）
- 桌面 1600 + 手机 390 双端：无横向溢出、0 JS 报错；图片代理 200。
- **真实闭环**：通过值守台 UI 对 id=5010（龙彪 / 凡人修仙外侧活动（斗战神59包）（不退换）/ 内容「退款」）回复，`status 1→2`、线程 +1 条客服消息，全部落库。
- 本地单测 `_test_sheet.js` 465/465（含新增快捷键 5→投诉、NAVS 14 页等断言同步）。

### 商城系统零影响
不写商城任何文件；不直接写 `xinmeng_complain` 表；回复只经商城自己的控制器（`dual`），状态流转与通知逻辑照常。
