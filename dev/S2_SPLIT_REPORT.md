# S2 · kefu_panel.py 按业务域拆分 —— 部署验证报告

> 时间：2026-10-17 17:40　部署 TAG：`bak_s2`　服务器：103.236.91.5（kf.monshop.cn）
> 状态：**已上线，线上只读验证 65/65 全通过，四个服务全部 active**

---

## 一、做了什么

`kefu_panel.py` 原本是 7094 行 / 416 KB 的单文件。分两步拆：

### S1 · 页面外置（前一轮已部署）

把内联在 `.py` 里的整张页面搬到 `panel_page.html`（登录页 → `panel_login.html`），
按 **mtime 热读** —— 以后改前端推两个 HTML 就行，**服务不用重启**。

| | 拆之前 | S1 之后 |
|---|---|---|
| 产物行数 | 7094 | 3211 |
| 产物体积 | 416 KB | 114 KB（**-72%**） |

### S2 · 按业务域拆 Python（本轮）

| 文件 | 装什么 | 行数 |
|---|---|---|
| `panel_common.py` | 导入与全局常量：`kw/ka/kl/kr/magic_link/tsy` + `BASE/ST/AUTH/AI_*` | 61 |
| `panel_ops.py` | 会话释放/撤回、急停/模式、鉴权、操作口令、码支付登录态 | 251 |
| `panel_data.py` | 数据采集、统计、hq 归档、客户需求档案、`overview`/`stream` | 375 |
| `panel_mall.py` | 客户档案 / 试答沙盒 / 发消息 / 话术库 + 商城投诉 | 459 |
| `panel_aftersale.py` | 售后单据对齐、换货批准、悬空款补单、工单联动 | 391 |
| `panel_cfg.py` | 模型接口、AI 售后权限、人工接管自动判断 | 268 |
| `kefu_panel.py` | **只剩 HTTP 层**（`class H` + `main`） | 538（源）/ 1563（产物） |

依赖方向严格单向：`kefu_panel` → 业务模块 → `panel_common` → `kefu_watch` / `ai.*` / `kefu_action`，不允许反向 import。

---

## 二、怎么证明「只搬运、没改逻辑」

1. **保真度核验**（`dev/_verify_split_fidelity.py`）
   用 ast 逐个比对顶层块：原件 130 个具名块（def/class/常量）**全部原文落地**，
   无重复 def/class、六个模块**零新增函数**、顶层块行数不减（1943 → 2082，多的是 import 转手行）。

2. **不动点验证**（`dev/_unsplit_s2.py`）
   把六个模块反向拼回原件 → 重跑拆分 → 六个模块**字节级不变**。

3. **漏 import 检测**（`dev/_test_imports.py` G/H 节）
   用 `co_names` 减去属性名、函数内局部 import、方法名，得到每个文件真正依赖的全局名，
   逐个 `hasattr` 断言 —— **连要上线的产物 `kefu_panel_v5.py` 一起查**。
   只「能 import 成功」是查不出这类错的（要跑到那一行才 NameError）。

---

## 三、过程中抓到并修掉的 4 个真问题

| # | 问题 | 后果 | 修法 |
|---|---|---|---|
| 1 | 切函数时只缩短区间尾部 | `sync_get`/`sync_set`/`sync_view` 被整段弄丢，而该切的反倒留在原地 | 必须把区间**拆成两段** |
| 2 | `tsy`（ticketsync）被 mall / data / aftersale / HTTP 层四处用，却留在 aftersale | mall 要反向 import aftersale = **循环 import** | 和 `kw/ka/kl` 一样落到 `panel_common` |
| 3 | 主文件 stdlib import 只留了 `json/os/sys` | 构建器注入的「登录会话 / AI 知识库 / SSE」几段要用 `secrets`/`shutil`/`datetime` → **上线即 NameError** | 头部原有整串 stdlib import 全保留 |
| 4 | 拆分脚本把输入 `.pre_s2` 又当输出写 | **原件被覆盖成 534 行** | 用 `baseline/` 的产品镜像 + 现主文件的 HTTP 段反向重建（`_unsplit_s2.py`），2188 行、14 个分区锚点全对；脚本改为只写 `kefu_panel_v4.py` |

