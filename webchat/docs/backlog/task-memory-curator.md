# 任务：Memory Curator——后台记忆整理器（三层记忆的保养模块）

> 定位：依赖链末端（pref-dimensions → memory-l2 → memory-l1 → **本任务**）。
> 与 Bitter Lesson 的边界（必须写进实现注释）：**Curator 永不修改/删除/摘要化 L2 原始日志**
> ——它只维护 L0/L1 的结构、去重与增量。原始记录是 append-only 的真相层。
> 旗舰建议：让星环 `--backend pi` 自主实现——一个有长期记忆的 agent 为自己构建记忆整理器。

## 目标

1. `webchat/memory_curator.py`：`MemoryCurator(settings, memory_store, semantic_judge, …)`。
2. **触发**：会话 done 事件后异步入队（与 L1 同款惰性模式，无独立守护进程）；
   节流：每会话两次整理之间至少间隔 N 条新消息（防抖）。
3. **五步整理管线**（输入 = 本会话的 messages + 工具调用 + pi 轨迹引用）：
   - **Judge**：分段分类——`transient`（噪音）/ `session`（仅会话内有效）/ `longterm`
     （偏好、事实、任务、可复用结论）。用便宜模型 + JSON 输出 + max_tokens 短。
   - **Route**：longterm → L0（`remember()` 现有管线，带维度键）；L1 目录锚点补充
     （key_items 追加）；L2 无动作；KB 图谱不碰。
   - **Structure**：SPO + 维度键（复用 `_preference_dimension` 白名单）。
   - **Dedup**：LLMSemanticJudge 判重（跨维度不合并；同维度走超弛）。
   - **Increment**：超弛而非删除；触发画像惰性刷新（task-user-profile 的钩子）。
   - **Provenance（防召回反馈环）**：派生记忆继承原始来源类别；同源证据不叠加计数
     （hits 只反映检索频次，不作为证据强度；证据强度看独立来源数）。
   - **Reflection**：抽样回溯原始证据，检验既有记忆的归纳是否成立；发现偏差 → 修正或降级为候选。
   - **Promotion/Demotion**：证据充分且复用频繁 → 晋升核心层（进 L0 快照常驻）；
     长期未复用或证据不足 → 移出常驻（保留按需检索）。晋升看证据与需求，不看 hits。
   - **写穿回填（write-behind）：会话状态层的"立即生效偏好"由 Curator 负责异步持久化
     到 user_memories（幂等：按 message_id 记账防重复），持久化成功后才从会话状态降级
     为"持久层已覆盖"；失败保留在会话状态并重试。
4. **预算护栏**：每次整理的 LLM 调用有 token 上限（复用 TokenBudget）；
   超限 → 只处理最高 importance 候选，其余放弃（记录 skipped）。
5. **失败 soft**：Curator 任何异常只记日志/audit，不影响聊天主流程；
   未整理的会话留待下次触发（幂等：按 message_id 记账防重复整理）。

## 生命周期维护（sweep 模式：时间触发，与事件触发的整理互为补充）

背景：现有列已有原料（hits/last_used_at/valid_to/status=archived）但无任何时间驱动维护。

1. **TTL（临时事件过期）**：
   - user_memories 加 `expires_at` 列（owner 幂等迁移）；`kind=task` 的记忆默认
     TTL=30 天（完成后可立即过期），`kind=fact/preference` 永不过期（除非用户删除）。
   - Sweep 将过期行置 `status=archived`（软过期，可审计可恢复）。
2. **重复合并 sweep**：
   - 周期扫描同用户下相似度 0.85–0.90 区间的记忆对（写入时去重线以下的漏网之鱼），
     LLM 判重后合并：保留较早行，晚行 supersede 指向早行，**双方 evidence_snippet 都保留**。
3. **归档/删除策略**（阈值可配）：
   - active 且 hits=0 且 last_used_at < 90 天 → `status=archived`（可恢复）
   - archived 且 > 180 天 → 硬删除（audit 记录摘要，PIPL 用户主动删除 = 立即硬删且画像同步刷新）
4. **画像凭据与置信度**：
   - user_profile 每句画像声明必须携带：引用的记忆 id 列表 + **聚合置信度**
     （= 各来源 importance × confidence 的时间衰减加权）+ 低置信标记（< 0.5 的声明显式降级展示）。

Sweep 执行模式：跟随 Curator 异步队列（done 事件后顺带 + 每日一次全量 sweep），
同样失败 soft、幂等、预算节流。

## 边界

- 不新增存储层（复用 user_memories + conversation_summaries + 审计；仅 expires_at 一列迁移）。
- 不改 remember()/recall() 语义（Curator 是它们的异步调用方）。
- L2/messages 表零接触；硬删除仅限归档超期与用户主动删除两类，均需 audit。

## 验收

- 管线五步各有 fake 单测（≥8 用例）：分类、路由、结构化、判重、超弛、预算截断、幂等、失败 soft
- 端到端：一段含"记住类偏好 + 关键命令 + 闲聊"的会话 → Curator 后
  L0 出现带维度的新记忆、L1 锚点补充、闲聊未入库、原始日志一字未动
- Curator 崩溃时聊天主流程零影响（注入故障演练）
- 全套测试绿 + secret scan 0
