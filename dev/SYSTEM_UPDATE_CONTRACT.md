# 系统更新按钮 · 两系统统一契约（2026-12-07，2026-12-26 修订）

> 2026-12-26 修订：更新改为**单次点击**（保留操作口令，去掉两步确认弹窗）；版本号严格校验、目标版本只认远端提交里的 `RELEASE_NOTES.md`，确保上游发布新版本（如线上 v5.3、上游 v5.4）时能稳定显示目标版本与提交信息；`/api/update/status` 增加目标版本/提交时间/落后提交数等字段；支持 `?fetch=1` 按需拉取远端，后台每 60 秒检查并显示角标/横幅。
>
> 2027-01-02 v5.8 增补：远端拉取不再依赖持久化的 `http.curloptresolve` 单 IP pin。主通道失败后回退候选池可由 `state/system_update.json` 的 `fetch_fallback_ips` 配置（IPv4 数组或逗号分隔字符串，空=内置 9 个）；按 `fetch_probe_ttl_sec`（默认 1800，<=0 每次刷新）运行时并发探测候选 IP（`git ls-remote`，按耗时排序；`fetch_probe_timeout_sec` 默认 1.8、`fetch_probe_total_sec` 默认 2.5），真实 fetch 成功的 IP 写入 `state/system_update_fetch_ips.json` 优先；每次回退用命令级 `-c http.curloptresolve=github.com:443:<ip>` 显式携带当次 IP（命令级覆盖仓库旧 pin，不读持久化 pin 做决策）。主通道失败/恢复记录到 `state/system_update_channel.json`；`status` 新增 `check_warning`（主通道异常提示，主通道恢复后清空）与 `fetch_channel`（`at/primary_ok/primary_err/fallback_used/fallback_ip/ok`）；更新页显示「拉取通道提示」横幅与通道状态行。
>
> 2027-01-02 v5.7 增补：若 `origin` 配置为代理 URL（如 `https://ghproxy.net/https://github.com/OWNER/REPO.git`），`_fetch_remote` 回退时会自动从 URL 提取直连 `https://github.com/OWNER/REPO(.git)` 再按候选 IP 逐个短超时拉取，并用显式 refspec `+refs/heads/<branch>:refs/remotes/<remote>/<branch>` 更新远端跟踪分支；候选 IP 池扩为 9 个（可用者优先）。主通道（当前 origin 配置）仍优先，仅在其失败后回退。
>
> 2027-01-02 v5.6 修订：① **每个 PR 合入 main 必须发布新的递增版本号**（`dev/RELEASE_NOTES.md` 顶部 `## vX.Y` 标题只写版本号，日期写首条要点；CI `dev/_check_version_bump.py` 强制校验，禁止同版本号多次让店主点更新，多个改动合并为一次发布）；② 远端 `git fetch` 改为多线路短超时回退（单次 4 秒、总预算受限），拉取失败时可用已缓存的远端引用继续并明确记录日志，绝不再让「点更新」卡过前端超时（旧固定 IP 失效曾导致 POST `/api/update/start` 499、任务未创建）；③ 更新页/接口明确显示当前版本、当前提交、目标版本、目标提交，更新成功且 `has_update=false` 后不再提示更新；同版本号有新提交时显式告警「版本号未递增」；④ `start()` 已是目标版本直接返回无需更新，所有失败路径写日志不静默。
>
> 值守台侧已实现（`panel_update.py` + 设置页「系统更新」）。
> cpay 侧由另一窗口实现，**必须按本契约落地**，否则两边的行为、字段、回滚口径会漂移。

---

## 1. 开发与发布流程（强制）

1. 任何开发 / 缺陷修复都建分支提交，**禁止直接推 master**。
2. 通过 PR 合并到 `master`，PR 标题或描述里带 `#<编号>`。
3. 合并后到**对应系统的管理后台**打开「系统更新」，填 PR 编号（或合并提交 SHA）→ 点「更新」。
4. 后端校验通过才部署；**没有合并 PR 的提交一律拒绝部署**。
5. 部署完成后按各自兼容性清单做端到端复验；出现异常点「回滚到上一备份」。

值守台校验链：`git fetch` → 找 merge commit（≥2 个父提交）→ 确认它在 `origin/master` 上 → 工作区干净 → 才允许更新。

---

## 2. 按钮的权限控制与可见范围

