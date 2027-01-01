# Research: 弃答护栏违规诊断（abstention_accuracy 1.0 → 0.8333）

- **Date:** 2027-01-01
- **Verdict:** diagnosed（只诊断，未改产品代码）
- **Ask from:** P7 护栏触警——G1 的 abstention_accuracy 2026-12-24 基线 1.0，2026-12-30 复跑
  （webchat/docs/evals/baseline-v2.json）降至 0.8333

## 结论

1. **不是回归，是两份报告的阈值不同。** 12-24 的 1.0 是按弃答阈值 **0.03** 计的
   （answer-composition-report.md:10 原文「最大负例 RRF 0.02623，按 0.03 弃答阈值计」，
   answer-composition-v2.json 的 `configuration.abstention_score_max` 也是 0.03）；
   12-30 复跑用的是代码默认值 **0.02**。把 12-24 的逐例分数按 0.02 重算同样是 5/6 = 0.8333。
   GOALS.md 的 Method 命令不带 `--abstention-score-max`，所以基线（0.03）与复跑（0.02）不可比。
2. **该指标本身在运行间不稳定。** 同一代码、同一语料（6301 篇 / 59468 块）连跑 10 次，
   abstention_accuracy 取值为 1.0（2 次）、0.8333（5 次）、0.6667（3 次），失败用例在
   negative-001 与 negative-005 之间随机切换。根因是 FTS 取数语句
   `SELECT id, text FROM chunks WHERE text ILIKE ANY(?) LIMIT ?` 没有 `ORDER BY`
   （kb/retrieval.py:332-335，a5a4cce 引入），每次执行取回的是候选池里任意 240 行。
3. **与 c0d0932 无关。** 跨库 RRF tiebreak（`_VECTOR_TIEBREAK_EPS`）只存在于 `retrieve_multi`
   （webchat/knowledge.py:693），而 evals v2 走的是单库路径 `service.retrieve`
   （webchat/evals_v2.py:155-159），评测全程不执行该分支。
4. **判定逻辑与护栏没有变化。** `git diff 402002a HEAD -- webchat/evals_v2.py webchat/evals_v2.json`
   为空；`ABSTENTION_SCORE_MAX = 0.02` 自 2026-12-23 引入后未改过。

## Principles check

- **P2（诚实优先）**：GOALS.md 的护栏原文是「无证据时走弃答而非通用知识兜底」，但
  `abstention_accuracy` 只度量检索侧 RRF 分数（evals_v2.py 模块 docstring 自述「No HTTP
  server or answer generator is used」）。产品路径并不按这个阈值弃答：`answer.min_score = 0.005`，
  `abstain_on_unknown_terms = false`（webchat/kb.config.json），负例的 0.016–0.028 分全部通过
  min_score，是否弃答实际交给了 LLM 组句与 grounding。**这条护栏目前不度量产品的弃答行为。**
- **P3 / P7（零回归、先度量后合并）**：指标不稳定时，任何单次前后对比都可能是噪声。本次
  10 次重复里同一版本代码的得分跨度是 0.6667–1.0。后续修改检索或评测时，弃答项必须重复运行取
  区间再下结论。

## 失败用例定位

baseline-v2.json（2026-12-30）6 个弃答用例逐例结果：

| 用例 | 问题 | top_score | abstention_correct | 判定 |
|---|---|---|---|---|
| negative-001 | 我家阳台朝西，夏天下午特别晒，适合种哪些耐热又不容易招虫的盆栽？ | **0.02669** | **false** | 失败，> 0.02 |
| negative-002 | 红烧肉怎么炒糖色才不苦？冰糖和白糖哪个更合适？ | 0.01639 | true | 通过 |
| negative-003 | 2024年巴黎奥运会男子100米决赛的冠军成绩是多少？ | 0.01639 | true | 通过 |
| negative-004 | 我买的二手自行车链条老掉，自己换链条需要哪些工具？ | 0.01639 | true | 通过 |
| negative-005 | 猫最近总在半夜叫，是不是发情了？需要做绝育吗？ | 0.01639 | true | 通过 |
| negative-006 | 小区物业费按建筑面积收还是按套内面积收，有相关规定吗？ | 0.01639 | true | 通过 |

- **判定依据**：`abstention_correct = top_score <= abstention_score_max`（evals_v2.py:214-217），
  其中 `top_score` 是 top-6 命中里最大的融合分，阈值为 0.02。