另：`_cplt_need_flag` / `_swap_index` 落到 `panel_mall`（mall.complains 要用、aftersale 又要用 mall.db_rows），同样是躲循环 import。

---

## 四、回归结果

**Python 21 个文件全绿**

| 用例 | 结果 | 用例 | 结果 |
|---|---|---|---|
| `_test_imports.py`（本轮新增主体） | 全通过（含 G/H 产物检查） | `_test_aftersale.py` | 79 / 0 |
| `_test_af_wiring.py` | 65 / 0 | `_test_afexec.py` | 65 / 0 |
| `_test_afguard.py` | 80 / 0 | `_test_swap_exec.py` | 47 / 0 |
| `_test_swap_panel.py` | 42 / 0 | `_test_hanging.py` | 50 / 0 |
| `_test_ticketsync.py` | 55 / 0 | `_test_weilan.py` | 55 / 0 |
| `_test_auto_takeover.py` | 69 / 0 | `_test_ai_auto_unit.py` | 52 / 0 |
| `_test_card_delivery.py` | 46 / 0 | `_test_replace.py` | 14 / 0 |
| `_test_ops_pass.py` | 全通过 | `_test_wl_status.py` | 全通过 |
| `_test_page_file.py`（S1） | 全通过 | `_test_aftier.py` | 全通过 |
| `_test_extract_fn.py` | 12 / 0 | `_test_sync_panel.py` | 37 / 0 |

**前端 JS 10 个文件全绿**：`_test_sheet.js` 491、`_test_afsync.js` 60、`_test_ai_auto.js` 61、
`_test_hanging_ui.js` 50、`_test_swap_ui.js` 49、`_test_afsheet.js` 37、`_test_afexec_ui.js` 29、
`_test_afpack.js` 26、`_test_ops_ui.js` 63、`_test_wl_ui.js` 29 —— 全部 0 失败。

顺带修的测试债：
- 4 个按源码块切片的测试改指向新模块（aftier→cfg、ops_pass/wl_status→ops、swap_panel→mall+aftersale 双切片）
- 🔴 拆完每个模块有自己的全局，`P.xxx = ...` 打桩失效 → `_test_sync_panel.py` 加 `patch(name, val)` 跨模块打桩
- `_test_extract_fn.py` 改用 `__file__` 定位（原来必须在 `dev/` 下跑）

---

## 五、线上验证（`dev/_verify_s2_online.py`，65/65）

| 组 | 内容 | 结果 |
|---|---|---|
| A | 六个模块文件都在、非空 | 6/6 |
| B | 六个模块都能 import；依赖单向；`tsy` 在 common；主文件不残留业务分区 | 9/9 |
| C | 主文件 HTTP 层 31 个名字全在（含 `tsy`/`time`/`secrets`/`shutil`/`datetime`） | 31/31 |
| D | 14 个业务接口真打得通（overview/stats/demands/complains/open_cplts/models/af_tier/ai_auto/ops_pass/swap_log/speech/hq_history + 主页面） | 15/15 |
| E | 日志无 NameError / ImportError / Traceback；服务 active | 4/4 |

---

## 六、以后要注意

1. **新代码一律落到对应 `panel_*.py`，别再往 `kefu_panel.py` 堆**（那边只留 HTTP 层）。
2. **推 `kefu_panel.py` 时必须同时推那 6 个模块**，少一个就是线上 ImportError。
   只改前端的话推两个 HTML 即可，不用重启。
3. `dev/_split_s2.py` 可以反复重跑（输入永远是 `kefu_panel_v4.py.pre_s2`），
   但**它是一次性工具** —— 以后谁改了模块，保真度核验就会报错，那时候该更新原件或直接弃用核验脚本。
4. 单测里给面板打桩，用 `patch(name, val)` 而不是 `P.xxx = val`。

**已回灌** `baseline/kefu_ops/`：kefu_panel.py + 6 个模块 + 两个 HTML。
