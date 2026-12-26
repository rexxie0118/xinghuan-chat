# 任务：上下文树+图（DAG 摘要 + 支线图）——上下文管理 v2

> 前置：task-auto-compact.md 的 v1（扁平滚动摘要：触发器/水位线/持久化/预算/失败退化）
> 落地后，把它的"单条摘要"升级为**树（DAG）+ 图（支线/实体关系）**，并加按需回钻工具。
> 目标是 H-Mem / LCM 的完整形态：上下文有界、主线支线分明、任何细节都可按需还原。

## 参考实现评审（已拉取原文）

| 实现 | 核心机制 | 值得抄的 |
|---|---|---|
| **lossless-hermes-py** | 两趟压缩：leaf pass（原消息分块→depth0 摘要）→ condensed pass（同类摘要逐层合并 depth+1）；assembly = 最高层摘要 + fresh tail 原文；工具 lcm_grep/lcm_expand/lcm_describe 回钻 | 树结构、fresh tail 保护、incremental_max_depth、circuit_breaker（5 连败开闸 30 分钟）、fanout 配置（leaf_min_fanout 8 / condensed_min_fanout 4） |
| **hermes-lcm** | 同源 LCM；额外：source-aware lineage（摘要有来源谱系）、escalate（超长摘要降级 详细→要点→截断）、temporal rollups（日/周/月）、敏感模式脱敏、15 个检索工具 | 降级链（escalate）、来源谱系、脱敏 |
| **H-Mem**（arXiv 2605.15701） | temporal+semantic 树（短期记忆逐层演化为长期摘要）+ 同时构建实体知识图捕捉记忆间关系；检索混合树+图 | 树管时间演化、图管跨话题关系——**支线检测与跨支线连接** |
| **H-Mem+**（arXiv 2611.40299） | 候选同时来自 episode 摘要和原始对话窗口 → 本地 cross-encoder 重排 → 固定证据预算内打包 source turns；区分"候选缺失"和"预算省略" | 证据预算打包、摘要+原文双路候选 |

## 数据模型（新增表/结构，复用 v1 水位线与持久化）

`conversation_nodes`（PG 或现有 db，惰性建表）：
- `node_id`, `conversation_id`, `depth` (0=leaf), `kind` (leaf|condensed), `parent_id` (nullable)
- `child_ids` JSON（condensed 指向子节点；leaf 指向消息区间）
- `source_message_ids` 区间或列表（**谱系**：任何节点都能下钻回原文）
- `branch_id`（属于哪条支线；主线=branch 0）
- `summary_text`, `tokens`, `topic_label`, `entities` JSON（实体名列表，用于图连接）
- `covered_until_message_id`（水位线）
- `created_at`

`conversation_branches`：`branch_id`, `conversation_id`, `label`, `parent_branch_id`, `opened_at`, `last_active_at`, `status`（active|dormant）

## 交付

1. **树（DAG）两趟压缩**（webchat/context_tree.py 新模块）：
   - **leaf pass**：把 fresh tail 之外的未压缩消息按 token 预算分块（leaf_chunk_tokens 默认 800，
     leaf_min_fanout 默认 4 轮），LLM 摘要 → depth0 节点，记录来源消息谱系；保留
     人物/数字/日期/决定/未决问题
   - **condensed pass**：同 branch 同层节点凑够 condensed_min_fanout（默认 3）→ 合并摘要
     → depth+1 节点；每次装配最多提升 incremental_max_depth=1 层（控延迟）
   - **fresh tail**：最近 K 轮（默认 6）原文不压缩
   - 配置键放 kb.config（base+local+test 三份同步）
2. **支线检测与图**（对话主线/支线）：
   - 每条 user 消息用 fastembed 编码（已有本地模型），与当前支线 topic 向量比较；
     相似度低于阈值（~0.35）持续 2 轮 → 新支线；回到旧支线主题 → 切回（栈式）
   - 支线标签：LLM 摘要时产出短标签（≤12 字）；无 LLM 时取高频关键词
   - **跨支线实体边**：从摘要实体列表建图（共享实体 ≥1 → 边，权重=共享数）；
     装配时给出"其他支线一句话摘要 + 共享实体提示"
