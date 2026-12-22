# 任务：ContextAssembler——按任务取材的统一上下文组装器

> 定位：收口任务。**依赖：memory-l2 合并后启动**（重构面 agent.py 与 L2 worker 的检索管线
> 重叠，避免并行冲突；L1 落地后作为新来源挂载即可）。
> 现状：`kb/context_budget.py` 的预算原语成熟（fit_sections/fit_messages/BudgetReport），
> 但"取材决策"散落三处：agent.py 硬编码 if 链、mini `_evidence_block`（无记忆无历史）、
> pi prompt_blocks（格式另算）。三消费方对同一份材料的裁剪/优先级/格式各写一套。

## 目标

1. `kb/context_assembler.py`：`ContextAssembler(settings, kb, memory_store, …)`——
   - **来源注册表**：每个来源 = {fetcher, 默认优先级, label}；初期注册五个：
     `kb_evidence`(p1) / `user_memory`(p2, 用 get_preference+recall) / `history_recent`(p3) /
     `graph`(p4) / `memory_l1`+`history_l2`（占位，来源落地后挂载）
   - **会话状态层（写穿缓存）**：立即生效的用户要求（"以后叫我X"/"用简洁回答"）——
     同步写入会话状态（当轮立即生效），持久化到 user_memories 由 Curator 异步完成；
     会话开始时状态从持久层播种（recall/get_preference），持久化失败仅本会话有效且可重试。
   - **按任务路由**（三条主干规则，可叠加，命中多条则多源提权）：
     | 规则 | 触发信号 | 动作 |
     |---|---|---|
     | ① 连续对话 | 同会话追问 / 指代词（它/这个/上面）/ 短问句 | **优先加载近期上下文和状态**：history_recent 提至 p1，携带会话状态（已确认事实/当前主题/**立即生效偏好**） |
     | ② 涉及用户偏好 | 偏好词（我喜欢/以后/叫我）/ 风格类问句（简洁/详细） | **查询画像**：user_memory(L0 结构化维度) + 画像摘要提至 p1-p2 |
     | ③ 需要回顾历史 | 时间词（上次/之前/上周/那天）/ 事件回溯类问句 | **触发长期情景记忆检索**：memory_l1(目录)+history_l2(原始检索) 提至 p2，必要时降 KB 优先级 |
     默认（无信号）→ KB 优先；多规则命中时各源按 boosted 优先级并存，由预算裁剪。
   - **输出**：`assemble(question, *, mode, user, history) -> AssembledContext`——
     sections 文本 + BudgetReport（各来源 token 占用、丢弃清单）+ 命中的来源清单
2. 三消费方迁移到统一组装器（行为保持）：
   - agent.py RAG/mini 路径：删除内嵌 if 链
   - mini_agent：`_evidence_block` 改为调 assembler（**mini 首次获得记忆与历史**）
   - pi prompt_blocks：格式对齐（pi 的 prompt 由此统一生成）
3. **审计**：BudgetReport 进 audit/轨迹（回答可追溯"模型看到了什么、丢了什么"）。

## 边界

- 不改各来源的内部实现（KB 检索、recall 本体不动，只动"调用与装配"）。
- fit_sections/fit_messages 原语复用，不重写预算逻辑。
- 每消费方迁移一个 commit，行为差异用测试锁定。

## 验收

- mini 路径注入记忆与历史（新增用例证明 mini 上下文含 L0）
- 路由信号生效：时间词 query 的组装结果含 history_l2/l1 段（≥2 用例）
- BudgetReport 落 audit ≥1 用例
- 迁移后全套测试绿（三消费方行为回归锁定）；secret scan 0

## 补充 A：Frozen Snapshot（Prompt 前缀稳定，来源 Hermes Agent）

实测：pi 会话缓存命中 92-97%——但写穿模式每次偏好变更都会改 prompt 前缀 → 缓存全断。
- 核心记忆（L0 结构化维度 + 画像摘要）渲染为**稳定前缀快照**（versioned）；
- 快照变更不重建前缀，而是通过**增量上下文消息**同步（"用户偏好已更新：language=zh"）；
- 累积超过阈值才重建快照（重建后新缓存前缀重新预热）；
- 会话开始播种时优先复用与持久层版本匹配的既有快照。

## 补充 B：记忆工具集（agent 自主检索，三件套）

- `memory_search(q)`：检索相关记忆（走 assembler 的可见性与预算）。
- `memory_read(id)`：读取指定记忆全文 + 溯源（evidence/来源会话）。
- `session_search(q)`：检索历史会话原始证据（复用 L2 的 /api/history/search）。
- 支持多轮查询与证据回溯；**检索预算**（每次回答的检索调用次数/token 上限）。
- 暴露方式：pi 容器经 localhost 回调（scoped 短令牌，仅此三端点）；RAG 路径由 assembler 代查。
- 相关性与可信度分离：召回结果附 importance/confidence/来源类别，由模型按任务判断适用性。
