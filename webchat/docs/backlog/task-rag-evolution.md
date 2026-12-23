# 任务：RAG 演进第一波——Corrective 回路 + 重排序（P1+P2）

> 度量仪器：evals v2（126 用例，基线 hit_rate 0.692 / MRR 0.625 / personal 0.55 /
> abstention 0.833，报告 docs/evals/baseline-v2.json）。
> 本任务的一切验收以 evals v2 前后对比为准。
> 纪律：分支 worker/rag-evolution（基于 origin/main）。

## P2 重排序（先做，P1 依赖它的排序质量）

在 RRF 三路融合之后：
1. 取融合 top-20 → 便宜模型 **pointwise 重排**（每块打相关性分 0-10，JSON 输出）→ 按分排序取 top-6 注入。
2. 失败 soft：LLM 失败/超时 → 保留 RRF 原序（不阻塞）。
3. 开关：`WEBCHAT_RAG_RERANK=1`（默认开）；`WEBCHAT_RAG_RERANK_TOP_N=20`。
4. 上下文装配（ContextAssembler 的 kb_evidence 来源）同步消费重排后的结果。

## P1 Corrective 回路

在检索之后、重排之前：
1. **证据评分**：便宜模型对 top-N 逐条判定 `relevant / marginal / irrelevant`（JSON）。
2. **纠错动作**（零 relevant 时触发，最多一轮）：
   a. 查询改写：LLM 基于原问题 + 低分证据的关键词重写查询（消歧/去停用/同义扩展）→ 重检一次；
   b. 重检后仍零 relevant → **降级 web 兜底**：调用现有 WebResearchService（web.search/research），
      结果作为「联网」证据类标注注入（与 KB 证据区分）；搜索 provider 未配置 → 优雅跳过并记 audit。
3. 开关：`WEBCHAT_RAG_CORRECTIVE=1`（默认开）；纠错轮数上限 1（防循环）。
4. audit：每次纠错记录（原查询/改写查询/评分分布/动作）到 audit_events。

## 边界

- 只动 kb/（retrieve/answer/context_assembler 的接入）、websearch.py（如需暴露 search 的可编程接口）、config.py、新文件、测试。
- 不动 pi_agent/selfiter/user_memory/记忆三层。
- 不改现有 evals_kb_cn / evals_v2 的评分语义（只允许"新增对比报告"）。

## 验收

1. evals v2 对比（同机同配置）：
   - 全局 hit_rate ≥ 0.75（基线 0.692）；personal ≥ 0.65（基线 0.55）
   - MRR ≥ 0.70（基线 0.625）
   - abstention ≥ 0.83（不回退）
2. 延迟：rerank+corrective 的 P95 增量 < 2.5s（记录前后 P95）
3. 失败注入：LLM 503/超时 → 优雅回退 RRF 原序（无异常外泄）
4. 对比报告存 docs/evals/rag-evolution-report.json（before/after 全字段）
5. 全套测试绿 + secret scan 0

## 验收流程

完成后 worker_done 汇报：分支、commit、before/after 对比 JSON、测试数。合并前 Rex 审阅对比报告。