3. **装配（历史区块 -> 新格式）**：
   ```
   [主线摘要] 当前支线 path root→当前（最高层覆盖全史，紧凑）
   [支线] 其他支线各一行标签+一句话（dormant 的也一行；上限 5 条）
   [最近对话] fresh tail 原文（K 轮）
   ```
   预算控制沿用 v1 阈值；超限时 escalate（详细→要点→确定性截断）
4. **按需回钻工具**（脚本 + 模块，仿 xh-vault 惯例）：
   - `scripts/xh-ctx grep <query> [--conv id]`：在所有节点摘要+原文里搜（FTS/trgm）
   - `scripts/xh-ctx expand <node_id>`：把该摘要节点下钻到下一层/原文
   - `scripts/xh-ctx describe <node_id>`：节点元数据（深度/谱系/预算）
   - agent 工具白名单加一行；装配里放节点 id 引用（如 [N12]）供模型调用
5. **失败治理**（硬性）：
   - 连续 LLM 失败 5 次 → 熔断 30 分钟（退化为只保留已有摘要 + 硬截断），记审计
   - 摘要生成超时 30s 自动放弃本次；**任何压缩失败绝不能阻塞回答**
   - 幂等：水位线（covered_until_message_id）确保同批消息不重复压缩；新消息增量压缩
6. **脱敏**：摘要输入前剥离疑似密钥（`sk-…`/`password=` 等正则），避免摘要泄漏

## 与 pi 会话树的边界（重要）

pi 自己有持久会话树：session JSONL 用 id/parentId 组成可分支树；auto-compaction
（contextWindow - reserveTokens 触发，保留 keepRecentTokens 原文，追加 CompactionEntry）
+ 分支摘要（BranchSummaryEntry）。**禁止对 pi 会话二次压缩**：

- agent/pi 路径：pi session 拥有对话历史与压缩；星环给 pi 的 prompt 不带
  `history_recent`（已由 `include_history=False` 落实），只带 question / KB 证据 /
  图谱 / user_memory / 快照 / skill 规程
- 星环的树+图压缩只作用于 PG `messages` → RAG 直答 / mini / 审计（这些路径无状态）
- 分支语义：pi 的树是会话分支日志；星环 v2 的树是摘要层级 DAG + 话题支线图——
  两层各自演进，不互相改写；平台级 conversation L1 摘要保持引擎无关

## 边界

- 不动检索/融合/接地/答案生成；不改 kb/ 检索层；v1 的触发器与配置键升级复用
- 短会话（<阈值）行为与 main 完全一致（零回归面）
- 单测全用 mock provider，不真调 DeepSeek；测试配置 kb.config.test.json 同步新键

## 验收

1. **合成 60 轮双支线会话**（脚本造）：
   - 轮 1-20 主线"项目 A 预算 5 万/负责人林晓" → 轮 21-30 跑去聊"旅行/天气"（支线）
     → 轮 31-50 回主线补"决定周五交付" → 轮 51-60 支线 B"招聘"
   - 断言：识别出主线+2 支线；主线 path 摘要覆盖全史；fresh tail 最近 6 轮原文完整；
     历史区块 tokens ≤ 阈值+10%
   - 跨支线：问"林晓还负责什么"→ 摘要/图能连到支线 B 的相关句（或 ctx_grep 能召回）
2. 回钻工具：ctx-grep 命中旧事实；ctx-expand 从 depth1 节点下钻到原文句子；
   ctx-describe 输出深度/谱系
3. 幂等 + 熔断 + 超时：重复装配不重复摘要；mock 连续失败 → 熔断打开、回答照常
4. 短会话零回归（阈值下行为与 main 一致）
5. evals v2：hit_rate ≥0.90、弃答 1.0 不回退（用 kb.config.local 真实配置跑）
6. 全套测试绿（两 env 指向 webchat/kb.config.test.json）+ secret scan 0；主仓库干净
7. 交付说明：60 轮实验压缩前后 tokens/结构图、支线图样例、ctx 工具输出样例

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）；fastembed 模型已缓存
- 生产 local 配置 provider.kind=openai-compatible / chat_model=deepseek-flash 勿动
- 套件 ~20-30 分钟（嵌套门控 2400s）
- 若范围超限，按 1→2→3→4→5 的顺序分批交付，第一批（树+装配）必须完整可验收
