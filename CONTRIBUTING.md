# 贡献指南

感谢参与 AI 客服值守台建设。这是一个**正在运行的生产系统**，涉及真实客户与资金，因此所有改动都必须可追溯、可审查、可回滚。

## 铁律

1. **禁止直接推送 `main`**。所有开发、修复、文档改动都通过 Pull Request 提交。
2. 合并后**必须**到对应系统管理后台点「更新」完成部署（见 `dev/SYSTEM_UPDATE_CONTRACT.md`）。
3. 绝不提交密钥、口令、客户数据、订单号、卡密、数据库快照或生产截图。
4. 资金与对外动作默认保守：新增自动执行能力必须先有人工确认与审计留痕。

## 分支命名

| 类型 | 格式 | 示例 |
|---|---|---|
| 新功能 | `feature/<简短描述>` | `feature/order-fact-card` |
| 缺陷修复 | `fix/<issue号>-<简短描述>` | `fix/128-hanging-filter` |
| 紧急修复 | `hotfix/<简短描述>` | `hotfix/js-syntax` |
| 文档 | `docs/<简短描述>` | `docs/update-contract` |
| 重构 | `refactor/<简短描述>` | `refactor/panel-shared` |
| 杂项/依赖 | `chore/<简短描述>` | `chore/ci-node` |

- 仅使用小写字母、数字与连字符；不写中文分支名。
- 一个分支只做一件事，分支从最新 `main` 切出。

## 提交规范

采用 Conventional Commits：

```
<type>(<scope>): <subject>

<body（可选）>

<footer（可选）>
```

- `type`：`feat` / `fix` / `docs` / `refactor` / `test` / `chore` / `perf`
- `scope`：`panel` / `mobile` / `ai` / `aftersale` / `update` / `docs` 等
- `subject`：不超过 72 字符，动词开头，不加句号
- 涉及缺陷修复的 footer 写 `Fixes #123` 或 `Closes #123`
- 不写无意义提交信息（如 `update`、`fix again`）

示例：

```
fix(aftersale): 修复批量解密时局部变量遮蔽函数

循环变量 _order 遮蔽同名函数，导致售后输出「（无激活码）」。
改为 _ord，并补充现网 AST 遮蔽断言与端到端检查。

Fixes #124
```

## 本地检查（提 PR 前必跑）

```bash
python dev/_build_v5.py
cd dev && python _check_syntax.py _page_v5.html && cd ..
python -m py_compile dev/kefu_panel_v5.py dev/panel_update.py
python dev/_test_panel_update.py
```

- 改 `dev/_page_v5.html` 后**必须**重新构建，并跑 `_regen_panel_check.py`。
- 前端 JS 语法错误会让整站按钮失效，语法检查不过禁止提交。
- 测试若要连生产数据，只允许只读；任何写操作先在测试环境验证。

## Pull Request 流程

1. 从 `main` 切分支，开发并本地检查通过。
2. 推送分支，开 PR 到 `main`，套用 PR 模板，写清改动、影响面、回滚方式。
3. CI 自动跑：Python 语法、前端语法、更新引擎自测。CI 不过不合并。
4. 至少 1 名审查者批准；所有对话解决后才可合并。
5. 推荐 **Squash and merge**，保持 `main` 历史线性、每个 PR 一个提交。
6. 合并后在管理后台点「更新」部署；观察更新页日志与健康检查，必要时点「回滚到上一备份」。

## 审查重点

审查者需确认：

- **安全**：无密钥/客户数据泄露；资金与对外动作有口令 + 显式确认 + 审计
- **并发**：state JSON 的 read-modify-write 是否加锁；缓存写后是否失效
- **兼容**：商城表结构/状态枚举变化是否影响口径；前端热读文件是否同步
- **可回滚**：改动是否可通过备份点恢复；数据库变更是否有向后兼容路径
- **一致性**：涉及两系统（值守台/cpay）的行为时，字段与阶段是否按统一契约
- **测试**：是否补充了回归测试；自测是否覆盖真实数据形态而非仅“命令没报错”

## Issue 规范

- Bug 用 Bug 报告模板：环境、复现步骤、期望/实际、日志片段（脱敏）。
- 需求用功能请求模板：解决的问题、 Proposed 方案、替代方案、影响面。
- 安全问题请**不要**公开 Issue，直接联系仓库维护者。

## 行为准则

尊重、具体、就事论事。反馈 UI 问题时尽量附截图并圈出位置；反馈线上故障时优先给出时间点和脱敏日志。
