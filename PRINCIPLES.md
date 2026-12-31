# Design Principles · 星环 Chat

这个项目的持久决策规则，按优先级排列。两条原则冲突时，排在前面的赢。
Agent 在任何权衡上提方案前，先读本文件。对本文件的修改须经人工批准。

## P1 — 安全与隔离优先（最小权限、默认拒绝）

**Rule:** 当便利性与安全边界（数据隔离、密钥、任意代码执行）冲突时，选安全边界。
**Because:** 多租户企业产品 + 执行用户上传的脚本；一次泄密或越权不可逆，事后补救不如事前拦截。
**Example:** 跨库检索的「全部」模式「可见性 = 权限，绝不放宽」；vault 工具加 path-escape 守卫；密钥不进 git/文档，提交前 secret scan 必须为 0。

## P2 — 诚实优先于讨好（有据则引，无据则弃答，绝不编造）

**Rule:** 当「给出一个自信、完整的回答」与「有据可查 / 诚实说明不知道」冲突时，选后者。
**Because:** 企业知识库问答里，一条看似专业但错误的答案比「我不知道」危害大得多；弃答率本身是质量指标。
**Example:** HR 问题被路由到产品库时 GLM 诚实弃答而非编造；回答必须带真实 `[n]` 引用，通用知识明确标注「非知识库结论」。

## P3 — 零回归优先（改动必须以既有评测/测试全绿为门禁）

**Rule:** 当「快速落地新功能」与「保持既有行为不变」冲突时，选保持既有行为；任何改动须过全套测试 + evals 前后对比。
**Because:** 单人维护 + 自主迭代闭环，176 项测试与 evals 基线是 agent 无人值守工作的唯一安全网。
**Example:** skill-router 未命中时「零回归面」；跨库检索不改单库语义；每个 backlog 任务验收都含「全套 unittest 绿 + evals 前后对比 + secret scan 0」。

## P4 — 软失败优先于阻断（任何依赖失败都降级，回答必须完成）

**Rule:** 当上游依赖（LLM、embedder、搜索、压缩）失败或超时时，选降级兜底产出可用回答，绝不阻塞或崩溃聊天主流程。
**Because:** 延迟与可用性即体验；一个降级但能用的回答好过一个永不出现的完美回答。
**Example:** LLM 503 → 保留 RRF 原序；auto-compact 的 LLM 失败 → 硬截断；搜索源未配置 → 优雅跳过并记 audit。

## P5 — 原样真相层优先（append-only，删除用 tombstone，派生不覆盖原始）

**Rule:** 当「清理/合并/压缩」与「保留原始记录」冲突时，保留原始记录；原始日志是只可追加的真相层，删除只做 tombstone，派生数据不覆盖原始。
**Because:** 摘要、记忆、画像都可能归纳错；原始记录是唯一可审计、可重建的依据，一旦覆盖或删除就永久失去。
**Example:** Curator 永不修改/删除 L2 原始日志；记忆 supersede 只置 valid_to 不覆盖；删除走 tombstone（立即阻断 + 异步清理派生）。

## P6 — 接口先行（先定稳定协议，再在边界内优化）

**Rule:** 当「为眼前一处实现写死」与「定义一个可替换的稳定接口」冲突时，选稳定接口；只面向协议编程，优化在边界之内。
**Because:** 路线图反复换引擎（subprocess→Docker/K8s、mock→fastembed、GLM→DeepSeek、SQLite→PG）；冻结协议让每次替换成为 drop-in。
**Example:** SandboxRunner 协议使 AgentRunner 永不直接调 subprocess；执行池的 TaskMessage/EventRecord 协议一次定死。

## P7 — 先度量后合并（改质量/延迟，必须有前后数据，不凭感觉）

**Rule:** 当「宣称更好」与「有前后测量数据」冲突时，选有数据；影响检索质量或延迟的改动以 evals 前后对比 / P95 为验收标准。
**Because:** 自主迭代闭环按可测量结果门禁；hit_rate / MRR / abstention 是项目的记分牌，感觉会骗人。
**Example:** 每次 RAG 改动以 evals v2 前后对比为准；latency phase-2 要求记录首字 ≤3.5s / 总时长 ≤8s 的实测 P95。

## P8 — 最低够用引擎 + 成本护栏（能用便宜档就不用贵档，升级只在信号要求时）

**Rule:** 当「功能富余」与「成本/配额预算」冲突时，选成本预算；路由用最便宜能胜任的引擎，只有信号要求才升级，一切 LLM/自主路径有 token 配额。
**Because:** DeepSeek 余额有限且 selfiter 自主持续消耗；简单 KB 问题走 mini 是约 7 倍成本浪费。
**Example:** 信号路由把简单 KB 问题送直答而非 mini；mini 只在步数/token 闸门触发才升级 pi；selfiter 有 task + 24h 双层预算。

## P9 — 状态外置与幂等恢复（进程可死，任务不丢，重跑不重复）

**Rule:** 当「把任务状态/进度放在进程内存」与「放在进程外可恢复的存储」冲突时，选进程外；一切副作用（写消息、写文件、外部调用）必须可幂等重放，恢复必须从 checkpoint 续跑而不是从头重跑。
**Because:** Worker / 服务崩溃是常态而非异常；租约到期重投后从头重跑会重烧 LLM token 并产生重复消息，用户可见且不可逆。
**Example:** Redis 队列 lease + requeue_expired + 死信；run_checkpoints 四阶段（rag/pipeline/sandbox/final）续跑；消息写 jobmsg-{job_id} 确定性 id 幂等；record_run ON CONFLICT upsert；容器 workspace checkpoint/restore。

## P10 — 设计先查生态（时效敏感选型必须用 agent-reach 拉最新高星实现）

**Rule:** 当「凭模型训练记忆做技术选型/架构设计」与「先用 agent-reach 搜索 GitHub/npm 最新高星实现作对照」冲突时，选先搜索；涉及时效敏感领域（agent 框架、协议、库、模型生态）的设计文档必须附「参考实现评审」——流行度证据（stars/版本/最近发布）+ 值得抄的点；训练记忆只作线索，不作结论。
**Because:** LLM 训练数据滞后数月到一年以上，agent 领域半年一大变（LangGraph 迭代、A2A 入 Linux 基金会、pi 包生态从零到活跃均发生在训练截止后）；凭记忆选型会漏掉新标准、沿用已废弃 API、重复造已有的轮子。
**Example:** 它会打回「直接按记忆写 LangGraph 集成方案」——必须先拉最新 release/对比再下结论；task-context-tree-graph.md 的「参考实现评审（已拉取原文）」表就是既定格式。

## Changelog

- 2027-01-01 — 增加 P10 设计先查生态（Rex 指定）：时效敏感选型必须用 agent-reach 拉最新高星实现作「参考实现评审」，训练记忆只作线索。
- 2026-12-30 — 增加 P9（Rex 已确认）：证据为 jobs.py 租约/死信、run_checkpoints 四阶段续跑、jobmsg-{job_id} 幂等写、record_run upsert、container checkpoint；P3 示例更新为「全套 unittest 绿 + evals 前后对比」（原固定数字 176 已过时）。
- 2026-12-30 — 初版，由 HANDOFF.md / backlog 任务 / README 与 git 历史中的重复决策提炼，Rex 已确认。
