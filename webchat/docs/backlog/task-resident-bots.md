# 常驻 Bot（persona + 现场 + 持续学习 + 脚本目录 + 审批 + 测试）

> 状态：已实现（后端 + API + UI 已接通，测试通过）。
> 目标：在「Agent（一次性任务执行器）」之外，提供一种**常驻人设助手**——有 persona、
> 跨会话保留现场（工作记忆）、持续学习（记忆归属到 bot），且**脚本从服务器专有目录选择、批准后才能执行**。

## 1. 与现有概念的边界

| 概念 | 定位 | 持久身份 | 执行脚本 |
|---|---|---|---|
| Agent / Skill | 一次性任务执行器（导入 Markdown + 脚本） | 无 persona | 即时 |
| Bot | 常驻人设助手 | persona + state | 需审批 + 脚本目录 |

## 2. 数据模型

### `bots` 表（`webchat/db.py`）
- `name / description / persona / greeting` — 命名 + 人设（persona 注入 system prompt）
- `scope ∈ {personal, department, org}` + `scope_id` + `owner_id` — 归属
- `state_json` — **现场**：跨会话工作记忆，每轮对话后由 LLM 轻量更新
- `script_path` — 脚本目录里的相对路径（空 = 纯对话）
- `runtime / timeout` — 执行参数
- `status ∈ {active, pending, rejected}` — persona 审批（个人即 active；部门/公司 pending）
- `script_status ∈ {none, pending, approved, rejected}` — 脚本审批

### 脚本目录（`webchat/bot_scripts.py`）
- 根路径由 **admin 在运行时设置**（存 `app_settings` 表，key=`bot_scripts_dir`），
  启动环境变量 `WEBCHAT_BOT_SCRIPTS_DIR` 只是默认值。
- 本机测试：指向本地目录（可写，页面可上传脚本）。
- 生产：指向**受控 repo** 的 checkout 路径；目录含 `.git` 时判为只读，
  **禁止页面上传**，脚本只能经 repo 提交后同步。

```
<root>/personal/<user_id>/     个人脚本：只有本人可见
<root>/department/<dept>/      部门脚本：本部门成员可见
<root>/org/                    公司脚本：所有人可见（上传仅 admin）
```
一个脚本 = 单个文件（`.py/.sh/.js/.mjs`）。bot 只存 `script_path`，执行时从磁盘读内容，
**脚本内容不进数据库**。

## 3. 审批规则（对齐 connector + 共享记忆两套既有模式）

| 对象 | 个人 | 部门 | 全公司 |
|---|---|---|---|
| persona | 即 active | manager(本部门)/admin 批 | admin 批 |
| 脚本 | 自己批（同 connector） | manager(本部门)/admin 批 | admin 批 |

脚本 `script_status != approved` 时，Agent 模式自动回退为 persona 纯对话，不执行脚本。

## 4. 运行时接线

- **persona 注入**：`MessageIn.bot_id` → `AgentRunner.run(persona=…)` →
  `kb.answer(persona=…)`（`kb/answer.py` 的 `_system_prompt` 把 persona 叠加在证据 prompt 之上）
  与 `_general_answer`。
- **现场**：`bots.state_json` 读入 `_persona_prompt`；每轮结束 `refresh_bot_state`（main.py）
  用 LLM 产出新状态 JSON，`BotStore.set_state` 写回。
- **持续学习**：`memory_store.extract_and_remember(agent_id=bot_id)` 与
  `ContextAssembler.assemble(agent_id=bot_id)` —— 记忆按 bot 归属，只注入该 bot 的记忆。
- **脚本执行**：脚本批准后，从目录读内容构造成 `ImportedAgent`（kind="bot"）走既有
  `_run_imported` 路径，复用沙箱 / 超时 / 轨迹。

## 5. API

```
GET    /api/bots                       列出当前用户可见的 bot
POST   /api/bots                       创建（name/persona/scope/script_path/…）
GET    /api/bots/{id}
PATCH  /api/bots/{id}                  更新（脚本变更重置 script_status=pending）
DELETE /api/bots/{id}
POST   /api/bots/{id}/approve|reject   批准/拒绝 persona
POST   /api/bots/{id}/scripts/approve|reject  批准/拒绝脚本

GET    /api/bot-scripts                列出可见脚本（个人只看自己的，部门/公司分别可见）
POST   /api/bot-scripts                上传脚本到目录（org 仅 admin；只读 repo 时 403）
DELETE /api/bot-scripts/{path}         删除脚本
POST   /api/bot-scripts/test           测试脚本（沙箱运行，返回 stdout/stderr/exit_code）

GET    /api/admin/bot-scripts-dir      （admin）查看当前脚本目录 + 是否只读
PATCH  /api/admin/bot-scripts-dir      （admin）设置脚本目录（本地测试 / 受控 repo）
```

聊天：`POST /api/conversations/{id}/messages` 增加 `bot_id` 字段。

## 6. UI

- 输入框新增 **Bot 选择器**（`#bot-picker` / `#bot-menu`），Chat / Agent 两种模式都可用；
- 账号菜单新增 **Bot** → `openBotManager()`：列表（状态徽标 + 批准/批准脚本/删除）+
  新建表单（名称/人设/归属/开场白 + **脚本下拉选择 + 上传 + 测试**）。

## 7. 测试

- `webchat/tests/test_bots.py`：BotStore（9 项）
- `webchat/tests/test_bot_scripts.py`：脚本目录（10 项：可见性、路径穿越、扩展名、上传/删除、runtime）
