# 任务：工作流 Bot——业务工作流引擎（DSL + 挂起恢复 + 多 bot 协作）

> 状态：规格（待实现）。
> 定位：把常驻 bot（task-resident-bots.md，已实现）从「被点名才动」升级为**业务工作流执行者**
> ——报销、整理资料、财务对账这类有审批、有挂起、有幂等要求的流程；支持多 bot 协作与对话自定义。
> 前置：task-resident-bots.md（bot / persona / scope 审批 / 脚本目录已就位）；
> task-planning.md（Planner DAG 是本任务的前置设计，边界见 §9.1）。
> P10：本文参考实现的 stars / 版本 / 发布日期均为 **2027-01-01 用 GitHub API 与 npm registry
> 实拉**（§7.3 评审表），并与 docs/research/2027-01-01-pi-workflow-packages-review.md 互引。

## 1. 背景与目标

常驻 bot 现状（webchat/bots.py）：persona 注入 + 跨会话现场 + 脚本审批，但仍是
**被动应答**——每轮对话独立，没有跨轮挂起、没有审批卡点、没有"这个流程跑到第几步"的概念。
报销 / 整理资料 / 财务对账这类业务流程的共性是：

- 流程**长于一次对话**：中途等人审、等附件、等口述补槽位，可能挂起数小时到数天；
- 步骤**必须可审计**：谁在哪个节点批了什么、金额怎么算出来的，事后要能回放；
- 副作用**必须幂等**：重复提交报销 = 重复打款，进程崩溃后重跑不能重放副作用；
- 金额等**确定性计算绝不交给 LLM**（P2）。

目标：一个自研的业务工作流引擎——JSON DSL 定义流程，实例挂起 / 恢复走 journal 前缀重放
（P9），状态流转 append-only（P5），节点类型经 Capability 注册开放扩展（P6），全程成本护栏
（P8），参考实现先查生态再定形（P10，见 §7.3 评审表）。

## 2. 数据模型（webchat/db.py 惰性建表，pg_migrate.py 同步）

### `workflow_definitions`（版本化 JSON DSL）

- `id` / `name` / `description` / `scope ∈ {personal, department, org}` + `scope_id` + `owner_id`
  ——可见性与审批分级复用 bots 的既有模式
- `version`（int，单调递增）+ `dsl_json`（该版本的完整 DSL，见 §3）
- `status ∈ {draft, approved, promoted}`（+`rejected` 终态）——生命周期状态机见 §4.2
- `eval_scenarios`（JSON）：**每个新工作流必须自带 eval 场景**（对齐 selfiter eval-gate 门禁，
  task-selfiter-eval-gate.md）：dry-run 输入 → 期望节点路径 / 产物断言
- `approved_by / approved_at / promoted_by / promoted_at`——跃迁审计冗余列（主记录在 events）
- **git 化可选**：DSL 存 DB 为真相源；提供导出命令把 approved/promoted 版本导成
  `*.workflow.json` 入受控 repo（同 bot_scripts 的生产模式：repo 只读、页面上传禁用）。
  第一版只做 DB + 导出，不做从 git 反向加载。

### `workflow_instances`（业务执行实例）

- `id` / `definition_id` / `definition_version`——**版本钉住：运行中实例永远用创建时的版本**
  （新版本只影响新实例；旧实例跑完为止。这是 P9 幂等的一部分：恢复重放不能换输入）
- `status ∈ {running, suspended, completed, failed, cancelled}`
- `current_node_id` + `node_states`（JSON：各节点 pending/running/done/failed）
- `suspend_reason ∈ {approval_pending, form_slot_pending, budget_exhausted, bot_wait,
  error_backoff, suspend_timeout_escalated}`——挂起原因显式化，恢复与升级都依赖它
- `budget_json`（实例级预算，P8）+ `usage`（累计记账：LLM 次数 / token / 每步花费，
  借鉴 quintinshaw per-agent usage 记账，评审三节 #4）
- `idempotency_key`（**业务幂等键，UNIQUE**——见 §8 阶段二：报销的重复提交必须命中同一实例）
- `created_by` / `conversation_id`（进度回帖的目标会话，复用 selfiter 回帖模式）
- `created_at / started_at / completed_at`

### `workflow_events`（P5：append-only 状态流转真相层）

- `id / instance_id / seq`（实例内单调序号）/ `ts / actor`（user / bot / system）
- `event_type`：`instance_started / node_started / node_output / node_failed /
  approval_requested / approval_decided / slot_filled / definition_transition /
  budget_exhausted / suspend_timeout_escalated / instance_cancelled / undo_applied …`
- `payload`（JSON，含输入摘要）——**只追加不更新，删除只做 tombstone**；回放与审计都读这张表
- definition 级跃迁（draft→approved→promoted）也写这里：谁 / 何时 / 从什么状态 / 基于哪个
  diff（payload 带 `from_status / to_status / dsl_version / diff 摘要`）

