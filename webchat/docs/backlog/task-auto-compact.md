# 任务：auto_compact——长会话自动压缩防线（S3 欠账）

> 问题：history_recent 随对话轮数线性增长（实测 5 轮即 804 tokens），50+ 轮的长会话
> 会把上下文预算挤爆、延迟上涨、早期事实被截断丢失。Claude Code 式的 auto_compact
> 是被验证的解法：超阈值时把较旧的轮次滚动压缩为摘要，保留最近 K 轮原文。
> 基建现状：memory 栈已有 conversation_summaries（L1 会话目录）与 session_state
> （facts/topic/frozen snapshot）——复用它们，不要新建平行机制。

## 交付

1. **压缩触发器**（kb/context_assembler.py 的 history_recent 取数路径）：
   - 装配时统计 history tokens；超过阈值（默认 1200，可配
     `history_compact_threshold`）触发压缩
   - 压缩对象：除最近 K 轮（默认 6 轮，可配）之外的更早轮次
2. **滚动摘要**（webchat/conversation_compact.py 新模块或复用 conversation_summaries）：
   - 摘要合并策略：旧摘要 + 新增轮次 → 单次 LLM 调用生成新摘要（DeepSeek，
     max_tokens ~300）；摘要需保留：人物/数字/日期/决定/未决问题
   - 持久化：per-conversation 存（复用 session_state 或 conversation_summaries 表），
     幂等：同批轮次不重复压缩（记录已压缩到哪条 message id——水位线）
   - LLM 失败→本次退化为"硬截断"（保留最近 K 轮 + 旧摘要原样），绝不阻塞回答
3. **装配输出**：压缩后 history_recent 区块 = 「[早期摘要] ... + 最近 K 轮原文」，
   预算控制在阈值内；trace/装配报告标注 compacted=true 与压缩前后 token 数
4. **配置**：kb.config（base+local）增加 history_compact 阈值与 K 轮数；
   测试配置 webchat/kb.config.test.json 同步

## 边界

- 不动检索/融合/接地/答案生成；不动 memory 的 L0/L2 与 curator 逻辑
- 压缩只影响 history_recent 区块；session_state 与 frozen snapshot 机制不变
- 单测用 mock provider，不真调 DeepSeek

## 验收

1. 合成 60 轮长会话（脚本造：前 50 轮含具体事实如"预算 5 万/负责人林晓"）→
   装配 history_recent tokens ≤ 阈值+10%；摘要中保留早期事实；最近 6 轮原文完整
2. 水位线幂等：同一会话重复装配不重复压缩；新消息到达后增量压缩
3. LLM 失败路径：mock 异常时退化为截断，回答照常产生
4. 短会话（<阈值）行为与 main 完全一致（零回归面）
5. evals v2：hit_rate 与弃答不回退；全套测试绿（两个 KB env 指向
   webchat/kb.config.test.json）+ secret scan 0；主仓库保持干净
6. 交付说明：60 轮实验的压缩前后 tokens 对比、摘要样例、延迟影响

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）；生产 local 配置勿动 kind/chat_model
- 套件 ~20-30 分钟（嵌套门控 2400s）；fastembed 模型已缓存
