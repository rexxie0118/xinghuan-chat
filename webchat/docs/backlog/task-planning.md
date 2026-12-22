# 任务：规划层——复杂度路由（第一阶段）+ 显式 Planner（第二阶段）

> 定位：记忆栈收敛后的下一个大件。**依赖：程序性记忆（Skills）**——没有技能模板的
> Planner 是空转的；复杂度路由轻量版无依赖，可先行。
> 现状：意图理解只有轻量信号（smalltalk 过滤/followup 改写/三路由规则）；
> 拆解与路径规划缺失；pi 内部规划是黑盒不可控。

## 第一阶段：复杂度路由（轻量版，独立可交付）

1. `ClassifyComplexity(question, context) -> {simple | medium | complex}`：
   便宜模型单次调用（JSON 输出），判定维度：是否需要工具/多步/跨库/长时执行。
2. 路由：simple → RAG 直答或 mini 单步（现状不变）；medium → pi（现状，内部自规划）；
   complex → 走第二阶段 Planner（未上线前暂路由 medium 并打标，观察误判率）。
3. 与 escalation 关系：路由是事前分类，escalation 是事中纠错——两者并存，
   路由误判 medium 的复杂任务由 escalation 兜底。
4. 缓存：同会话相同意图不重复分类；分类结果进 audit（误判率可度量）。

验收：分类延迟 < 1s；simple 误判率（实际需要 pi 的被判 simple）< 5%（用历史会话回放验证）；
全套测试绿 + secret scan 0。

## 第二阶段：显式 Planner（复杂任务拆解与路径规划）

1. **Planner**（LLM，结构化输出）：complex 任务 → 子任务 DAG
   （节点 = 子任务描述 + 建议引擎 + 依赖边 + 并行度）；
   规划模板来自程序性记忆（同类任务的 SKILL.md 直接实例化为子任务骨架）。
2. **计划即工件**：plan 持久化（plan_id, 节点状态 pending/running/done/failed, 依赖）
   ——跟随写穿模式：状态变更同步可见（SSE「第 2/5 步：KB 迁移」），精化异步。
3. **执行编排**：DAG 拓扑序调度——无依赖的子任务并行 fan-out
   （单机内多 pi 会话 or Orca 编排 worker——两种执行后端都可插拔）；
   子任务按节点建议路由引擎。
4. **Replanning**：子任务失败 → 局部重规划（只重算受影响的下游），
   Curator Reflection 的经验反哺规划模板。
5. **聚合**：全部完成后 planner 汇总各子任务产出为最终交付（附各子任务轨迹引用）。

## 边界

- 不重复 pi 内部规划：medium 任务完全交给 pi，Planner 只处理 complex。
- 不做多轮交互式澄清（第一版：信息不足 → 一次性列出假设与缺口）。
- 深度限制：DAG 不超过 2 层嵌套（子任务不再拆解）。

## 验收

- 路由：回放验证误判率、延迟、缓存命中（第一阶段）
- Planner：给定一个真实 complex 任务（如"KB 路由优化 + 评测对比"）生成
  可执行 DAG 并跑通 ≥2 个子任务的并行执行（第二阶段端到端）
- 失败注入：子任务失败触发局部重规划，已完成子任务不重跑
- 全套测试绿 + secret scan 0