### `workflow_journal`（实例级 journal：借鉴 tintinweb 前缀重放，评审报告三节 #1）

- 每条：`instance_id / position`（调度步序号）/ `node_id / input_hash / output / status`
- **双键**：`position + input_hash`。`input_hash` = 决定该步的全量输入（上游产物 +
  节点参数 + 槽位值 + DSL 版本）规范化序列化后的 SHA-256
- 重放语义（照抄 tintinweb，四条硬规则）：
  1. 恢复 = 按序重放 journal 前缀，**遇第一个 input_hash 不匹配即停**，其后全部真实执行
     （乱序复用 = 复用不同上游条件下的结果——禁止）；
  2. **失败步永不重放为成功**：journal 里 status=failed 的条目保持失败语义——
     恢复一个死在第 5 步的运行就是为了重跑第 5 步；
  3. 恢复运行中的节点不命中缓存（粗但正确，避免跨运行 id 悬空）；
  4. LLM 调用不需要确定性——journal 本身就是确定性边界（记录「输入→产物」映射）。
- 与 Temporal 事件溯源的差异（一句话）：Temporal 重放代码执行历史，我们重放
  「步输入→步产物」记录；引擎不要求 DSL 执行是纯函数，业务语义边界即 journal 边界。

## 3. DSL 节点类型（`webchat/workflow.py`，引擎内置模块）

```json
{
  "name": "expense-reimburse",
  "version": 3,
  "budget": {"max_llm_calls": 40, "max_total_tokens": 200000},
  "idempotency_key": "expense:{user_id}:{period}:{amount_hash}",
  "nodes": [
    {"id": "collect", "type": "form_slot", "schema": {"invoice_no": "string", "category": "enum", "amount": "decimal(2)"}},
    {"id": "parse",  "type": "tool_step", "tool": "attachments_extract"},
    {"id": "check",  "type": "llm_step", "prompt": "对照口述与抽取字段，差异列表化", "cite": true},
    {"id": "total",  "type": "transform", "expr": "sum(parse.amount) * (1 - rate)"},
    {"id": "route",  "type": "condition", "branches": [{"when": "total < 500", "to": "mgr_gate"}]},
    {"id": "mgr_gate", "type": "approval_gate", "approvers": "manager(scope)"},
    {"id": "finance", "type": "bot_step", "bot": "finance-assistant", "capability": "erp.payment"},
    {"id": "submit", "type": "tool_step", "tool": "erp_submit_payment", "irreversible": true}
  ],
  "edges": [{"from": "collect", "to": "parse"}, {"from": "parse", "to": "check"}]
}
```

八种节点类型（每种一个 handler，见下）：

| 类型 | 语义 | 关键约束 |
|---|---|---|
| `llm_step` | LLM 调用（prompt 模板 + 输入映射 + 期望输出 schema） | 走既有引擎（kb.answer / mini），引用对齐 `[n]` 格式（P2）；usage 计入实例预算 |
| `tool_step` | 平台工具调用（webchat/tools.py 的 ToolRegistry） | 工具白名单随 definition 审批一起冻结进版本 |
| `script_step` | 沙箱脚本 | 走既有 webchat/sandbox 路径（同 bot 脚本），不新开执行面 |
| `transform` | **确定性计算** | 受限表达式解释器：Decimal 运算白名单 + sum/min/max/round，**禁 eval**；金额绝不 LLM 算（P2） |
| `form_slot` | schema 化槽位收集 | JSON Schema 定义槽位；缺槽位 → 挂起 `form_slot_pending`，对话补齐后恢复 |
| `approval_gate` | 人审卡点 | 挂起 `approval_pending`；审批人由 scope 分级解析（manager(scope) / admin）；决定写 events |
| `condition` | 声明式分支 | 表达式同 transform 白名单（无副作用），分支指向已声明节点 |
| `bot_step` | 多 bot 执行 | 见 §5；以该 bot 自身 scope/RBAC 执行，产物带 provenance |

**handler 注册进 PluginHost Capability 体系（P6）**：每种节点一个
`Capability(kind="workflow_node", name="form_slot", handler=…)`，经
`webchat/runtime/plugins.py` 的 register_capability 注册（同 hooks/tools 的既有形状）。
新增节点类型 = 新注册一个 capability，引擎只面向 `kind="workflow_node"` 协议编程。

**节点级 retry（Item 23，L4 feedback 欠层）**：节点可选携带
`"retry": {"max_attempts": 1-3, "backoff_seconds": 0-30}`——两个上限是定义级硬顶
（P8 预算面，无配置开关）；退避为进程内 sleep。**缺省 = 不重试，既有 workflow 零感知**。
约束：① 只适用于可逆节点——`irreversible: true` 节点声明 retry 在定义级拒绝
（P2 显式失败；不可逆步骤的人工重试走 `resume(type='retry', force_side_effect=true)`）；
② journal 语义零改动：每次尝试写 journal `failed` 条目（append-only，前缀重放透明
跳过），成功条目同哈希紧随其后；③ 重试留审计痕迹：`node_started(attempt)` /
`node_retry_scheduled`（attempt/max_attempts/error）/ `node_retry_exhausted`
（最终失败）事件；④ 挂起路径（审批/补槽/预算/bot_wait）不是失败，retry 不介入；
⑤ retry 入 params 后该节点 input_hash 变化——同一定义内自洽，跨恢复复用按同一
哈希命中（测试覆盖）。