| 项 | 值守台实现 | cpay 必须等价实现 |
|---|---|---|
| 入口 | 仅管理后台「设置 → 系统更新」；手机指挥台无入口 | 仅 cpay 管理后台；支付前台/收银台不可见 |
| 登录闸门 | 面板登录 Cookie / API Basic（`_guard`） | cpay 现有 admin 登录会话 |
| 账号白名单 | `state/system_update.json` 的 `allowed_users`；空数组 = 所有已登录管理员 | 同名字段，语义一致 |
| 第二因子 | 操作口令 `ops_gate`（未设置则一律拒绝） | cpay 现有 admin 二次认证 / 操作口令；不能直接复用登录密码 |
| 显式确认 | **单次点击**：点「更新到最新版本」→ 输操作口令 → 立即执行；前端自动携带 `confirm:"更新"` 令牌，后端仍校验该令牌（缺令牌拒绝） | 同样单次点击 + 操作口令；后端保留等价确认令牌校验 |
| 前端隐藏 | `/api/update/status.visible=false` 时隐藏导航；**只是体验，不是安全边界** | 同样由后端返回 `visible`，前端照做 |

> 并发约束：同一系统同时只允许一个更新任务；第二个请求直接拒绝并提示「已有更新任务正在执行」。

---

## 3. 接口契约（路径与字段必须一致）

| 方法 | 路径 | 入参 | 返回 |
|---|---|---|---|
| GET | `/api/update/status[?fetch=1]` | `fetch=1` 时先拉取远端（等锁最多 3 秒 + 5 秒节流；更新进行中跳过） | `status` 对象（见下） |
| GET | `/api/update/log?since=<id>[&fetch=1]` | 增量日志 id；`fetch=1` 同 status | `{items:[log], status:{...}}` |
| POST | `/api/update/start` | `{pr, confirm:"更新", ops_pass}`（`pr` 可留空 = 更新到 main 最新；`confirm` 由前端单次点击自动携带） | `{ok, detail}` |
| POST | `/api/update/rollback` | `{ops_pass}` | `{ok, detail}` |
| POST | `/api/update/ack` | `{}` | `{ok}` |

`status` 字段（旧字段保留）：
`visible, enabled, system, branch, head, dirty, phase, running, action, pr, operator, backup_tag, from_sha, to_sha, started_at, ended_at, last_ok, last_detail, alert`；
2026-12-26 新增：`head_full, head_msg, head_at, latest_full, latest_at, latest_version, latest_notes, behind, ahead, has_update, diverged, version_cmp, check_error, checked_at`。
2027-01-02 v5.8 新增：`check_warning`（主通道最近一次拉取失败时的明确提示文案，主通道恢复正常后为空串；尚无拉取记录时为空串）、`fetch_channel`（最近一次拉取通道记录：`at, primary_ok, primary_err, fallback_used, fallback_ip, ok`；尚无记录为 `null`）。主通道失败但备用线路成功时 `check_error` 仍为空（拉取成功），由 `check_warning` 明确提示主通道/代理异常；全部失败时两者都有。

版本与「有更新」判定口径（两系统一致）：
- **必须能发现上游新版本**：旧实现只读本地缓存的 `origin/<branch>` 且 status/log 不 fetch，也没有后台轮询，上游发布 v5.4 后会一直看不到或时有时无。现在进入更新页、点「立即检查」或后台每 60 秒轮询都会带 `?fetch=1` 按需 `git fetch`（等锁最多 3 秒、5 秒节流、更新中跳过；失败写入 `check_error` 不静默）；线上 v5.3、上游有 v5.4 时，页面稳定显示 v5.4 目标版本 + 最新提交短哈希 + 提交说明 + 提交时间，并亮侧栏角标与全局横幅。
- **版本号只来自仓库文件**：当前版本读本地 `RELEASE_NOTES.md` 顶部 `## ` 标题（读不到回退 `HEAD` 提交内文件）；目标版本只读远端分支对应提交里的 `RELEASE_NOTES.md`。标题必须严格匹配 `^v?\d+(\.\d+)*$`，否则视为「未标注版本」，不拿任意标题当版本号。
- 版本比较按数字段（`v5.10 > v5.9`，`v5.3 == 5.3.0`），仅用于展示提示；`version_cmp` 为 `-1/0/1` 或 `null`。
- `has_update` 按提交图判定：`behind > 0 且 ahead == 0`（本地严格落后远端）；本地领先或同提交不提示，分叉（`behind>0 且 ahead>0`）置 `diverged=true` 并提示人工处理。
- `latest_version` 与 `version` 相同但 `has_update=true`（同版本号有新提交）时，页面标注「同版本号，有新提交」。
- API 响应统一 `Cache-Control: no-store`，避免浏览器缓存旧版本号。

