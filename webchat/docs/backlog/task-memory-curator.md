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
   - **写穿回填（write-behind）**：会话状态层的"立即生效偏好"由 Curator 负责异步持久化
     到 user_memories（幂等：按 message_id 记账防重复），持久化成功后才从会话状态降级
     为"持久层已覆盖"；失败保留在会话状态并重试。
4. **预算护栏**：每次整理的 LLM 调用有 token 上限（复用 TokenBudget）；
   超限 → 只处理最高 importance 候选，其余放弃（记录 skipped）。
5. **失败 soft**：Curator 任何异常只记日志/audit，不影响聊天主流程；
   未整理的会话留待下次触发（幂等：按 message_id 记账防重复整理）。

## 边界

- 不新增存储层（复用 user_memories + conversation_summaries + 审计）。
- 不改 remember()/recall() 语义（Curator 是它们的异步调用方）。
- L2/messages 表零接触。

## 验收

- 管线五步各有 fake 单测（≥8 用例）：分类、路由、结构化、判重、超弛、预算截断、幂等、失败 soft
- 端到端：一段含"记住类偏好 + 关键命令 + 闲聊"的会话 → Curator 后
  L0 出现带维度的新记忆、L1 锚点补充、闲聊未入库、原始日志一字未动
- Curator 崩溃时聊天主流程零影响（注入故障演练）
- 全套测试绿 + secret scan 0