**节点级委托 handoff（Item 28，阶段三，已落地）**：节点可选类型
`{"id": "delegate", "type": "handoff", "bot": "<bot id 或名称>"}`——控制标记节点：
本节点完成即把**后续节点段**（有效图下游闭包：声明边 + condition 分支边）的
**执行身份**移交给被委托 bot 接手。区别于 bot_step 的单步派发：bot_step 是一跳
任务、控制权从未离开引擎；handoff 是段级移交，但控制权同样仍在引擎（P1 可信核）——
bot 不能驱动引擎，移交的是 persona/记忆/KB/分账归属：

- **dark launch 双门禁默认关**（沿阶段一模式）：`settings.workflow_handoff_enabled`
  AND `kb.config workflow.handoff_enabled`；缺省 = 无 handoff 节点，既有 workflow
  零行为变化（`_delegated_segment` 空集）。门禁守定义面（create/new_version）与
  新建实例；运行中实例钉住版本不受翻转影响；
- **一跳为限（定义级结构保证）**：一个定义最多一个 handoff 节点；被委托段不得含
  `bot_step`（被委托 bot 不得再转发：防预算传染与责任链模糊，spec §5.2）；
  handoff 不支持 `irreversible`（控制标记节点无副作用，写前哨兵/force 语义不适用）；
- **归属与 bot_step 同源不串**：段内 `llm_step` 改走被委托 bot 的完整执行面
  （`kernel.run`：`bot:` 前缀 user、persona 注入、按 bot 自身可见性解析 KB、
  不写 bot 跨会话现场）；scope 优先取实例冻结快照（与 bot_step 同一规则，
  恢复/重放不漂移）；P8 分账记到被委托 bot（`usage.by_bot`）；kernel 未配置时
  fail-closed 拒绝静默降级（裸 chat 会丢 persona/记忆归属）；段内 llm_step 的
  `system`/`max_tokens` 不生效（走 bot 完整执行面）；
- **权限面不随委托扩大**：工具白名单/审批人不变（均随实例冻结）；`tool_step`/
  `script_step`/`transform`/`condition`/`form_slot`/`approval_gate` 执行语义零变化
  （仅审计事件 `node_started` 增 `executor_bot_id` 标注执行身份）；
- **journal/事件零写序变化（P5/P9）**：被委托段静态可算（下游闭包），跨恢复/重放
  按同一 DSL 重算结果不变，`input_hash` 公式不变；`handoff_started` 事件按节点
  幂等去重（同 approval_requested 模式），journal done 条目是委托发生的真相层
  证据；不新增队列任务形态、挂起原因、API；不做 UI 编排器（8.5 清单思维：
  只做引擎契约）。验收测试：DSL 解析/段校验、双门禁默认关、委托后归属断言、
  被委托 bot 失败路径（失联/停用/执行崩溃/retry）、崩溃重放幂等（含段内审批卡点）。
  与 §5.2「委托/咨询」（运行中 bot 调 handoff 工具做一次性任务）是两个面：
  本条是**节点级段委托**（定义级 DSL）；会话内 handoff 工具未接线。

**引擎本体为内置模块，不做插件**——理由：执行面开放、信任边界收紧的既定中间态。
节点 handler 是可插拔的开放面（第三方/新类型可扩展）；调度器、journal 重放器、状态机
是 P1/P9 核心面，进 webchat 进程内置（trusted in-process，与 webchat/plugins 的
trust=trusted 同级信任），不开放第三方替换。DSL 变更同步文档 + 评测的机械门禁
（borrow #5：workflow 语法 docs:check + comprehension 回归，接 eval-gate 模式）。
script/transform 的执行安全声明**沿用 tintinweb 的诚实格式**（borrow #3）：
「确定性边界 ≠ 安全边界」——transform 的表达式白名单是确定性边界，真正的安全边界是
沙箱与工具白名单。

## 4. 会话内编排层（pi 插件）+ 工作流生命周期状态机

### 4.1 分层：会话内试运行 vs 平台生产运行

- **会话内**（对话编排 / 试运行）：第一方 pi 插件 `webchat/pi_extensions/workflow_tools.ts`
  （桥模式同 webchat/pi_extensions/xinghuan_tools.ts：typed pi custom tools、本地 runtime、
  never-throw 降级，经 webchat/pi_extensions.py 的 LOCAL_FILES 接线），注册四个工具：
  `workflow.draft_create / draft_update / dry_run / status`。插件经 webchat 本机 API
  （127.0.0.1:8787 + 用户会话 token）读写平台层，插件自身不持有 DB 连接。