`log` 行字段：`id, at, step, level(info/warn/err), text`（文本必须脱敏，禁止口令/token/卡密）。

阶段 `phase` 取值（两边一致）：
`idle → precheck → backup → pull → verify → restart → health → success`
失败分支：`failed`（无备份/回滚失败）或 `rolled_back`（失败但已自动回滚）。

---

## 4. 执行状态反馈与日志展示

- 真更新跑**独立 worker 进程**：会重启本系统服务，若放在 Web 进程线程里，重启后状态就丢。
- 值守台 worker 通过 `systemd-run` 启动独立 transient unit（`kefu-update-<jid>.service`，`--collect`），与 `kefu-panel.service` 不在同一 cgroup，重启面板不会连带终止 worker；stdout/stderr 追加到 `state/system_update_worker.err`。仅本地/非 systemd 测试可显式设置 `KEFU_UPDATE_WORKER_MODE=direct`，线上缺 `systemd-run` 时直接报错，绝不回退到旧启动方式。
- 兼容旧 worker 首次更新：若旧 worker 在重启 `kefu-panel` 时被 systemd 终止，新面板 `status()` 发现 `running=true` 但 PID 不存在时，仅在 `phase in (restart, health)`、当前 HEAD 已匹配 `to_sha`、health_url 正常且配置服务 active 时，自动写 `phase=success` 并记 health 日志；重启后 `RECOVER_GRACE_SEC=90` 秒宽限期内不写 failed，等其它服务起来后再确认。
- 前端在更新页每 **2 秒**轮询 `/api/update/log?since=`，用 `id` 增量追加；SSE 收到 `kind=update` 事件时立即刷新一次。轮询是状态真相，SSE 只是提醒。
- 进入更新页 / 点「立即检查」时带 `fetch=1` 拉一次远端；登录后每 **60 秒**后台检查一次（`/api/update/status?fetch=1`），有新版时亮侧栏「系统更新」角标（目标版本号）与页面顶部全局横幅，无新版时两者都不显示。
- UI 五块：① 状态横幅（有拉取通道提示 / 有新版本 / 更新中 / 成功 / 失败 / 回滚 / 告警；`check_warning` 非空时显示「拉取通道提示」横幅，主通道恢复后自动消失）② 「当前版本与服务」：当前版本、发布时间（HEAD 提交时间）、当前提交（短哈希 + 说明）、代码状态、备份点、最近一次 + 各服务运行状态（读 `/api/overview` 的 `health.services`）③ 「检查更新」：当前版本 → 目标版本、最新提交（短哈希 + 说明）、提交时间、检查结果（已是最新 / 有新版本（落后 N 个提交）/ 分叉 / 检查失败）、上次检查时间与错误、拉取通道（主通道正常 / 主通道异常已切备用线路 + IP / 主通道与备用线路均失败 + 提示文案）④ 升级说明（当前版本 + 目标版本）⑤ 实时日志窗（自动滚到底）。
- 更新按钮单次点击即执行（操作口令弹窗验证后直接请求 `/api/update/start`），执行中展示六步步骤条与进度，失败/回滚横幅与告警保留；「回滚到上一备份」仍保留确认弹窗。
- 侧栏左下角服务状态必须有终态：`/api/overview` 成功 → 「全部服务正常」或「N 个服务异常」；请求失败/超时（前端 12 秒 `AbortController` 超时）→ 「状态检查失败」；不得永远停在「检查中…」。
- 日志落盘 `state/system_update.log`（JSONL，保留最近 500 条，权限 600）；worker 崩溃输出落 `state/system_update_worker.err`。
- 操作回执同时写各自现有的审计链路（值守台 `sse_publish("op")`；cpay 用 `audit_log()`），记录 `update_start / update_rollback / update_alert` + 操作人 + PR。

---

## 5. 失败回滚与告警

