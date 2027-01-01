# Agent 生态最新实现调研 + 星环当前设计对照（2027-01-02）

> P10 常规执行。调研对象全部实拉：GitHub REST API + PyPI/npm registry（curl，无训练记忆推断；
> 版本号/发布日期/stars/链接逐项落表）。拉取时间窗口：2027-01-02（本 worktree 分支
> `rexxie0118/research-agent-ecosystem-survey`，基于 main `e13eb4a`）。
> 与 2027-01-01 两份既有产出**只写增量、不重复**：
> `docs/research/2027-01-01-pi-workflow-packages-review.md`（pi workflow 包安全+设计评审）、
> `webchat/docs/backlog/task-workflow-bots.md` §7.3（DBOS/Temporal/Mastra/SK/Conductor/A2A/Dify/
> CrewAI Flows/ADK/openai-agents/LangGraph 实拉表）。
> 纯调研文档，不改产品代码与架构文档。

## 一、生态扫描表（实拉 2027-01-02）

### 1.1 通用 agent 框架

| 项目 | stars | 版本 | 最近发布 | 一句话定位 |
|---|---|---|---|---|
| OpenAI Agents SDK（[openai/openai-agents-python](https://github.com/openai/openai-agents-python)） | 31,730 | v0.30.0（PyPI 同版） | GitHub release + PyPI 均 2026-12-24 | 轻量多 agent 工作流框架：agents + handoffs + guardrails + sessions + tracing（README 实证） |
| Anthropic Agent SDK Python（[anthropics/claude-agent-sdk-python](https://github.com/anthropics/claude-agent-sdk-python)） | 8,931 | PyPI `claude-agent-sdk` 0.2.205 | 2026-12-24 | 把 Claude Code 的工具面/权限/会话模型暴露成 SDK（allowed_tools/disallowed_tools/can_use_tool 权限评估序，见 §二-5） |
| Anthropic Agent SDK TS（[anthropics/claude-agent-sdk-typescript](https://github.com/anthropics/claude-agent-sdk-typescript)） | 1,986 | npm `@anthropic-ai/claude-agent-sdk` 0.3.358 | 2026-12-24 | 同上 TS 版 |
| LangGraph（[langchain-ai/langgraph](https://github.com/langchain-ai/langgraph)） | 47,082 | PyPI `langgraph` 1.3.6（根 release 1.3.6 · 2026-12-22；checkpointpostgres 3.3.1 · 2026-12-29） | 2026-12-22/29 | 图状态机 + checkpointer + interrupt 的 agent 编排库（01-01 §7.3 数据持平：主包与 checkpointpostgres 版本均未变） |
| AG2（[ag2ai/ag2](https://github.com/ag2ai/ag2)，原 AutoGen 社区分叉） | 5,162 | PyPI `ag2` 1.4.5 | 2026-12-30 | "Open-Source AgentOS"（README 自述），AutoGen 品牌的独立延续 |
| **Microsoft AutoGen（已归档）**（[microsoft/autogen](https://github.com/microsoft/autogen)） | 62,031 | python-v0.7.5（**终版**） | 最后 release 2025-09-30；repo 最后 push 2026-11-12；API `archived=true` | **实拉发现已归档**——微软官方线转入 Agent Framework |
| Microsoft Agent Framework（[microsoft/agent-framework](https://github.com/microsoft/agent-framework)） | 578 | python-1.29.0（PyPI `agent-framework` 1.29.0） | 2026-12-18 | AutoGen + Semantic Kernel 的官方合并继任者：.NET/Python 双语，graph workflow + checkpointing + human-in-the-loop + time-travel（README 实证） |
| CrewAI（[crewAIInc/crewAI](https://github.com/crewAIInc/crewAI)） | 62,455 | 1.15.56（GitHub release = PyPI 同版） | 2026-12-27 | 角色化多 agent 编排（01-01 §7.3 同版本：1.15.56 未变） |
| smolagents（[huggingface/smolagents](https://github.com/huggingface/smolagents)） | 31,075 | v1.26.2（PyPI 同版） | 2026-12-24 | "barebones library for agents that think in code"——code-acting 极简内核 |
| Mastra（[mastra-ai/mastra](https://github.com/mastra-ai/mastra)） | 30,451 | npm `@mastra/core` 1.91.0 | 2026-12-18 | TS AI 应用框架，workflow 图 + suspend/resume 事件驱动人机协作（01-01 §7.3 同版本） |

pi 本体背景：`badlogic/pi-mono` API 301 迁移 → [earendil-works/pi](https://github.com/earendil-works/pi)，130,990★ · 最后 push 2027-01-01 · npm `@earendil-works/pi-coding-agent` 1.12.0（2026-12-25）。

### 1.2 pi 生态扩展（对比 01-01 报告，只写变化）

**无版本变化项**（01-01 已评审，本次复核仍为最新）：

| 包 | 01-01 数据 | 本次实拉 | 变化 |
|---|---|---|---|
| `@tintinweb/pi-subagents` | npm 0.27.0 · 2026-12-13 · GitHub 1,579★ | 0.27.0 · 2026-12-13 · 1,580★ | 仅 stars +1，无新版本 |
| `@quintinshaw/pi-dynamic-workflows` | 3.19.1 · 2026-12-24 · GitHub 627★ | 同 | 无 |
| `pi-extensible-workflows`（vekexasia） | 6.4.0 · 2026-11-16 · 262★ | 同 · 263★ | 仅 stars +1 |
| `@akagilnc/pi-workflow-roles` | 0.1.6315 · 2026-12-31 | 同 | 无 |
| `@piewf/pi-ext-roles` | 0.2.1 · 2026-10-15 | 同 | 无 |
| `durable-harness` | 0.0.2 · 2026-11-06 | 同 | 无 |

**新发现（npm search `pi-package` / `pi coding agent extension` 实拉，未入 01-01 报告）**：

| 包 | 实拉数据 | 一句话 | 备注 |
|---|---|---|---|
| [`@yandy0725/pi-sandbox`](https://github.com/yandy/pi-packages) | 2.2.0 · 2026-12-23 | "process-level sandbox (bwrap / landlock / seatbelt) — workspace writable, everything else readable, **fail-closed**"（npm 描述原文） | 与星环 SandboxRunner 直接同域，见 §二-1 |
| [`pi-plan-task`](https://www.npmjs.com/package/pi-plan-task) | 5.2.2 · 2026-11-04 | "configurable, **approved, resumable** task workflows" | 审批+可续跑关键词同向 |
| `@gtrabanco/pi-agentic-workflow` | 5.0.0 · 2026-12-01 | canonical agentic-workflow skills + slash commands + **per-command model routing** | 模型路由进 pi 包层（P8 同向） |
| `@firstpick/pi-package-skill-lifecycle` | 0.2.3 · 2026-12-25 | skill 生命周期管理包：memory、skill-bank audit、**evaluation**、creation、refinement | 「skill 会退化」被做成独立工具面，见 §三-6 |
| `@raindrop-ai/pi-agent` | 0.2.15 · 2026-12-26 | Raindrop observability for Pi——自动 tracing（subscriber / extension 两种挂法） | pi 生态长出观测面 |
| `pi-sub-agent`（[HamdiMaz/pi-sub-agent](https://github.com/HamdiMaz/pi-sub-agent)） | 0.4.0 · 2026-12-23 | 通用 sub-agent 扩展 | 与 tintinweb 同域，未评审安全，仅观察 |

生态形态小结：01-01 之后两周，pi 包生态在**沙箱、审批、可续跑、观测**四个方向都出现了独立包——
均为会话内单用户工具，不改变 01-01 评审「业务工作流自研」的边界结论。

### 1.3 业务工作流引擎（挑 4：Temporal / Inngest / Restate / PocketFlow）

**挑选理由**：① Temporal——durable execution 行业参照系，01-01 §7.3 已拉，本次增量更新版本/stars；
② Inngest——事件触发 + step 粒度重试/记忆化的 step functions（与星环 worker 队列 + checkpoint 同域，
且 `waitForEvent` 是挂起等人的成熟原语）；③ Restate——单二进制、journal 内置于 SDK 调用层的
durable execution（四者中与星环「journal 前缀重放」形态最贴近，01-01 未覆盖）；④ PocketFlow——
100 行 Graph 极简框架，是 P8「最低够用引擎」的外部锚点。DBOS / Conductor / Mastra workflow /
SK Process Framework 已在 01-01 §7.3 覆盖，不重复。

| 项目 | stars | 版本 | 最近发布 | 一句话（README 实证） |
|---|---|---|---|---|
| Temporal（[temporalio/temporal](https://github.com/temporalio/temporal)） | 25,369 | v1.33.0 | 2026-12-17 | 事件溯源 + 确定性重放的 durable workflow 服务（01-01 §7.3 同版本，stars 25,366→25,369）；PyPI `temporalio` 1.38.0 · 2026-12-09（[sdk-python](https://github.com/temporalio/sdk-python) 1,282★） |
| Inngest（[inngest/inngest](https://github.com/inngest/inngest)） | 6,174 | v1.60.0 | 2026-12-24 | "durable functions replace queues, state management, and scheduling"；steps 是一等构件，"run for months and recover from failures"；npm `inngest` 4.28.1 · 2026-12-18 |
| Restate（[restatedev/restate](https://github.com/restatedev/restate)） | 4,905 | v1.8.2 | 2026-12-17 | 单二进制 durable execution：Workflows-as-Code / Durable AI Agents / Event Processing（README 用例清单）；npm `@restatedev/restate` 1.8.2 |
| PocketFlow（[The-Pocket/PocketFlow](https://github.com/The-Pocket/PocketFlow)） | 11,503 | **无 release** | repo 最后 push 2026-07-26 | "100-line minimalist LLM framework"——README 自述 core abstraction 为 Graph，Agents/Workflow/RAG 皆为图模式；半年无 push，活跃度低 |

## 二、与星环逐维度对照（领先 / 持平 / 落后 + 证据）

星环当前快照（main `e13eb4a`）：AgentRunner/SandboxRunner 协议（`webchat/docs/architecture.md`）、
常驻 bot（`task-resident-bots.md`，已实现）、workflow 引擎阶段一已接线 dark launch
（`iterations/2027-01-02-02.html`：`/api/workflows*` + worker 消费 + 白名单冻结 + scope 快照 +
幂等键 + 写前哨兵 + 事件 seq 唯一索引）、队列 lease/checkpoint/死信（P9）。

### 维度 1：agent 执行内核（AgentRunner / SandboxRunner 协议）

- **领先面**：P6 协议先行——`RunRequest/RunResult + register_runner`，编排层对执行后端零感知
  （architecture.md 明文约束「AgentRunner 不直接调 subprocess」+ Docker/K8s 换装预案 + in/out
  目录语义）。生态里 CrewAI/smolagents 在进程内直接跑工具无执行协议边界；openai-agents 与
  claude-agent-sdk 的执行都绑死宿主 CLI/SDK 进程形态，无「换沙箱后端不动编排」的显式协议层。
- **持平面**：claude-agent-sdk 把会话/工具/权限收在宿主 CLI 内，等价于我们的「执行面与编排面分离」，
  分离动机不同（它为复用 Claude Code 能力，我们为可替换执行后端）。
- **落后面**：`@yandy0725/pi-sandbox` 2.2.0 已把 **bwrap / landlock / seatbelt** 三后端 OS 原语
  沙箱做成开箱即用包（workspace 可写、其余只读、fail-closed）；星环 LocalSubprocessRunner 仍是
  「无强沙箱」（architecture.md §4 自述），Docker runner 仍是「未来」。OS 原语一档比 Docker 更轻，
  星环路线图里缺了这一档（挑战点，见 §五-1）。

### 维度 2：常驻 bot（persona / 跨会话现场 / 记忆归属 / 脚本审批）

- **领先面**：星环是生态里少见的「常驻 + 审批 + 脚本目录（repo 只读模式）」完整栈：persona 注入、
  `state_json` 跨会话现场每轮轻量更新、记忆按 bot 归属（`memory_store(agent_id=bot_id)`）、
  persona/脚本双审批且部门/公司分级。扫描对象中无框架级等价物——openai-agents 的 Sessions
  只管会话历史持久化（含 Redis sessions，README 实证），无人设/审批/脚本治理。
- **持平面**：claude-agent-sdk 的 **system-prompt snapshot 语义**（README 实证：session 首请求
  记录 system prompt，resume 沿用；改 prompt 需 `snapshot=False` 或新会话）与星环
  `refresh_bot_state` 是两种现场策略：SDK 选「稳定快照防漂移」，星环选「每轮重算保新鲜」。
  各有理据，但星环在**挂起恢复场景**没有显式钉住 persona/state（见 §五-2）。
- **落后面**：无实质落后；记忆归属（per-bot 记忆）比 openai-agents 的全量 session 历史更省 token
  （P8 同向），但 SDK 生态的 session 存储后端选择（Redis/SQLite）比星环 state_json 单实现更丰富。

### 维度 3：队列 checkpoint 续跑与幂等（P9）

- **领先面**：星环把幂等落到**每一类副作用**：`jobmsg-{job_id}` 确定性 id 幂等写、`record_run`
  upsert、run_checkpoints 四阶段续跑、lease + requeue_expired + 死信；workflow 侧 2027-01-02
  补齐「不可逆节点写前哨兵 + `_unresolved_started` 查库裁决 + force 接管审计事件」
  （iterations/2027-01-02-02.html）——这就是 step 级副作用 exactly-once 语义的自制版。
- **持平面**：Inngest 的 step.run 记忆化与星环 journal 双键同粒度（步骤产物复用、失败步重跑）；
  Temporal/Restate 把该语义做成语言级原语（每次调用落 journal、崩溃后重放决定下一步），语义等价
  但实现层级不同——星环的 DB 行级 checkpoint 与 worker 队列组合是「库即引擎」路线（01-01 对
  DBOS 的定位），深度不落下风。
- **落后面**：跨进程同实例互斥仍依赖「队列串行消费 + 唯一约束兜底」（iterations/2027-01-02-02
  「未做/风险」自认），多 worker 部署前的 DB 级实例租约待做——Temporal 的 task queue/租约是
  开箱能力。

### 维度 4：workflow DSL + journal 前缀重放挂起恢复

- **领先面**：**挂起原因显式枚举**（`suspend_reason ∈ {approval_pending, form_slot_pending,
  budget_exhausted, bot_wait, error_backoff, suspend_timeout_escalated}`）+ 挂起超时升级给人 +
  实例版本钉住 + `input_hash` 双键重放四硬规则——生态框架的挂起多为单一 interrupt 信号
  （LangGraph interrupt、Mastra suspend/resume 事件），无人审超时升级和版本钉住的组合。
- **持平面**：Inngest `step.waitForEvent`（等待外部事件可等数月）与星环 approval_gate/form_slot
  挂起同形；Conductor human task（01-01 已拉）同向。八节点 DSL 与 Dify 节点全集（01-01 对照）
  无缺型。
- **落后面**：**节点级 retry/退避策略**无 DSL 字段——Temporal 的 per-activity retry policy、
  Inngest 的 step 自动重试是标配；星环引擎层重试语义目前是隐式的（重放语义含「失败步永不重放为
  成功」，但重试次数/退避不可配置）。

### 维度 5：tool 审批与白名单冻结（scope 快照）

- **领先面**：审批态**持久化并随实例冻结**：`tool_whitelist_json` 随定义审批冻结（未注册工具拒绝
  批准，fail-closed）+ `scope_snapshot_json` 随实例持久化（tools + bot 身份/scope + approved_by +
  frozen_at），恢复/重放不随审批态漂移——claude-agent-sdk 的 allowed_tools/disallowed_tools/
  permission_mode/can_use_tool 四层评估序（README 原文：listed tools auto-approved，unlisted
  fall through to permission_mode and can_use_tool；blocking 用 disallowed_tools）是**会话内
  运行时审批**，没有「冻结进版本、跨恢复不漂移」的持久语义。po-workflow recovery 权限持久化
  （01-01 六节）是唯一同思想者。
- **持平面**：四层评估序的**文档化程度**值得对照——claude-agent-sdk 把优先级顺序写成了明确的
  evaluation order 文档；星环的审批优先级散在 BotStore/_can_approve 与 workflow 审批代码里。
- **落后面**：`can_use_tool` 式 **per-call 人审回调**（模型每次调工具可触发人审）星环没有——
  审批粒度是「脚本/定义级」而非「单次调用级」；审批 UI 卡片尚未做（iterations/2027-01-02-02
  todo P1）。

### 维度 6：eval gate 与成本护栏（P8）

- **领先面**：**定义级 eval 门禁**（definition.eval_scenarios，无场景不可 promoted）在扫描对象中
  无等价物——Microsoft Agent Framework 自带 evaluations 组件（README 实证）是平台内置评测，
  不是「制品准入门禁」；`@firstpick/pi-package-skill-lifecycle` 把 skill 级 evaluation 做成包
  （0.2.3，2026-12-25），方向同向但面向开发者会话。星环的 dry-run 也走 cost_guard 预算
  （试运行不是免费例外）是同类严格度最高档。
- **持平面**：per-step usage 记账（01-01 已从 quintinshaw 借）+ 实例预算挂起回帖，与 Inngest/
  Temporal 的 per-step 计量对齐；`@gtrabanco/pi-agentic-workflow` 的 per-command model routing
  与星环 P8 信号路由（简单 KB 走直答、mini 闸门升级）同思想。
- **落后面**：无实质落后；token 配额的双层结构（任务级 + 24h）在框架生态中属前列。

### 维度 7：多租户 RBAC 与审计（P5）

- **领先面**：scope 三级（personal/department/org）+ 审批分级（manager/admin）+ `workflow_events`
  append-only + tombstone——**扫描的全部 agent 框架均单租户开发者假设**，框架层无人提供业务级
  RBAC + append-only 审计（Dify 是 SaaS 形态且 01-01 已定位为 DSL 对照，代码不可引，P1）。
  该维度星环没有生态对手，领先面保持。
- **持平面**：claude-agent-sdk 的会话 JSONL 轨迹落盘与星环 selfiter 轨迹审计
  （v62 规格的 `data/runs/selfiter/<run_id>/`）同级。
- **落后面**：无实质落后。

## 三、可借用清单（只借设计不引代码，P1 约束）

| # | 借用物 | 来源（实拉版本） | 落到星环哪个模块 |
|---|---|---|---|
| 1 | **OS 原语沙箱三后端语义清单**：bwrap / landlock / seatbelt，「workspace 可写、其余只读、fail-closed」声明式语义 | `@yandy0725/pi-sandbox` 2.2.0（npm 描述；未装包，只取语义） | SandboxRunner 新增 LocalHardenedRunner 备选——比 DockerSandboxRunner 轻一档（P8），协议零改动（P6） |
| 2 | **persona 快照语义**：resume 沿用录制时 system prompt，改 prompt 须显式重建（snapshot 开关） | claude-agent-sdk-python README（0.2.205，2026-12-24 实拉） | workflow 实例挂起恢复/selfiter 续跑时 persona+state 是否钉住显式化——`scope_snapshot_json` 旁增 persona_snapshot 或文档写明「恢复用最新现场」 |
| 3 | **权限评估序显式文档**：allowed/disallowed/permission_mode/can_use_tool 的优先级顺序成文 | claude-agent-sdk permissions guide（README 引） | webchat tool 审批文档化 + 审批 UI 卡片（todo P1）的交互规格：per-call 人审 = can_use_tool 的回调形态 |
| 4 | **waitForEvent 挂起原语命名**：等待外部事件=一等 API，事件名/超时/兜底是参数 | Inngest steps（v1.60.0 README 实证） | approval_gate/form_slot 统一挂起语义的事件名规范（suspend_reason 已有，补「恢复事件名」约定，供审计与测试断言） |
| 5 | **节点级 retry policy 字段**：per-step 重试次数/退避可配置是 durable 引擎标配 | Temporal v1.33.0 / Inngest v1.60.0 | workflow DSL 节点增 `retry_policy` 可选字段（阶段二顺手项；与「失败步永不重放为成功」不冲突——重试发生在一journal 步内部） |
| 6 | **skill 级 eval 工具形态**：skill-bank audit + evaluation 工具（skill 是否退化可测） | `@firstpick/pi-package-skill-lifecycle` 0.2.3（npm 描述） | task-workflow-bots §9.8「稳定 workflow 退化为 skill」的机械化判定入口：skill 沉淀后带 eval 场景，复用 eval-gate 门禁模式 |

## 四、仅参考清单（为什么不用/不装）

| # | 项 | 为什么只参考 |
|---|---|---|
| 1 | PocketFlow 整框架 | 100 行 Graph 抽象与星环 workflow 引擎重叠，且无持久化/审批/预算（P8：不养第二引擎）；其价值是印证「图抽象本身极廉价」——星环引擎的复杂度全在 journal/审批/幂等，不在图 |
| 2 | LangGraph 引入 | 维持 task-workflow-bots §7.1 裁决不变（双引擎互搏 / 多租户 RBAC 缺失 / P6 协议主权 / 上游破坏性变更）；本次实拉无新版本变化（1.3.6 与 01-01 持平），无推翻裁决的新事实 |
| 3 | OpenAI Agents SDK / claude-agent-sdk 引入 | 执行内核与星环 AgentRunner 重复且绑自有 provider/CLI；只借设计（handoff 语义 01-01 已收、sessions、permissions 评估序） |
| 4 | AutoGen（microsoft/autogen） | **已归档**（API archived=true，终版 2025-09-30，最后 push 2026-11-12）——引它=引废弃 API（P10 的活案例）；社区分叉 AG2（5,162★）活跃但定位开发者会话编排，与业务 RBAC 需求不合 |
| 5 | Microsoft Agent Framework | 观察项：AutoGen+SK 官方继任，README 自带 checkpointing/human-in-the-loop/time-travel，但当前仅 578★、1.29.0——等它沉淀一年再评估；migration guide 的存在（from-autogen/from-semantic-kernel）本身印证「框架合并=破坏面」 |
| 6 | Temporal / Inngest / Restate 服务引入 | 自研引擎裁决不变（task-workflow-bots §9.2）：三者都要求常驻服务（Temporal 多组件、Inngest 平台、Restate 单二进制），星环「引擎进 webchat 进程 + 状态进 db.py」不需要额外常驻面；设计点分别已收进 §三-4/5 |
| 7 | `@yandy0725/pi-sandbox`、`pi-sub-agent`、`pi-plan-task` 等 pi 第三方包 | 不安装：01-01 评审的第三方包纪律（锁精确版本 + npm/GitHub 一致性比对）成本高于自研收益；沙箱包只取语义清单（§三-1） |

## 五、风险与结论

### 5.1 星环设计被生态新做法挑战的点

1. **「不做强沙箱」的中间态被 pi 生态追平**：`@yandy0725/pi-sandbox` 证明 bwrap/landlock/seatbelt
   一档沙箱已是独立可复用形态（workspace 可写、fail-closed），比星环路线图上的 Docker 档更轻。
   v62 之后 selfiter pi 后端在宿主 worktree 全权限运行（v62 规格风险自认「无容器边界」），
   OS 原语一档恰好补这个缺口。
2. **现场（persona/state）与恢复语义未显式钉住**：claude-agent-sdk 用 prompt snapshot 解决
   「恢复后语境漂移」；星环 `refresh_bot_state` 每轮重算 + workflow 实例恢复时未钉住 persona/state
   ——长挂起实例恢复后行为可能随现场漂移，与「恢复重放不能换输入」（版本钉住）的精神不一致。
3. **框架归档速度是真实风险**：AutoGen 从 62k★ 到归档约一年（终版 2025-09-30 → 归档）；
   `badlogic/pi-mono` 也在本次实拉中发现已迁仓 `earendil-works/pi`。星环唯一深度外置引擎是 pi
   （130,990★，活跃），v62 切 pi 后端加深单点依赖——P6 的 ProviderBackend/SandboxRunner 协议
   和 pi 锁版本是现有护栏，但「pi breaking change 监控」应成为常规巡检项。

### 5.2 下次迭代的 3 个建议

1. **SandboxRunner 增设 LocalHardenedRunner（OS 原语档）**：借 §三-1 语义清单出设计稿
   （bwrap/seatbelt 最小集、fail-closed 语义、in/out 目录语义兼容），优先服务于 v62 selfiter
   pi 后端与 bot 脚本执行两个面；比 Docker 档便宜（P8），协议层零改动（P6）。
2. **persona_snapshot 随 scope_snapshot 同层持久化 + DSL 节点级 retry_policy**：阶段二顺手项——
   实例冻结时多钉一份 persona+state 哈希（恢复时若现场已变，按快照执行或显式告警，P2 如实呈现）；
   节点 retry_policy 与「失败步永不重放为成功」的边界写进 DSL 文档。
3. **依赖巡检门禁**：把「引用的框架/库是否归档/迁仓/改协议」加进评审进程的机械检查清单——
   本次 AutoGen 归档与 pi 迁仓都是实拉才发现；文档引用一律带实拉日期（本报告及 01-01 报告已照此执行）。

### 5.3 结论

两周增量扫描未出现推翻星环既有裁决的新事实：自研 workflow 引擎（01-01 裁决）、不引 LangGraph、
会话内编排与平台级分层均被最新数据再次支持——workflow 相关框架版本全部持平（LangGraph 1.3.6、
Mastra 1.91.0、CrewAI 1.15.56 均与 01-01 相同）。生态变化集中在三处：pi 包生态长出沙箱/审批/
观测独立包（星环应只取语义不装包）、AutoGen→Agent Framework 的官方换血（选型警示）、
durable execution 的 step 级原语（waitForEvent/retry policy）进一步标配化（两处 DSL 顺手项）。
星环在多租户 RBAC/审计、定义级 eval 门禁、审批态持久化三个维度仍无生态对手；落后面收窄为
执行沙箱档位与节点级重试配置，均有低成本借用路径。

## 附：拉取异常与处置（P2 如实记录）

- `badlogic/pi-mono` → GitHub API 301，跟随重定向到 `earendil-works/pi`（成功）；
- `PocketFlow-Framework/PocketFlow` → 404，正确仓库为 `The-Pocket/PocketFlow`（已换用）；
- The-Pocket/PocketFlow 无 GitHub release（releases/latest 404）——版本栏如实标「无 release」，
  活跃度以最后 push 2026-07-26 表述；
- `@gtrabanco/pi-agentic-workflow` 首次拉 latest 端点连接被重置，重试整包 packument 成功；
- microsoft/autogen 的 archived 状态、LangGraph 子包 release、PyPI/npm 发布时间均为 2027-01-02
  实拉；未使用任何训练记忆数据填表。

> 版本快照：本报告基于 2027-01-02 实拉数据；一切选型引用须重核当日版本。
