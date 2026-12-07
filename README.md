# AI 客服值守台（Kefu AI Duty Panel）

> 电商客服 AI 自动值守 + 人工接管工作台。生产系统源码与协作入口。
> **所有改动必须走 Pull Request；合并后到管理后台点「更新」完成部署。**

## 它能做什么

- AI 自动回复客户消息，异常/敏感场景转人工，支持急停与接管自动判断
- 处理台：待办、工单、会话、投诉工单统一收件箱，销账/发送/确认闭环
- 售后辅助：订单事实卡、退款预检、换货四护栏、卡密明文回填、悬空款核对
- 数据看板：实时交易、全国用户分布、AI 分析报告
- 管理后台：账号安全、操作口令、模型接口、微信机器人、**系统更新**
- 手机指挥台：与 PC 共用账号和后端模块

## 技术栈

| 层 | 实现 |
|---|---|
| 后端 | Python 3 标准库 `http.server`（`ThreadingHTTPServer`），无 Web 框架 |
| 前端 | 原生 HTML/CSS/JS 单文件，mtime 热读；无构建时前端框架 |
| 数据 | MySQL 直连（`mysql` CLI）+ 本地 JSON 状态；Redis 仅用于在线状态 |
| AI | DeepSeek / 智谱 / 火山方舟多模型可切换 |
| 部署 | systemd + nginx 反代；后台「系统更新」按 PR 拉取部署 |
| 测试 | `_test_*.py` 单元/端到端自测 + `_check_syntax.py` 前端语法检查 |

## 目录结构

```
.
├── README.md                 本文件
├── CONTRIBUTING.md           贡献指南：分支命名、提交规范、PR 与审查流程
├── LICENSE                   MIT 许可证
├── .github/
│   ├── ISSUE_TEMPLATE/       Bug / 需求 / 配置模板
│   ├── PULL_REQUEST_TEMPLATE.md
│   ├── CODEOWNERS
│   └── workflows/ci.yml      Python 语法 + 前端语法 + 更新引擎自测
└── dev/
    ├── kefu_panel_v4.py      面板后端源（改后端改这里）
    ├── kefu_panel_v5.py      构建产物（直接部署）
    ├── _page_v5.html         面板前端源（改 UI 改这里）
    ├── panel_page.html       前端产物（mtime 热读）
    ├── _build_v5.py          构建器：v4 + 页面 + 登录页 → v5
    ├── panel_*.py            业务模块（数据/商城/售后/配置/权限/共享）
    ├── kefu_*.py             AI 引擎、消息监听、动作白名单、手机端
    ├── panel_update.py       后台「系统更新」引擎（PR 校验/备份/回滚/告警）
    ├── _deploy/              线上 AI 模块副本与部署源
    ├── static/               设计 token CSS
    ├── mobile/               手机指挥台前端
    └── _test_*.py            自测脚本
```

详细交接信息见 `dev/SYSTEM_UPDATE_CONTRACT.md`（更新流程与两系统统一契约）。

## 本地开发

```bash
# 1) 构建（从仓库根目录跑）
python dev/_build_v5.py

# 2) 语法自检（前端 JS/CSS 必须过）
cd dev && python _check_syntax.py _page_v5.html && cd ..

# 3) 后端语法 + 更新引擎自测
python -m py_compile dev/kefu_panel_v5.py dev/panel_update.py
python dev/_test_panel_update.py

# 4) 启动（需先准备 state/ 配置与数据库连通性）
python dev/kefu_panel_v5.py
```

要求：Python 3.10+；前端语法检查需要 Node.js（可用 `NODE_BIN` 指定路径）；运行需要 MySQL 客户端与可用的商城数据库。

## 配置与密钥（绝不入库）

以下文件在服务器 `state/` 下，已在 `.gitignore` 中排除：

- `panel_auth.json` 登录账号密码
- `ops_pass.json` 操作口令（加盐摘要，资金/部署动作的第二因子）
- `mall_admin.json` 商城接口签名凭据
- `system_update.json` 更新开关、账号白名单、服务与告警配置

> 未设置操作口令时，补单、换货、系统更新等动作会被一律拒绝，这是设计如此。

## 发布流程

1. 从 `main` 建分支开发，提交 PR（见 `CONTRIBUTING.md`）。
2. PR 通过 CI 与至少 1 人审查后合并到 `main`；`main` 受分支保护，禁止直推与强推。
3. 合并后进入管理后台 **设置 → 系统更新**，填写已合并 PR 编号，输入操作口令并手输「更新」。
4. 后端校验 merge commit、打备份点、拉代码、语法自检、重启、健康检查；失败自动回滚并告警。
5. 更新页可实时查看阶段与日志，也可手动回滚到上一备份点。

`main` 的分支保护规则：禁止直接推送、禁止强推/删除、合并前需 1 条批准审查、需解决对话、需 CI 通过。

## 社区贡献

欢迎提 Issue 与 PR。请先阅读 `CONTRIBUTING.md`，并使用仓库提供的 Issue / PR 模板。
请勿在 Issue、PR、日志或测试中粘贴真实客户数据、订单号、卡密、口令或 token。

## 许可证

[MIT](LICENSE) © 2026 SuiDiFi / AI 客服值守台贡献者