- **平台层**（webchat 进程 + worker）：只负责生命周期跃迁（approve / promote / reject API）、
  版本管理、生产运行（worker 队列 + checkpoint 续跑，P9）。
- P10 依据：docs/research/2027-01-01-pi-workflow-packages-review.md 的可借用清单
  （journal 前缀重放、确定性沙箱参数、per-agent usage 记账、docs:check 门禁）——
  会话内编排与平台级工作流的分层即该评审第五节「边界重申」的落地。

**安全注记**：该 pi 插件是第一方可信代码（同 webchat/plugins 的信任模式，非第三方包），
不受评审 P1 遗留的第三方锁版本条款约束，但代码审查同等；**dry-run 也走 cost_guard 预算**
（webchat/cost_guard.py 的 TokenBudget / BudgetedChat），试运行不是免费例外（P8）。

### 4.2 生命周期状态机（workflow_definitions.status）

```
draft ──作者批准──▶ approved ──manager/admin 审批──▶ promoted
  ▲                    │                              （scope 提升至 department/org）
  └──任何编辑生成新 draft 版本──┘          任意环节可 → rejected（终态）
```

- `draft`：**仅创建会话可编辑、可试运行**——draft 绑定创建者 + 创建会话，别人不可见；
  只能经 §4.1 的 pi 插件工具或作者本人 API 修改；
- `approved`：作者批准（personal scope 自批，对齐 BotStore：personal 即 active 的先例），
  **可绑定自己 bot 生产运行**（definition 绑 bot 的形态同 bot 绑 script_path）；
- `promoted`：提升 department/org scope，需 manager（本部门）/ admin 审批——
  **复用 webchat/bots.py BotStore.approve 的 scope 分级模式**（_can_approve 同一套规则）；
- 任何编辑生成新 draft 版本（version+1），**运行中实例钉住旧版本**（§2）；
- 每次跃迁写 `workflow_events`：谁 / 何时 / 从什么状态 / 基于哪个 diff。

**为何跃迁必须在平台层（P5/P9）**：跃迁是产生外部副作用的动作——approved 意味着可以
生产入队、promoted 意味着可见性扩大到整个部门/公司。只有平台层能保证：跃迁本身
append-only 审计（events 是只追加真相层，P5），且进程可死、跃迁不重复生效（跃迁 =
条件 UPDATE + 事件追加，重放幂等，P9）。会话内插件无权写状态机——它只能改 draft 和
发起 dry-run，这正是「执行面开放、信任边界收紧」分层的用意。

## 5. 多 bot 协作

三种拓扑，只有第一种是主形态：

1. **工作流编排（主形态）**：bot_step 节点在 DAG 里被引擎调度——bot 是节点执行者，
   控制权始终在引擎。例：报销工作流的 finance 节点交给财务 bot 执行。
2. **委托 / 咨询（受限）**：运行中 bot 遇到外部专长需求 → 调 handoff 工具 →
   目标 bot 以一次性任务执行 → 结果回填为一跳 artifact。**数据契约 = handoff_brief**
   （形状复用 webchat/pi_handoff.py 的 build_handoff_brief：任务 + 轨迹摘要 + 剩余预算），

   **证据传递要求（Agent Orchestration Bench 实证，见 §7.3）**：bot_step 与委托的载荷
   必须携带**原始事实载体**（源文摘录 / journal 产物 / 文件引用），handoff_brief 只做
   ≤15 行的事实增量索引，不做有损总结——书面摘要实测丢失 53–61% 独占事实，
   raw-fact 直传把准确率 85–86% 提到 97%。   **客户端形状 = ExternalAgentClient**（webchat/external_agent.py 的 run/tools 循环）。
   **一跳为限**：被委托 bot 不得再转发（防预算传染与责任链模糊）。
3. **自由群聊（明确缓做，P8）**：N 个 bot 自由对话的 token 与责任不可控——
   P8 拒绝默认开启；等实例预算计量与 provenance 稳定后再评估。

硬规则（全部为验收测试项）：

- **权限不继承**：每个 bot_step 以**该 bot 自身 scope/RBAC** 执行——实例发起人的权限
  不传导给 bot；bot 的 scope 快照存进实例 journal（recovery 权限要求随实例持久化，
  借鉴 po-workflow recovery 保存权限策略的思想，评审六节 #2）；
- **产物 provenance**：每个节点产物记 `bot_id + node_id + 输入摘要`（input_hash 前 8 位）
  ——产物永远可追溯到谁在哪个节点基于什么输入产出；
- **DAG 环检测**：编译期校验（含 subgraph 展开后复检，§8 阶段三）+ 实例运行期 visited 防御；
- **实例级预算（P8 下沉）**：bot_step 花销计入实例预算；超预算挂起并向发起人回帖请求
  追加（软失败 P4，不崩溃不静默）；
