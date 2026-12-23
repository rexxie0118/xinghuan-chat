# 任务：信号路由——直答/agent 档的智能判定（mode 降级为覆盖）

> 背景：当前进入直答档的唯一判定是用户建会话/切换按钮选的 `mode`（静态路由键）。
> 缺口：agent 会话里的简单 KB 问题也走 mini（浪费 ~7x 成本）；rag 会话里需要执行
> 的任务无法升级。四个路由信号已全部就位（RAG 演进的证据评分、复杂度分类器、
> web_lookup 提权、执行动词检测），缺的只是消费它们的路由判定。
> 定位：小任务（路由函数 ~30 行 + 分派接线 + 测试）。可独立交付。

## 设计

1. `route_tier(question, assembled, complexity) -> "direct" | "agent"`：
   **进入直答档的条件（全部满足）**：
   - ① KB 检索有 relevant 证据（重排评分后 top 命中非空，RAG 演进的评分器）
   - ② 复杂度 = simple（分类器判定，无需多步/工具执行）
   - ③ 非时效/联网需求（ContextAssembler 的 web_lookup 未提权）
   - ④ 非执行动词（帮我跑/算/改/部署/创建 等动词不在问句中）
   任一不满足 → agent 档。
2. **mode 降级为覆盖开关**（语义细化）：
   - mode=rag → 强制直答档；若信号判定需要执行（②③④任一不满足）→ 直答回答 +
     顶部提示「此问题需要执行能力，建议切换 Agent 模式」（不静默失败）
   - mode=agent → 强制 agent 档（mini 起步）；即使四条件全满足也不降直答
     （agent 模式的价值就是可执行；简单问题 mini 1-2 步成本可接受）
3. 判定落 audit（event_type=tier_route：各信号值 + 判定结果 + mode 覆盖与否）。
4. UI 不变：Chat/Agent 按钮保留（即 mode 覆盖开关的入口）。

## 边界

- 不改 pi 分派逻辑（escalation/complex 路由不变）。
- 不改 ContextAssembler（信号已产出，本任务只消费）。
- smalltalk 规则优先级不变（仍最先短路）。

## 验收

- 四信号矩阵用例（≥8）：全满足→直答；各单条件不满足→agent；mode 覆盖两向
- rag 会话需执行任务 → 直答回答 + 切换提示（不静默失败）
- audit 落库；全套测试绿 + secret scan 0
