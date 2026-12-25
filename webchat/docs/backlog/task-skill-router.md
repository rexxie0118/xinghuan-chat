# 任务：Router + Skill 架构——问题自动匹配技能并注入执行

> 现状：skill 基建已存在（skills_registry 表、agent_defs kind=skill、_run_imported
> 执行路径、每部门默认 Prompt Skill），但 skill 只能用户手动选择（payload.agent_id）。
> 本任务让**路由器自动匹配 skill**：问题命中领域技能 → 指令注入回答流程。
> 设计哲学与信号路由一致：规则/嵌入匹配零额外 LLM 成本，匹配是"装饰"不覆盖 tier。

## 交付

1. **技能匹配器**（webchat/skill_router.py 新模块）：
   - 输入：问题 + 会话上下文；数据源：kind=skill 且启用的 agents/skills（复用现有
     存取 API），描述/触发词来自 skill 的 name + description + markdown 首段
   - 两级匹配：(a) 关键词/触发词包含（快速短路）；(b) 描述嵌入相似度
     （fastembed 编码一次问题，skill 描述向量进程内缓存，阈值 ~0.45）
   - 输出：最佳技能（id/name/score）或 None；多技能命中取最高分
   - 预算：匹配全程 ≤50ms（描述向量启动时预编码缓存）
2. **路由决策扩展**（route_tier.py）：decision 增加键 `skill_match`；
   signals 增加同名字段；audit tier_route 事件照常记录。**skill 不改变 tier**——
   它是回答方式的增强，不是路由目标切换。
3. **执行路径**：
   - mode=rag + 命中 skill：build_prompt 新增「领域规程（Skill 指令）」区块——
     指令明确标注"以下为技能规程，优先级高于常识但低于文档证据；不得为其编造 [n] 引用"；
     回答仍走生成式流式路径
   - mode=agent + 命中 skill：走现有 _run_imported（imported_agent=该 skill），
     等价于用户手动选了它
   - trace 新步骤「技能匹配」：显示命中技能与分数（未命中显示"无匹配技能"）
4. **管理面**：现有 agent/skill 列表/启停端点若不含 kind=skill 的路由可见性则补齐
   （GET /api/agents 类端点确认 skill 可列出、enabled 可切换；不新建表）
5. **默认技能落地**：agent_defs 的每部门默认 Prompt Skill 保持为首批可路由技能；
   用 1 个部门技能做端到端验收样例

## 边界

- 不动检索/融合/接地；不动 memory/curator/selfiter/pi_agent 逻辑
- skill 指令注入只进 prompt 组装（kb/answer.py build_prompt），不改 SYSTEM_PROMPT 主体
- 匹配失败/无启用技能时行为与现状完全一致（零回归面）

## 验收

1. 端到端样例：启用某部门 skill（含明确规程，如"回答报销问题必须先说明审批链"）→
   问报销问题 → trace 显示「技能匹配」命中 → 回答遵循规程且带文档引用 [n]
   （真实样例进交付说明）
2. 未命中问题与禁用 skill 时：行为与 main 完全一致（trace 显示无匹配）
3. 匹配耗时 ≤50ms（含嵌入，进程内计时进交付说明）
4. evals v2：hit_rate ≥0.90、弃答 1.0 不回退；全套测试绿
   （WEBCHAT_KB_CONFIG + KB_CONFIG 指向 webchat/kb.config.test.json）+ secret scan 0
5. 交付说明：匹配器设计、trace 样例、skill 注入样例、全套测试数

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）
- 生产配置 webchat/kb.config.local.json（provider=openai-compatible/deepseek-flash）
  勿动；套件用 webchat/kb.config.test.json（两个 env）
- fastembed 模型已缓存；套件 ~20-30 分钟（嵌套门控 2400s）