- **挂起超时升级给人（死锁兜底）**：`suspend_timeout`（默认 48h，kb.config 可配）到期 →
  写 events + 通知发起人与当前审批人 → 超时策略（继续等待 / 取消实例）由配置决定；
  人是最后兜底，不假设审批永远会来；
- **词汇表对齐 A2A（概念，不实现协议）**：capability ≈ 节点 handler 能力、
  task ≈ workflow_instance、artifact ≈ 节点产物——命名向 A2A 靠拢，将来若接协议不换心智。

## 6. 对话自定义（对话 → DSL → 审批 → 生产）

```
对话聊需求 → pi structured output 编译成 DSL 草稿（draft_create/draft_update 工具）
  → 摘要预览（UI 渲染节点图 + 每节点一句话 + 预算/审批人/幂等键摘要）
  → scope 分级审批（draft→approved 作者自批；promoted 需 manager/admin，§4.2）
  → dry-run 试运行（假数据 + 轨迹 + 每节点产物预览；走 cost_guard 预算）
  → 版本化部署（approved/promoted 版本绑定 bot 生产运行）
```

- 编译入口即 §4.1 的 pi 插件层工具：pi 用 structured output 产出符合 DSL schema 的 JSON，
  插件调用 draft_update 写入；schema 校验失败 → 降级为对话内修正（软失败 P4）；
- 摘要预览必须**如实呈现**预算上限、审批人、幂等键、不可逆节点清单——
  审批人批的是看得见的东西（P2）；
- dry-run 用假数据跑全轨迹（不触发 irreversible 工具，tool_step 试运行模式返回 mock 产物），
  轨迹与产物预览展示给审批人；
- **新工作流必须自带 eval 场景**（definition.eval_scenarios，§2）：对齐
  task-selfiter-eval-gate.md 的门禁——工具类改动必须带可执行验收场景，工作流定义
  同样以「有场景才可 promoted」为机械门禁。

## 7. 技术选型：自研引擎

### 7.1 为什么不引入 LangGraph / LangChain

1. **双引擎互搏**：星环已有 pi agent（会话内规划）+ selfiter worker + 执行池三套执行面
   （task-planning.md / v62-selfiter-pi-backend.md）；再引入 LangGraph 会形成与平台队列
   并行的第二编排引擎——两套状态机、两套 progress 事件、两套 checkpoint 语义互相踩；
2. **多租户安全模型不合**：LangGraph 假设单租户开发者进程，没有 org/department RBAC、
   审批门、租户隔离——为补齐这些要在它外面包一层比自研更厚（P1）；
3. **P6 协议主权**：checkpointer 接口与 state schema 是我们的核心协议，必须钉在自己手上
   （引擎路线已定 SQLite→PG，checkpoint schema 跟着我们的 DB 迁移走，不受上游节奏）；
4. **上游 API 变更风险**：LangChain 以破坏性变更著称（0.1→0.2→0.3 多次大改），
   依赖它等于把 P3 零回归的门禁外包给上游。

### 7.2 从 LangGraph 偷四个点

| # | 概念 | 落到我们的 DSL |
|---|---|---|
| 1 | conditional edge 声明式 | condition 节点的分支表（`{"when": …, "to": …}` 声明式，路由不是代码） |
| 2 | interrupt 语义 | 挂起原语统一为 suspend_reason——approval_gate / form_slot / budget 都是同一种 interrupt（§2） |
| 3 | checkpointer 接口 | journal 的读写接口做成窄协议（load_prefix / append / mark_failed），将来换存储是 drop-in（P6） |
| 4 | subgraph 组合 | 节点可引用另一 workflow（编译期展开 + 环检测复检）——流程复用的唯一形态（阶段三） |

### 7.3 参考实现评审（P10 实拉数据：2027-01-01，GitHub API + npm registry，curl）

