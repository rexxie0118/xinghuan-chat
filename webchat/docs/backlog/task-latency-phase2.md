# 任务：RAG 延迟优化二阶段——flush + 组句流式 + 跨库并行

> 实测（生产，李悝变法查询，总 8.3s）：检索+装配 2.6s（5 库串行）、组句 LLM 2-12s、
> 接地判定 1-3s、**SSE 阶段事件被攒到最后一次性 flush**（用户前 8s 全白屏，连"正在检索"
> 都看不到）。目标：首字 ≤3.5s、过程逐事件可见、总时长 8s 内。

## 改造内容

1. **SSE 逐事件 flush**：所有 status/trace 阶段事件产生即推（每个事件独立 flush，
   ≤100ms 内到达客户端）。检查 StreamingResponse 生成器里所有 yield 点的缓冲
   （中间件/代理压缩也可能缓冲——如 GZipMiddleware 需要对 text/event-stream 跳过）。
2. **组句流式输出**：
   - `_llm_answer` 的 LLM 调用改为流式（DeepSeek stream=true），生成的句子
     以 `answer_delta` SSE 事件实时下发
   - 完整文本生成后跑接地判定（现状不变），最终**带标记版本**以 `answer_final`
     事件下发并持久化到 messages 表（客户端收到 answer_final 后替换显示）
   - answer_end 事件保留（含 citations/confidence/grounding report）
   - 接地判定期间可发 status("接地校验") 让用户知道在做什么
3. **跨库并行检索**：MultiKnowledgeService 的逐 KB 串行 retrieve 改 ThreadPoolExecutor
   （max_workers=4），各库结果仍走现有 RRF 融合 + blend 排序（逻辑不变，只是并行取数）。
   线程安全注意：每 KB 独立连接 ✓；Retriever 池 pop/bind 已有锁 ✓；fastembed ONNX
   session 并发 Run 需验证（若不安全则在 embedder 内加锁串行——编码本身 ~300ms，
   5 库共享一次编码结果即可：先编码一次查询向量，各库复用，别重复编码）。
4. **顺手小项**（同分支内做）：
   - 查询向量进程内 LRU 缓存（同问题 5 库共享，已在 3 中覆盖；额外缓存命中 0 成本）
   - `live` 模式下的 rag 直答启用语义缓存（answer-v2 键已有版本化，安全）

## 边界

- 不动检索算法/融合公式/路由信号；不动 memory/curator/selfiter/pi_agent 的逻辑
  （pi_agent.py 若需透传流式事件只加不动语义）
- webchat/static/app.js 需处理 answer_delta / answer_final（新事件类型），保留
  旧事件兼容（老客户端只收 answer_end 仍工作）
- messages 表持久化的最终答案 = 接地标记后版本（与现在一致）

## 验收

1. SSE 事件逐个到达：每个阶段事件与下一个间隔 <100ms（脚本实测打印时间戳进交付说明）
2. 首字（首个 answer_delta）≤3.5s；总时长（answer_final）≤8s（生产 PG + fastembed，
   商鞅变法/春秋战国类问题实测数字进交付说明）
3. 接地标记仍生效：supported_ratio 照常进 audit；answer_final 含标记版本
4. 跨库检索 ≤1.2s（5 库 all 模式，冷连接除外）
5. evals v2：hit_rate ≥0.90、弃答 1.0 不回退；全套测试绿（用 webchat/kb.config.test.json：
   WEBCHAT_KB_CONFIG + KB_CONFIG 两个 env）+ secret scan 0；主仓库保持干净
6. 交付说明：前后时间线对比（旧 8.3s 一次性 vs 新逐事件时间线）、app.js 事件兼容说明

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）；服务 plist 的
  WEBCHAT_KB_CONFIG 指向 webchat/kb.config.local.json（生产配置，勿改 kind 与
  chat_model——deepseek-flash + openai-compatible 是刚修好的，别动）
- fastembed 模型已缓存；需下载时 HF_ENDPOINT=https://hf-mirror.com
- 嵌套 selfiter 门控超时已调到 2400s；套件 ~20-30 分钟
