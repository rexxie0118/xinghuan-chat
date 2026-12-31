# Project Goals

星环 Chat 的成功度量：总体目标与子系统目标。每个目标都有指标、基线、目标值、护栏与测量方法；
排序即优先级。基线数字全部来自可复现的测量（末尾标注日期）。

## Project goals

### G1 — 知识库答案可信、可引用

- **Metric:** evals v2 的 hit_rate（120 个检索用例）与 abstention_accuracy（6 个弃答用例），以及 personal 库 hit_rate
- **Baseline:** hit_rate 0.9333、abstention_accuracy 1.0、personal 0.9125（2026-12-24，webchat/docs/evals/answer-composition-v2.json）；复跑 hit_rate 0.9417、abstention_accuracy 0.8333、personal 0.925（2026-12-30，webchat/docs/evals/baseline-v2.json）
- **Target:** hit_rate ≥ 0.90 且 abstention_accuracy = 1.0、personal ≥ 0.90（2027-01-31 前保持）
- **Guardrail:** 其他库 hit_rate ≥ 0.85；抽查 grounding_check 的 supported_ratio ≥ 0.9；全套 unittest 失败数 = 0
- **Method:** `WEBCHAT_KB_CONFIG=webchat/kb.config.local.json .venv/bin/python -m webchat.evals_v2 --report webchat/docs/evals/latest.json`（生产 PG + fastembed 环境）

### G2 — 回答完整、带引用、够快

- **Metric:** 独立会话抽查的完整组句比例（≥3 句且带 [n] 引用的回答占比）与 SSE 首字延迟（首个 answer_delta 到达时间）
- **Baseline:** 抽查 4/4 完整组句（5/6/6/6 句，grounding 1.0，2026-12-24，webchat/docs/evals/answer-composition-report.md）；首字 1.31–2.33s、端到端 2.56–3.87s（2026-12-24 实测）；检索 P50 185.3ms / P95 1245.2ms（2026-12-24，scripts/benchmark_retrieval_latency.py）
- **Target:** 抽查完整组句 4/4；首字 P95 ≤ 3.5s；端到端 P95 ≤ 8s（2027-01-31 前保持）
- **Guardrail:** hit_rate 不低于 0.90（即 G1 目标不得回退）
- **Method:** 对商鞅变法/百家争鸣/春秋战国/漕运四问开独立会话（生产 PG + fastembed + DeepSeek），记录每个 SSE 事件时间戳；检索基准用 `python scripts/benchmark_retrieval_latency.py --root webchat --runs 2`

### G3 — 自主迭代闭环可用

- **Metric:** 自迭代任务的门禁通过率（done 目录 job 的 ok=true 占比）与聊天触发 `/selfiter` 的入队响应时间
- **Baseline:** 夜间队列 3/3 成功（2026-12-22，curator-sweep、procedural-load、idle-recycle）；xh-time-weekday-tests 门禁 599 tests OK（2026-12-26，约 20 分钟）；`/selfiter` 入队响应 1.2s（2026-12-26 实测）
- **Target:** 低风险任务（文档、测试、配置类）门禁通过率 ≥ 80%；聊天触发入队响应 ≤ 2s（2027-02-28 前）
- **Guardrail:** 主仓库有未提交改动时拒绝运行（blocked）；默认不自动合并 main；合并前密钥扫描命中数 = 0
- **Method:** 汇总 `webchat/data/selfiter_queue/done/*.json` 的 ok 与 phase 字段；`python -m unittest webchat.tests.test_selfiter_queue -v`

### G4 — 工程质量门控

