# 任务：RAG 答案生成式改造——组句回答取代碎片拼接

> 背景：检索层已达标（fastembed 0.92 召回 / 2-5s / 跨库正确），但答案层仍是 mock 时代的
> 补偿设计：抽取式组装器只输出 ≤2 句碎片 + 接地校验把 LLM 组好的答案按 0.85 阈值剁碎 +
> 纠错回路浪费延迟。检索准了之后，这些"胆怯策略"就是体验的敌人。
> 目标体验：问"商鞅变法的核心内容"得到 3-6 句带 [n] 引用的完整回答，不是残句。

## 改造内容

1. **生成式主路径**（kb/answer.py 或新模块）：
   - 输入：top-6 证据（含 kb_name/doc_title/citation）+ 问题 + 会话历史
   - 单次 LLM 调用组句：要求 3-6 句完整回答，引用标记 [n] 内联到句尾，
     证据不足的部分明说"知识库未覆盖"，禁止编造
   - 输出经过接地软校验：句子与证据相似度低于阈值的**加标记**（如"（模型扩展）"
     或 warning），**不删除**；完全无证据支撑的独立断言才降级
2. **抽取式降级为 fallback**：LLM 不可用/失败时才走 compose_extractive（保留现有实现）
3. **纠错回路下线**：kb.config*.json 确认 use_corrective=false（生产不跑 judge_and_score，
   代码保留）；use_rerank 维持 false
4. **弃答契约保持**：无相关证据 → 现有"通用知识"兜底与免责声明不变（evals 弃答 1.0 不能回退）
5. **语义缓存失效**：答案格式变更 → query_cache 缓存键加入 answer_version 常量（如 v2），
   避免旧碎片答案被缓存重放
6. **复杂度路由协同**：mode=rag 直答走生成式；复杂问题仍按现有信号路由进 agent 层（不动路由）

## 边界

- 不动检索/融合层（刚修复：fastembed + blend + policy family 门，全部保持）
- 不动 memory/curator/user_profile/pi_agent/selfiter
- grounding.py 改软模式，保留结构化输出（哪些句子被标记）
- 测试套件运行用 webchat/kb.config.test.json（mock 嵌入，套件才跑得动）——不要改它

## 验收

1. 生产式抽查（真实 PG + fastembed）：商鞅变法/百家争鸣/春秋战国/漕运 4 问，
   答案为 3 句以上完整组句 + [n] 引用 + 无知识库覆盖处明说；首字 ≤5s
2. evals v2：hit_rate ≥0.90、弃答 1.0、其他 KB 不回退；报告存 docs/evals/
3. 缓存：answer_version 进缓存键（改键后旧缓存自然失效）
4. 全套测试绿（用 webchat/kb.config.test.json 跑：WEBCHAT_KB_CONFIG + KB_CONFIG 指向它）+
   secret scan 0；主仓库保持干净（selfiter 门控要求）
5. 交付说明：前后答案对比样例（同问题 old vs new）、延迟对比、标记机制说明

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）
- fastembed 模型已缓存；若需下载设 HF_ENDPOINT=https://hf-mirror.com
- 全套测试 ~20 分钟（嵌套门控占大头），耐心等；嵌套 selfiter 门控要求主仓库无未提交改动