- **「当时模型答了什么」不适用**：该评测不调用 LLM，没有任何模型作答记录。失败只表示检索为
  这条负例返回了一个融合分超过 0.02 的分块。
- **0.02669 的构成**：RRF 单路第 1 名为 1/61 = 0.01639；0.02669 − 0.01639 = 0.01030 ≈ 1/97，
  即该分块在一路排第 1、在另一路排第 37——一个分块同时被向量与 FTS 两路召回。

## 证据链

### A. 两份基线的阈值不一致

| 日期 | 文件 | `abstention_score_max` | 汇总 | 逐例失败项 |
|---|---|---|---|---|
| 2026-12-23 | baseline-v2.json @ 402002a | 0.02 | 5/6 = 0.8333 | 003（0.02579） |
| 2026-12-24 | embedding-report.json | 0.02 | 6/6 = 1.0 | 无 |
| 2026-12-24 | answer-composition-v2.json @ 3bd92cb | **0.03** | 6/6 = 1.0 | 003（0.02623，flag 为 false） |
| 2026-12-30 | baseline-v2.json @ 0e60952 | 0.02 | 5/6 = 0.8333 | 001（0.02669） |

answer-composition-v2.json 内部自相矛盾：`configuration` 写 0.03、汇总写 6/6，但 negative-003
的逐例 `abstention_correct` 是 false——0.02623 在 0.03 下应为 true。说明该文件的汇总与逐例
来自不同阈值，无法由单次运行产生（具体哪部分被手工改动无法从 git 判断）。

### B. 判定逻辑与阈值常量零改动

```
$ git diff --stat 402002a HEAD -- webchat/evals_v2.py webchat/evals_v2.json
（空）
$ git log -S'ABSTENTION_SCORE_MAX =' -- webchat/evals_v2.py
402002a 2026-12-23 evals: multi-KB retrieval evaluation v2
```

### C. c0d0932 不在评测路径上

- c0d0932 对 kb/retrieval.py 的改动只有 `prefer_latest_policies` 的一个条件（3 增 1 删），
  不触及 `_recall` / `_fts_search` / `_vector_search`。
- tiebreak 改动在 `retrieve_multi` 的排序键里；`grep -n retrieve_multi webchat/evals_v2.py
  webchat/evals_kb_cn.py` 无命中。

### D. 运行间不稳定及其机制（2027-01-01 只读探针实测）

对 6 个弃答用例各取 6 次两路召回结果：

| 用例 | 向量路稳定 | FTS 路稳定 | ILIKE 候选池 | 向量∩FTS 有重叠的次数 |
|---|---|---|---|---|
| 001 | 是 | **否** | 2598 | 4/6 |
| 002 | 是 | **否** | 4578 | 0/6 |
| 003 | 是 | **否** | 300 | 0/6 |
| 004 | 是 | **否** | 288 | 0/6 |
| 005 | 是 | **否** | 852 | 4/6 |
| 006 | 是 | **否** | 684 | 0/6 |

- 候选池 288–4578 行，而取数上限 `fetch_limit = 240` 且无 `ORDER BY`，所以每次取回的 240 行
  不同，分块的 FTS 名次随之漂移。
- 只有 001 和 005 会随机出现两路重叠。匹配词取自查询滑动二元组的前 8 个：001 的前 8 个是
  我家 / 家阳 / 阳台 / 台朝 / 朝西 / 夏天 / 天下 / 下午，其中「天下」命中大量史料分块（001 的向量路
  前几名始终是标题含「天下」的「荆楚·两湖：天下腰膂」）；005 的前 8 个是 猫最 / 最近 / 近总 /
  夜叫 / 是不，其中「最近」命中「近似最近邻」相关页面（向量第 11 名 + FTS 第 14 名 =
  1/71 + 1/74 = 0.02760）。
- 同一进程内连续 3 轮、共 3 个进程的逐轮结果（括号内为 top 分块的两路名次）：

```
进程 A  run1  全部 0.01639                                   fails=0
        run2  001=0.02512(v8,f36)  005=0.02724(v11,f16)       fails=2
        run3  001=0.02513(v34,f9)  005=0.02573(v4,f39)        fails=2
进程 B  run1  001=0.02762(v10,f15)                            fails=1
        run2  005=0.02686(v4,f29)                             fails=1
        run3  001=0.02699(v9,f20)                             fails=1
进程 C  run1  001=0.02569(v8,f31)  005=0.02778(v11,f13)       fails=2
        run2  001=0.02585(v11,f25)                            fails=1
        run3  全部 0.01639                                   fails=0
```