- **Metric:** 全套 unittest 的失败数（在干净主仓库上）与测试收集数
- **Baseline:** 全套 631 tests 收集（2026-12-29，其中 5 个嵌套 selfiter 门控因工作树被并发修改而报"有未提交改动"）；selfiter 门禁 599 tests OK / skipped 8（2026-12-26）
- **Target:** 干净主仓库上全套 unittest 0 failures、0 errors（2027-01-31 前）
- **Guardrail:** 提交前 `git show HEAD | grep -cE "sk-[a-f0-9]{20,}|PASSWORD=[^*'$]"` 必须为 0；主仓库必须干净才可跑 selfiter
- **Method:** `env -u WEBCHAT_DB_URL -u WEBCHAT_KB_DB_URL WEBCHAT_KB_CONFIG=webchat/kb.config.test.json KB_CONFIG=webchat/kb.config.test.json .venv/bin/python -m unittest discover -s webchat/tests -p "test_*.py"`

## Subsystem goals

### 检索 Retrieval（serves G1、G2）

- **Metric:** personal 库 evals hit_rate；单库检索 P50/P95 延迟（生产 PG + fastembed）
- **Baseline:** personal hit_rate 0.925（2026-12-30，baseline-v2.json）；personal 检索 P50 185.3ms / P95 1245.2ms（2026-12-24，scripts/benchmark_retrieval_latency.py）
- **Target:** personal hit_rate ≥ 0.90；单库检索 P50 ≤ 300ms（2027-01-31 前保持）
- **Guardrail:** 其他库 hit_rate ≥ 0.85；跨库 all 模式检索延迟 ≤ 1.2s
- **Method:** `.venv/bin/python -m webchat.evals_v2 --report webchat/docs/evals/latest.json` 与 `python scripts/benchmark_retrieval_latency.py --root webchat --runs 2`

### 答案与接地 Answer & Grounding（serves G2）

- **Metric:** 四问抽查的组句句数、引用条数、grounding supported_ratio
- **Baseline:** 4/4 组句（5/6/6/6 句）、grounding 1.0（2026-12-24，webchat/docs/evals/answer-composition-report.md）
- **Target:** 抽查 4/4 组句且每答 ≥2 条 [n] 引用、supported_ratio ≥ 0.9（2027-01-31 前保持）
- **Guardrail:** 无证据时走弃答而非通用知识兜底；abstention_accuracy = 1.0
- **Method:** 四问独立会话抽查（生产 PG + fastembed + DeepSeek）与 audit_events 中 grounding_check 的 supported_ratio 字段

### 上下文压缩 Context Compaction（serves G2）

- **Metric:** 60 条消息长会话装配后的 history_recent tokens（阈值 1200）与最近 6 轮原文保留情况
- **Baseline:** tokens_before 2200 → tokens_after 717，摘要已持久化（2026-12-26 生产 PG 实测）；单测 6 个用例
- **Target:** 压缩后 history_recent ≤ 1200 tokens（阈值 +10% 以内；即 ≤1320）且最近 6 轮原文完整；重复装配不重复调用 LLM
- **Guardrail:** 低于阈值的短会话行为与旧版一致；LLM 失败退化为硬截断且不阻塞回答
- **Method:** `python -m unittest webchat.tests.test_conversation_compact -v` 与 audit_events 的 context_assemble.history_compact 字段

### pi 引擎层 Pi Agent（serves G4）

- **Metric:** 危险命令拦截命中率；pi 事件审计覆盖率（tool_call、tool_result、agent_end 全部入 audit）
- **Baseline:** `sudo true` 被权限门拦截 1/1；echo 工具调用产生 3 条 pi_tool 审计（2026-12-26，生产 docker 容器实测）
- **Target:** 回归用例中危险命令与越界写 100% 拦截；每次 pi 运行写入对应 pi_tool 审计事件（2027-01-31 前保持）
- **Guardrail:** pi 相关 52 个测试保持全绿；pi 容器不挂载宿主仓库
- **Method:** 容器实测（PiAgentManager.run_prompt 后查看 /workspace/sessions 下的 pi_events.jsonl 与 audit_events）与 `python -m unittest webchat.tests.test_pi_extensions webchat.tests.test_pi_agent -v`

## Met goals

- （尚无已达成并迁移的目标）
