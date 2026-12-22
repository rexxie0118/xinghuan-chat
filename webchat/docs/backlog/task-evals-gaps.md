# 任务：评测集剩余缺口——从"回归护栏"到"质量度量"

> 现状（f896b18 后）：三套评测全部确定性、无网络、可入 CI——
> `evals.py`（7 例）、`memory_evals.py`（14 例）、`evals_kb_cn.py`（10 例）。
> Curator / 画像 / 复杂度路由均已有端到端用例，**回归护栏已够用**。
> 本任务补的是"质量度量"缺口：现在的评测只能回答"有没有变坏"，不能回答"有多好"。

## 缺口 1：复杂度分类没有标注金集（P1）

- **问题**：`task-planning.md` 验收要求"simple 误判率（实际需要 pi 的被判 simple）< 5%"，
  但没有任何标注数据，误判率无法度量；现有 `complexity_classify` 审计只能回放、不能判分。
- **要做**：
  1. 从历史会话抽样 ≥100 条真实问题，人工标注 3 档（simple/medium/complex）为金集
     （`webchat/evals_complexity_gold.jsonl`：`{"question", "history", "gold", "note"}`）。
  2. 新增 `python -m webchat.evals_complexity --gold <file>`：跑分类器输出混淆矩阵、
     误判率（特别是 complex→simple / 真需要 pi 被判 simple）、平均延迟。
  3. 金集小到可人工维护（≤200 条），标注口径写进文件头。
- **验收**：金集 ≥100 条；离线跑出误判率并记录基线；误判率计算有单测（含边界：未知档位、
  空标注意见不静默通过）。

## 缺口 2：画像摘要只有引用合法性，没有质量判分（P2）

- **问题**：`_parse_sentences` 只校验"每句必须引用有效 memory_id"，无法判断摘要是否
  过度推断、是否把推断说成用户陈述、是否漏掉关键偏好。
- **要做**：
  1. 在 `memory_evals.py` 增加画像质量用例：给定固定记忆集 + 固定摘要，断言
     ① 不得出现未被记忆支持的事实；② 证据不足时必须显式标注；③ 不得出现敏感属性推断。
  2. 可选：对摘要做确定性规则判分（禁用词/必须出现的诚实标注），不引入 LLM judge。
- **验收**：≥3 个画像质量用例（过度推断/证据不足/敏感属性各一）接入 `run_memory_evals`。

## 缺口 3：`evals_kb_cn.py` 是子串匹配且用例偏少（P2）

- **问题**：`evaluate()` 用 `expect_any` 子串命中判分，不是语义判定；仅 10 条用例，
  且 hr 主场 hit_rate 0.8、其余库 0.0–0.2（部门隔离生效的噪声与真实路由缺陷混在一起）。
- **要做**：
  1. 用例扩到 ≥30 条（覆盖 4 个 KB，含"应弃答"负例——库里根本没有答案时必须说不知道）。
  2. 增加负例判分：命中文档但文档不含答案时算"错误自信"，不计为命中。
  3. 明确"部门隔离"与"路由缺陷"的区分：命中数按库分组报告，隔离导致的不命中单列。
- **验收**：用例 ≥30（含 ≥5 负例）；按库分组的 hit_rate/mrr 报告；现有
  `test_evals_kb_cn.py` 保持绿。

## 缺口 4：评测只在 SQLite 上跑，PG 生产路径没有基线（P2）

- **问题**：`phase-a-1-pg-migration.md` 要求"用 `evals_kb_cn.py` 跑 hr 库基线对比"，
  但评测脚本默认连 SQLite fixture，切换 PG 后没有对照基线。
- **要做**：
  1. `evals_kb_cn.py` 支持 `WEBCHAT_TEST_PG_URL` 指向 PG 时走 PG 检索路径（否则跳过）。
  2. 迁移前后各跑一次，把 hit_rate/mrr 写进迁移记录作为对账证据。
- **验收**：PG 环境下 `evals_kb_cn` 可跑并与 SQLite 基线对齐（差异有解释）；无 PG 时跳过不失败。

## 边界

- 不做 LLM-as-judge（会引入非确定性与成本，违背"评测确定性"原则）。
- 不把金集/标注数据塞进 git 之外的位置——金集随仓库版本化。
- 不重构现有三套评测的接口。

## 相关

- `webchat/evals.py` / `webchat/memory_evals.py` / `webchat/evals_kb_cn.py` 的模块 docstring 已挂指向本任务的 TODO 指针。
- `task-planning.md`（复杂度路由验收）、`task-user-profile.md`（画像合规）、
  `phase-a-1-pg-migration.md`（PG 基线）。