| 项目 | 当前 stars / 版本 / 最近发布 | 一句话机制 | 值得抄的点 |
|---|---|---|---|
| **DBOS**（dbos-inc/dbos-transact-py） | 1,793★ · 3.9.0 · 2026-12-18（TS 版 1,490★ · v5.9 · 2026-12-18） | Postgres 里存步骤记录的轻量 durable workflow：装饰器标注 workflow/step，崩溃后自动恢复重放，步骤 exactly-once | **库即引擎、状态全在 DB、零编排服务器**——与我们「引擎进 webchat 进程、状态进 db.py 三表」同构；durable queue 原语可对照 jobs.py |
| **Temporal**（temporalio/temporal） | 25,366★ · v1.33.0 · 2026-12-17（py SDK temporalio/sdk-python 1,281★ · 1.38.0 · 2026-12-09） | 事件溯源 + 确定性重放：workflow 代码重放事件历史决定下一步，activity 只执行一次 | journal 前缀重放的理论根据（评审三节 #1 的出处）；「失败步不重放为成功」；挂起等待零线程成本 |
| **Mastra**（mastra-ai/mastra） | 30,450★ · @mastra/core 1.91.0 · 2026-12-18（npm latest 同为 1.91.0） | TS AI 应用框架：workflow 图 + suspend/resume 事件驱动人机协作，agent 是一等节点 | suspend/resume 的窄接口形状——挂起是 API（事件）不是特殊节点类型 |
| **MS Semantic Kernel**（microsoft/semantic-kernel，Process Framework） | 28,927★ · python-1.48.0 · 2026-12-08 / dotnet-1.83.0 · 2026-12-04 | 进程=状态机图；节点等 external event 才跃迁，状态快照可恢复（人审=外部事件） | waitForExternalEvent 语义：approval_gate / form_slot 统一为「等外部事件」的挂起原语 |
| **Google A2A**（a2aproject/A2A） | 27,142★ · v1.0.1 · 2026-05-28（自 google/A2A 迁至 Linux 基金会项目） | 开放协议：Agent Card 披露 capability；Task 生命周期（提交→运行→完成/失败）；产物 = Artifact | §5 词汇表（capability/task/artifact）——概念对齐，不实现协议 |
| **Dify**（langgenius/dify） | 164,046★ · 1.21.1 · 2026-12-25 | 可视化画布 DSL（chatflow/workflow）：节点=LLM/工具/代码/条件，发布=版本化 | DSL 节点类型全集对照查漏；draft→publish 的版本化用户心智（§4.2 同形） |
| **Netflix Conductor**（netflix/conductor → conductor-oss/conductor） | Netflix 仓**已归档**：12,743★ · v3.15.0 · 2023-11-26（2023-12 停更）；OSS 延续 conductor-oss 32,625★ · v3.35.0-rc7 · 2026-12-25（Orkes + 社区维护） | JSON DSL DAG 编排；human task = 等待型任务，可等数月零线程；AGENT 任务与 A2A 调用是一等节点 | 挂起等待零成本（run 坐在存储里不占线程）；human-in-loop 示例配方；AGENT 节点与 bot_step 同形 |
| **CrewAI Flows**（crewAIInc/crewAI） | 62,441★ · 1.15.56 · 2026-12-27 | 事件驱动 Python flows（@start/@listen 装饰器）+ 类型化 state + 单 LLM 调用原语，支持 replay/resume | replay 从持久化 state 续跑（P9 同向）；事件路由声明式（对应 condition 分支表） |
| **Google ADK**（google/adk-python） | 22,898★ · v1.40.0 · 2026-12-18 | workflow agents = Sequential/Parallel/Loop 组合子（代码组合而非 DSL），session state + artifact service | 组合子作为 DSL 宏层参考（subgraph 组合的先行形态）；agent 即节点的接口形状 |
| **OpenAI Agents SDK**（openai/openai-agents-python） | 31,717★ · v0.30.0 · 2026-12-24 | handoff = 一等原语：agent 把控制权整体交给另一 agent（以工具调用形式） | handoff 的控制权移交语义——我们的委托拓扑是受限版：只移交任务 + handoff_brief，不移交会话（一跳为限） |
| **LangGraph**（langchain-ai/langgraph） | 47,070★ · 主仓 2026-12-31 仍活跃 push（release 按子包发：checkpointpostgres 3.3.1 · 2026-12-29） | 图状态机 + checkpointer + interrupt 的 agent 编排库 | §7.2 四个偷点的出处；反面教材=§7.1 的不引入理由 |

| **Agent Orchestration Bench**（mirasim-ai/agent-orchestration-bench） | **1★** · 建仓 2026-12-31 · MIT+CC BY（流行度极低，但方法论可审计：cleanroom 全工具调用审计 6,911 次 0 违规；单臂 n=1 如实声明） | 四轮消融实证「外部多 agent 编排对 coding agent 的净增益」：小任务 4-agent 协作成本 4.4–7.7× 仅 +2–5pp；manager 书面摘要丢失 53–61% 独占事实；大 build 的 +20pp 里任务板本身无清晰净增益（~30% 来自短上下文切片、~56% 来自并行+收尾 QA） | **三条设计修正**：① bot_step 数据契约必须传**原始事实/摘录**而非仅摘要（raw-fact 粘贴把 85%→97%）；② 增加收尾 QA 节点模式；③ 任务板/自由讨论类编排优先级进一步降低（P8） |
拉取异常与处置（如实记录，无编造）：

- `temporalio/temporal-python` 404——实际仓库名为 `temporalio/sdk-python`，已换用；
- `conductorcommunity/conductor` 404——OSS 延续仓库实际为 `conductor-oss/conductor`，已换用；
- `google/A2A` 301 迁移（Moved Permanently）——跟随重定向到 `a2aproject/A2A` 拿到数据；
- Semantic Kernel Process Framework 无独立 release——随主仓版本发布（python/dotnet 双轨）；
- `pi-extensible-workflows` 的 GitHub raw README（main 分支）拉取失败——改经 npm tarball
  （6.4.0）解包核实其 README、依赖与脚本。