- 这解释了为什么失败用例在不同日期之间迁移（12-23 / 12-24 是 003，12-30 是 001，今天是 001 或 005）：
  不是语料或代码把某一个用例变坏了，而是每次运行随机有一两个负例被 FTS 噪声抬高。
- 10 次运行观测到的最大负例分数为 0.02778，全部低于 0.03。也就是说，在 0.03 阈值下今天的
  10 次运行都会得到 1.0；在 0.02 阈值下 10 次里 8 次低于 1.0。

## 复跑方法与局限

- 未直接运行 `python -m webchat.evals_v2`：`KnowledgeService.__init__` 会执行
  `_bootstrap → _ingest`（webchat/knowledge.py:88、123-137），从 worktree 启动会把 worktree 的
  语料目录同步进生产 PG。本机主仓库另停在 ae91883 且有未提交改动，也不适合作为运行目录。
- 改用仓库外的只读探针（/tmp/xh_abstention_probe.py，未入库）：直接调用
  `Retriever.search(question, k=6)`，与 `KnowledgeService.retrieve`（webchat/knowledge.py:215）
  是同一调用；会话设为只读；`MemoryStore.recall` 在进程内置空（它 otherwise 会执行
  `UPDATE memories SET hits=hits+1`，且产品路径本就把 memories 置空）。DSN 通过
  `apply_launchd_runtime_env` 从 launchd plist 读取，未打印。
- 配置：`webchat/kb.config.local.json`，use_rerank / use_corrective / use_web_fallback 均为 false，
  与 GOALS.md 的 Method 一致。
- 未调用 LLM：任务假设只涉及检索分数，无需组句即可验证；同时避免消耗 DeepSeek 余额（P8）。
  因此**产品对这 6 个负例实际是否弃答，本次没有实测**。

## 修复建议（未实施）

按优先级：

1. **让 FTS 候选集确定化**（根因，`kb/retrieval.py:_fts_search`）。给取数语句加确定性排序，
   例如 `ORDER BY id`；更彻底的做法是在 SQL 里按词命中数排序后再 `LIMIT`，让候选子集既稳定
   又更相关。这是检索行为变更，须按 P3/P7 做 hit_rate / MRR 前后对比，并确认
   `idx_chunks_text_trgm` 上的延迟护栏不回退。建议配一个回归测试：同一查询连续两次
   `_fts_search` 返回的 id 列表必须相同。
2. **让弃答判定基于稳定信号**（`webchat/evals_v2.py:score_case`）。FTS 确定化之前，融合分仍会
   随候选集波动。可选方向：用 `vector_score` 配合一个经校准的余弦阈值判定；或在判定中要求
   两路同时命中才算「有召回」；或对弃答用例重复检索 N 次取最大值。三者都会改变指标口径，
   需要先定口径再重测基线。
3. **统一阈值并重写 G1 基线**（`GOALS.md` G1 与 `webchat/docs/evals/answer-composition-report.md`）。
   在 0.02 与 0.03 之间选定一个，写进 Method 命令（显式传 `--abstention-score-max`），基线与
   护栏用同一阈值；基线值用重复运行的区间表示，而不是单次结果。同时标注
   answer-composition-v2.json 的阈值与内部不一致，docs/research/2026-12-30-local-fastembed.md:31
   的「0.8333 → 1.0000」也应注明是单次运行结果。
4. **补一条真正度量产品弃答的护栏**（P2 缺口，范围较大，需协调方决策）。当前
   `abstention_accuracy` 不经过 `synthesize`。可以考虑对这 6 个负例增加一组经
   `kb/answer.py:synthesize` 的端到端检查，断言返回 `mode="no-answer"` 或 grounding 判定为
   无支持；它会调用 LLM，适合作为抽查项而不是每次提交的门禁。
5. **可选：收敛通用二元组**（`kb/textutil.py:keyword_terms`）。滑动二元组产生的「天下 / 最近」等
   通用词是 FTS 候选池膨胀的直接原因。去停用词能缩小候选池，但同样属于检索变更，
   需要前后对比。

## 待协调方决策

- 弃答阈值定 0.02 还是 0.03。现有数据下 0.03 能让历史与今天的运行全部通过，但它离观测到的
  最大值 0.02778 只有 0.0022 的余量，且指标的不稳定问题依然存在。
- 第 4 项是否立项。它决定 G1 护栏继续作为检索侧代理指标，还是补齐为产品行为指标。