1. 更新前打备份点：值守台 `git tag bak_upd_<时间戳> <当前HEAD>`；cpay 用等价的版本快照/备份目录，名字同前缀。
2. 任一步失败（fetch / merge / 语法自检 / 重启 / 健康检查）→ 自动回到备份点并重启 → 再健康检查。
3. 回滚成功：`phase=rolled_back`，页面黄条提示「已自动回滚」，备份点可见。
4. 回滚也失败或没有备份点：`phase=failed`，写 `state/system_update_alert.json`，页面红条 + 可选 webhook 告警，需人工点「我已知晓」清除。
5. 页面常驻「回滚到上一备份」按钮，走同样的口令 + 确认 + worker + 日志链路。

告警 payload（webhook）只含 `at / system / detail / phase`，**不得包含密钥、卡密、客户数据**。

---

## 6. 值守台配置模板

`state/system_update.json`（首次部署自动创建，后续不覆盖）：

```json
{
  "enabled": true,
  "system": "kefu_panel",
  "repo_dir": "/root/kefu_ops",
  "branch": "master",
  "remote": "origin",
  "services": [
    "kefu-panel.service",
    "kefu-ai.service",
    "kefu-watch.service",
    "kefu-clawbot.service",
    "kefu-mobile.service"
  ],
  "health_url": "http://127.0.0.1:8899/api/session",
  "allowed_users": [],
  "alert_webhook": "",
  "health_wait_sec": 60,
  "fetch_fallback_ips": [],
  "fetch_probe_ttl_sec": 1800,
  "fetch_probe_timeout_sec": 1.8,
  "fetch_probe_total_sec": 2.5
}
```

v5.8 拉取通道可选项（均为可选，不写即用默认值，改后下一轮拉取热生效，无需重启）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `fetch_fallback_ips` | `[]`（内置 9 个） | GitHub 回退候选 IPv4 池，JSON 数组或逗号/空格分隔字符串；非法项忽略，无合法项回退内置池。仅在主通道失败后使用，主通道仍走 `origin` 配置 |
| `fetch_probe_ttl_sec` | `1800` | 动态探测结果缓存秒数；`<=0` 表示每次回退都实时探测刷新；候选池/仓库 direct 地址变化时旧缓存自动失效 |
| `fetch_probe_timeout_sec` | `1.8` | 单个候选 IP 的 `git ls-remote` 探测超时（秒，范围 0.5–4）；探测只用于排序，真正拉取仍逐个 `git fetch`（单次 4 秒、受总预算限制） |
| `fetch_probe_total_sec` | `2.5` | 整轮并发探测最长等待（秒，范围 1–5） |

拉取通道状态文件（自动生成，只读排障用，不需要手工维护）：
- `state/system_update_fetch_ips.json`：最近探测/真实回退成功的可用 IP 排序（`at, direct, ok:[{ip,ms}], probed`）。
- `state/system_update_channel.json`：最近一次拉取的主通道/备用线路状态（`at, ts, primary_ok, primary_err, fallback_used, fallback_ip, ok, budget`）；仅记录状态，不包含 URL 凭据或密钥。

前置条件：服务器 `/root/kefu_ops` 必须是 Git 工作副本且配置了 `origin` 远端；有未提交改动时更新会被拒绝。服务器 `.git/config` 里遗留的 `http.curloptresolve` 单 IP pin 不再被更新引擎依赖：回退每次用命令级 `-c` 显式携带运行时探测的 IP（覆盖仓库 pin），即使旧 pin 失效也能完成回退拉取。

---

## 7. cpay 侧实现清单（另一窗口照做）

- [ ] 后台菜单加「系统更新」，只对该系统 admin 可见；前台/收银台无入口。
- [ ] 后端实现上表 5 个接口，字段名与 `phase` 取值完全一致。
- [ ] 操作口令 + 单次点击（自动携带确认令牌，后端校验）+ PR 校验（merge commit / 已在远端分支）。
- [ ] 独立 worker 进程；步骤条、状态横幅、实时日志窗、当前版本与服务 / 检查更新 / 升级说明与值守台同结构；版本号严格校验、目标版本只认远端提交文件。
- [ ] 备份点 `bak_upd_<时间戳>`；失败自动回滚；回滚失败写 alert + webhook。
- [ ] 用 cpay 自己的 `audit_log()` 留痕；日志脱敏。
- [ ] 上线后两边各跑一次「正常 PR 更新」+「坏提交自动回滚」演练。