### 7.4 pi 包生态新 workflow 包（npm search pi-package workflow，2027-01-01 实拉）

与 docs/research/2027-01-01-pi-workflow-packages-review.md 互引：该评审只覆盖
@quintinshaw/pi-dynamic-workflows（GitHub 627★ · 3.19.1 · 2026-12-24）与
@tintinweb/pi-subagents（GitHub 1,579★ · 0.27.0 · 2026-12-13）及 po-workflow 快评；
本次搜索发现**四个未被该评审覆盖的新包**：

| 包 | 实拉数据 | 一句话 | 处置 |
|---|---|---|---|
| `pi-extensible-workflows`（vekexasia/pi-extensible-workflows） | 262★ · npm 6.4.0 · 2026-11-16（包创建 2026-07-17）· deps 仅 acorn+minimatch | 确定性多 agent 编排 + codemode 脚本：命名 job、并行 fan-out、审批暂停、隔离 worktree、不重跑已完成工作；自带 evals 脚本 | 与 tintinweb 同域同路线（确定性重放 + 审批暂停），**相互印证 journal 设计**；仍是开发者会话内单用户编排，评审第五节边界结论适用——业务工作流自研不变 |
| `@akagilnc/pi-workflow-roles` | 0.1.6315 · 2026-12-31 发布（高频小版本） | 「soul-bound workflow roles」：角色权限绑定工作流 | 只观察：pi 生态开始长出「工作流 + 角色权限」组合，与我们 bot_step scope 快照同向 |
| `@piewf/pi-ext-roles` | 0.2.1 · 2026-10-15 | pi 角色解析扩展（pi-extensible-workflows 的角色外挂） | 同上 |
| `durable-harness` | 0.0.2 · 2026-11-06 | durable coding-agent harness：「session is a run，事件可重放」 | 思路与实例=journal 同构，佐证 P9 路线 |

若未来试装任何第三方 pi 包，按评审 P1 遗留条款执行：锁精确版本 + npm tarball 与
GitHub 仓库一致性比对。本任务不安装任何第三方包。

## 8. 三阶段路线（每阶段独立可交付 + 独立验收）

### 阶段一：「整理资料」骨架（含会话内 pi 插件层）

- 四张表 + 引擎核心 `webchat/workflow.py`（DSL 校验 / 环检测 / 调度 / journal 前缀重放 / 挂起恢复）；
- 节点最小集：`llm_step / tool_step / transform / condition / form_slot` + **单 bot_step** + `approval_gate`；
- 挂起/恢复：approval_gate 挂起 → API / 回帖审批 → worker 续跑（journal 重放，P9）；
- **进度回报（selfiter 回帖模式）**：worker 节点完成 / 挂起时向 `conversation_id` 回帖
  「第 2/5 步：已解析 3 个附件」（复用 webchat/selfiter_worker.py 的 _post_conversation_message 形状）；
- **撤销**：操作日志（workflow_events）+ 逆操作注册表——节点可声明 undo handler
  （移动文件→移回）；不可逆节点标记 `irreversible: true` 且必须 approval_gate 前置；
  撤销只回滚到最近可逆点；
- **会话内 pi 插件层（draft + dry_run）**：`webchat/pi_extensions/workflow_tools.ts`
  四工具 + 本机 API 桥——对话自定义的低成本入口（§4）；
- pilot 工作流：文档整理（上传附件 → 分类 → 摘要 → 人审 → 归档）。
- 验收：模拟 worker 崩溃后 journal 重放续跑，已完成节点不重跑；带环 DSL 被编译期拒绝；
  审批挂起 → 回帖 → 审批恢复端到端；撤销逆操作生效；dry-run 走 cost_guard 预算。

### 阶段二：「报销」

- `form_slot` 强化（schema 校验 + 与附件抽取字段核对）；
- **审批路由**：condition 按部门 / 金额分支（例：<500 部门 manager；≥500 manager + 财务
  串行两道 gate；≥5000 org admin——阈值是 DSL 配置不是代码）；
- **附件管线**：上传（webchat/artifacts.py 的 LocalArtifactStore，run_id 归属沿用
  owns_run）→ 解析（沙箱）→ 字段抽取（llm_step，每个字段带 `[n]` 引用，对齐 kb.answer
  的引用纪律 P2）→ 与口述核对（差异 diff 呈现给用户）→ approval_gate 确认；
- **Decimal 确定性计算**：金额加总 / 税率 / 汇率换算全走 transform（Decimal）；汇率查询
  走 tool_step，**金额绝不 LLM 算**（P2）；
- **业务幂等键（P9）**：`expense:{user_id}:{period}:{amount_hash}` UNIQUE——
  重复提交命中同一实例幂等返回（重复提交 = 重复打款是 P9 的反面案例，必须测试覆盖）。
