# 系统更新按钮 · 两系统统一契约（2026-12-07）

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
| 显式确认 | 弹窗警告 + 手输「更新」二字 | 同样两步，文案可本地化但必须手输确认 |
| 前端隐藏 | `/api/update/status.visible=false` 时隐藏导航；**只是体验，不是安全边界** | 同样由后端返回 `visible`，前端照做 |

> 并发约束：同一系统同时只允许一个更新任务；第二个请求直接拒绝并提示「已有更新任务正在执行」。

---

## 3. 接口契约（路径与字段必须一致）

| 方法 | 路径 | 入参 | 返回 |
|---|---|---|---|
| GET | `/api/update/status` | — | `status` 对象（见下） |
| GET | `/api/update/log?since=<id>` | 增量日志 id | `{items:[log], status:{...}}` |
| POST | `/api/update/start` | `{pr, confirm:"更新", ops_pass}` | `{ok, detail}` |
| POST | `/api/update/rollback` | `{ops_pass}` | `{ok, detail}` |
| POST | `/api/update/ack` | `{}` | `{ok}` |

`status` 字段：`visible, enabled, system, branch, head, dirty, phase, running, action, pr, operator, backup_tag, from_sha, to_sha, started_at, ended_at, last_ok, last_detail, alert`。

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
- UI 固定四块：① 状态横幅（当前阶段/成功/失败/告警）② 六步步骤条 ③ 版本与备份信息 ④ 实时日志窗（自动滚到底）。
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
  "health_wait_sec": 60
}
```

前置条件：服务器 `/root/kefu_ops` 必须是 Git 工作副本且配置了 `origin` 远端；有未提交改动时更新会被拒绝。

---

## 7. cpay 侧实现清单（另一窗口照做）

- [ ] 后台菜单加「系统更新」，只对该系统 admin 可见；前台/收银台无入口。
- [ ] 后端实现上表 5 个接口，字段名与 `phase` 取值完全一致。
- [ ] 第二因子 + 手输「更新」+ PR 校验（merge commit / 已在远端分支）。
- [ ] 独立 worker 进程；步骤条、状态横幅、实时日志窗与值守台同结构。
- [ ] 备份点 `bak_upd_<时间戳>`；失败自动回滚；回滚失败写 alert + webhook。
- [ ] 用 cpay 自己的 `audit_log()` 留痕；日志脱敏。
- [ ] 上线后两边各跑一次「正常 PR 更新」+「坏提交自动回滚」演练。