- 验收：Decimal 精度断言（0.1+0.2==0.3）；抽取字段逐个带引用断言；金额分支路由断言；
  同幂等键二次提交返回同一 instance_id；超预算挂起 + 回帖请求追加。

### 阶段三：「对话自定义 + 多 bot」

- 编译器（对话 → DSL 草稿）**直接复用阶段一 pi 插件层**的 draft_create / draft_update 工具
  （pi structured output → schema 校验 → draft，§6）；
- bot_step 多节点 + 实例预算分账（每 bot_step 花销单独记账）；
- 委托工具（handoff_brief 契约 + ExternalAgentClient 形状，一跳为限，§5.2）；
  节点级委托 handoff（段级执行身份移交）已先行落地，见 §3 同名条目；
- subgraph 组合（工作流引用工作流，编译期展开 + 环检测复检）；
- eval 场景门禁全量接入（definition 无 eval_scenarios 不可 promoted，机械门禁）。
- 验收：编译器输出通过 DSL schema 校验；bot_step 权限不继承（bot 无权 KB 在 step 内被拒，
  断言 403 进 events）；委托二次转发被拒；promoted 无 eval 场景被门禁拦下。

## 9. 边界

1. **与 Planner 的边界**（task-planning.md）：Planner 是运行时 LLM 动态拆解一次性任务
   （plan 生成一次、消费一次，medium 全交 pi 不受影响）；本任务是**预先版本化**的业务流程
   （多次实例化、审批 / 幂等 / 挂起语义）。互补而非重叠：阶段三 Planner 的 plan 可作为
   workflow draft 种子，走同一套审批管线。
2. 不实现 A2A / HTTP 协议面（只对齐词汇表，§5）；不接 Conductor / Temporal / DBOS
   服务（自研引擎，§7）。
3. 不做可视化画布编辑器（Dify 形态）——对话编译 + JSON DSL 已够；画布只在预览渲染。
4. 不做定时触发（cron / 会话内定时）——定时属平台级，评审「仅参考」清单 #1 已裁决。
5. 引擎本体内置，不开放第三方注册节点 handler（新 handler 走第一方代码 + 评审）；
   第三方 pi 包不安装（§7.4）。
6. 不动 kb/ 检索层与既有 answer 管线——llm_step 调用 kb.answer / mini 时是普通调用方；
   短会话普通对话路径零改动（零回归面）。
7. 挂起等待不占 worker 线程（run 坐在 DB 里，恢复由审批 / 补槽位事件驱动——
   Conductor「Waits cost nothing」同形）。
8. **Skill 与 Workflow 的关系（防过度工程）**：两者是上下游，不是竞争。

   **判定规则**——全部满足则用 skill 即可，不必建 workflow：单 bot、单会话
   内完成、无外部审批、无业务实体和钱、失败重来无后果、控制流即兴可接受。
   任一命中则必须 workflow：跨会话挂起等人、金额/业务实体、审计要求
   「跳步即违规」、跨 bot 结构化契约、幂等提交。

   **两个融合形态**：
   - 骨架归引擎、血肉归 skill：`llm_step` 节点可引用已注册 skill 作为该步
     playbook（模型在节点内仍即兴，节点边界/数据契约/审批门由引擎锁死）；
   - **稳定 workflow 退化为 skill**（P8）：跑过多次、从未真的挂起、无分支
     变化的流程，蒸馏成 SKILL.md 让模型即兴执行，省掉全部引擎开销。
     引擎是给「必须确定性」的部分用的，不是给「碰巧有固定顺序」的部分用的。

   **顺序依据**（Agent Orchestration Bench，§7.3）：模型 harness 正在快速内化
   规划能力，外部编排的净增益经常为零——先 skill 沉淀、验证真的需要确定性
   时再升级为 workflow，是数据支持的正确顺序。

## 10. 验收总则（每阶段门禁）

- 全套 unittest 绿 + secret scan 0；测试全用 mock provider，不真调 LLM
  （kb.config.test.json 同步新键：`workflow.enabled`（阶段一默认 false 灰度）、
  `workflow.suspend_timeout_hours`（默认 48）、`workflow.default_budget`、`workflow.max_nodes`）；
- 每个新工作流 definition 附 eval 场景，并进 webchat/evals 场景集（对齐
  task-selfiter-eval-gate.md 的「工具类改动必须自带验收场景」门禁）；
- **动架构必须带图**：新增 `webchat/docs/architecture/<date>-<name>.svg` 增量图 +
  同步更新 `webchat/docs/current-architecture.html`（新组件：workflow 引擎 / 四表 /
  pi 插件层 / worker 数据流）+ bump `webchat/docs/manifest.json` 的 `updated_at`
  （见 webchat/docs/README.md 清单；工作流引擎是新增组件，每阶段都是动架构提交）；
- 影响检索质量 / 延迟的改动附 evals 前后对比（本任务预期不动检索，若 llm_step 挪用
  answer 管线则触发此条）。
