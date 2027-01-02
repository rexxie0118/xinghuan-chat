# C3 晋升门控二期再评估（Item 37）

- 日期：2027-01-02 · 基线：main = `6f5b199`（worktree goblin，分支 `rexxie0118/investigate-memory-c3-promotion`，HEAD 同 hash）
- 性质：纯调研只读，不改产品代码。本文全部行号在本工作树实读自核（grep/sed 逐条定位，对齐 6f5b199）。
- 上游：`docs/research/2027-01-02-x-fav-b2-memory-and-harness-layers.md` §5 C3（暂缓原判）；其前置 U1/U2/C1/C2 已入 main（706dc47 / 9834b13 / 05b7007 / 958fa85）。

## 0. 结论速览

**建议：立项，但必须按修正设计执行**——原 C3「pending→active 需召回证据」的机制在当前代码结构下不可行，应改为「独立消息的二次观察（写侧证据）自动晋升」，即把已有的 inferred 晋升先例扩展到 observed。暂缓的结构性理由已消失，剩余障碍是一个 owner 级产品语义决策（见 D1）。

- 暂缓理由②（加重三头执行）**已消失**：U1 后 `user_memories` 的全部状态迁移写点收敛在 `UserMemoryService`（实读见 §2.1）；U2 契约已声明 pending→active 合法（user_memory.py:52）；晋升机制与 C3 目标改动落在**同一函数同一分支**，改动收窄为两处条件扩展。
- 暂缓理由①（已有等效护栏）**经实读证伪**：生产代码里 `source_category="inferred"` **零写入方**（§2.3 F1）——pending 门控机制是已建成但无生产流量的闲置基础设施；observed 是机器写入面的全部流量，首写即 active（memory_curator.py:92、746-760、885-899）。
- 反方论据与轻量替代路径如实列出（§5/§6），**本报告只给决策输入，立项与否由 owner 拍板**。

## 1. 暂缓理由逐条复核

| 原暂缓理由（x-fav-b2 §5 C3） | 复核结论 | 证据（6f5b199 实读） |
|---|---|---|
| ② 新增 pending→active 自动流转会加重三头执行（J20 散语义） | **已消失** | U1 后 curator/user_profile 的 user_memories 直写清零：curator 走 archive/merge_supersede/hard_delete（memory_curator.py:1041、1221、1331、1393），profile 走 archive（user_profile.py:550）；状态迁移写点只剩 UserMemoryService 六方法（remember/approve/reject/undo/merge_supersede/archive，§2.1）。C3 改动不需要新增任何写方 |
| ① 星环已有等效护栏（recall 打分权重 + observed 证据不膨胀） | **部分证伪** | 护栏（curator LLM judge、auto 质量门槛 confidence≥0.6（user_memory.py:102,156-163）、写时去重 0.90/语义裁判、provenance 不膨胀、disputed 机制）针对「写得烂」与「越滚越大」，不覆盖「一次观察即终身生效」。真正的门控（pending+二次证据）只挂在 inferred 上，而 inferred 无生产流量（F1）；observed 单证据即 active，无门控 |
| 原判「先 U1/U2 再 C3 才是正确顺序」 | **前置已完成** | U2=05b7007、U1=958fa85 均已入 main；`_validate_row` 单点校验就位（user_memory.py:327-360） |

## 2. 实读新事实（main = 6f5b199）

### 2.1 写面全景（U1 后的生产 `remember()` 调用点）

| 调用点 | source_category | 落地状态 |
|---|---|---|
| main.py:1250 `/api/memories` POST（人工 API/UI） | user_stated（默认） | personal → active；非 personal → pending（user_memory.py:418-419，人工审批面） |
| main.py:2711 `extract_and_remember`（用户消息显式句式正则：记住/我叫/我喜欢/以后叫我） | user_stated（默认） | active |
| memory_curator.py:746-760 `_route` | observed（:92） | **active，首写即生效** |
| memory_curator.py:885-899 `_backfill` | observed（:92） | **active，首写即生效** |

C3 的目标面就是后两行：curator 全部机器写入。改动全部落在 `UserMemoryService.remember()` 内部，curator/user_profile/main.py **零改动**。

### 2.2 pending 门控机制的现状（已建成的基础设施）

- 写入路由：inferred 强制 pending（user_memory.py:416-417）；STATUS_TRANSITIONS 声明 pending→active、active→pending 均合法（:52-53）。
- 去重池含 pending：`status IN ('active','pending','disputed')`（:538-546）——pending 行可进入重复合并分支。
- **晋升先例**（:552-560）：pending + inferred + 独立 `source_message_id` 的重复内容 → 原地 UPDATE `status='active'` + `approved_by='second_evidence'` + 审计 `inferred_promoted`（:565-579）。测试钉住：test_user_memory.py:323-344（首写 pending → recall 空 → 二次观察 → active → recall 命中）。
- 人工面：approve()/reject()（:967、1049，带 authority/冲突/语义裁判检查）；pending() 队列仅 admin/manager 可见（:1092-1112）。

### 2.3 三个原报告撰写时未出现/未揭示的事实

- **F1 inferred 零生产写入方**：全仓 grep（webchat/ kb/ scripts/，排除 tests）`source_category` 取 inferred 的写点为 0；生产 pending 门控流量只有非 personal 的 user_stated（人工面）。inferred 门控+晋升机制整体处于闲置状态——C3 将成为它的第一个生产生产者。
- **F2 「召回证据」机制不可行**：recall 候选池只取 `status IN ('active','disputed')`（user_memory.py:846），pending 行不进召回、hits 不因召回增长。原 C3 标题的「需召回证据」（OpenClaw：综合召回分+累计召回次数+独立查询数）在星环无法直接移植——除非把 pending 放进召回池，而那是比门控本身更大的行为翻转。可行的晋升证据只有写侧：独立消息的重复观察（现有 inferred 晋升正是这个语义）。
- **F3 stuck pending 无生命周期出口 + personal 人工面只有 admin**：sweep 三阶段中 merge 与 stale 归档都只碰 active（memory_curator.py:1094、1260），TTL 只覆盖 kind=task/expires_at（:1048-1056，但池含 pending）；pending 行若无二次观察、又无人 approve/reject，则无限期滞留。inferred 闲置时无人察觉；C3 让 observed 全量走 pending 后会立刻规模化。且 curator 写的是 personal scope（user_id 维度），personal pending 在 pending() 里**只有 admin 能批**（:1092-1097）——审批队列容量是新增运营面。

## 3. 设计修正要点（相对原 C3）

- **M1 晋升证据改写侧**：`pending→active` 的证据 = 不同 `source_message_id` 的重复观察（内容近重复/同槽位），复用 :552-560 先例扩展类别；`approved_by='second_evidence'` 语义沿用；审计 action 按类别分派 `inferred_promoted` / `observed_promoted`（additive，`inferred_promoted` 无生产消费方，已 grep 核实）。
- **M2 安全网同批落地**：C2 `memory_health_report`（memory_curator.py:1560）新增第五清单 `stale_pending`——`status='pending'` 且 `created_at` 超龄（建议 30d）的非 user_stated 条目，`_digest` 脱敏、零写方，与 C2 同构；admin 据此手动 approve/reject。sweep 自动清退（超龄 pending → rejected/archived）有写语义，**不在本批**，待 stale_pending 清单攒到数据再议。
- **M3 已知语义变化如实声明**：observed 首写入 pending 后，`incoming_can_supersede`（user_memory.py:601-603 `status != "pending"`）自动由真变假——observed 首写不再能 supersede 同槽位 active 行（机器观察失去对用户陈述槽位的覆盖权，方向上更保守；approve() 人工路径不受影响）。晋升分支不做 approve() 级冲突/权威检查（沿用 inferred 先例的既有取舍，跨槽冲突仍由 disputed 机制管）。

## 4. 单 commit 拆法（若 owner 立项）

一个 commit、两个文件（product 2 + tests/evals 同批），落在**唯一写面 UserMemoryService**：

1. `webchat/user_memory.py`：
   - :416-417 写入路由 `if source_category in {"inferred", "observed"}: status = "pending"`（user_stated 与非 personal 规则零变化）；
   - :554 晋升条件 `row["source_category"] in {"inferred", "observed"}`；
   - :565-579 审计 action 按类别分派（`observed_promoted` 新增，`inferred_promoted` 原样保留）。
2. `webchat/memory_curator.py`：`memory_health_report` 补 `stale_pending` 清单（只读，复用 :1600 的 visible 池）。
3. 测试（test_user_memory.py 增补 + 既有断言翻转）：镜像 :323-344 增 observed 版（首写 pending/recall 空 → 独立消息二次观察 → active + `second_evidence` + audit `observed_promoted`）；同 message 幂等重复不晋升；user_stated 首写仍 active（回归钉）；observed 首写不再 supersede（M3 钉住）；stale_pending 清单 1 例。既有断言翻转点：test_memory_curator.py:247（curated 行 active→pending）。
4. memory_evals：`_curator_longterm_recall`（memory_evals.py:378-382）现有断言「curated observed preference 跨题立即召回」被本变更**有意翻转**，需改写为二次观察后召回场景并增一条晋升场景；其余涉 curator 持久行召回的场景需逐条过一遍（改写本身是行为验收，不是机械改）。
5. 验收口径：快套件全绿 + memory_evals 全绿 + secret scan 0；零 kb/ 改动（机械 evals 前后对照按域规则豁免，附 diff --stat；memory_evals 场景改写是本变更验收本体）；不触 main.py 消息写入面（门禁不触发）；无新组件/箭头/副标题变化，架构图不动（Item 20/23 先例）。

## 5. 风险与反方论据（决策输入）

- **无伤害度量**：至今没有「observed 单证据条目误召回」的事故记录或量化数据；auto 门槛 confidence≥0.6 + curator LLM judge 使 curator 流量质量有下限。立项的收益侧是推理（「多次一致观察后才固化」的原文依据），不是实测。C2 low_confidence 清单帮不上忙（curator 流量恒 ≥0.6，理论上为空）。
- **D1 是产品语义翻转**：单次观察的 curated 内容从「立即生效并跨题召回」（memory_evals.py:381-382 成文断言即当前意图）改为「二次观察才生效」。副作用：真值观察的召回延迟一轮对话；显式用户陈述不受影响（正则路径 user_stated 先行落地，curator 的 observed 重复只 +hits 不降级）。**此项必须 owner 拍板。**
- **召回池覆盖面变化**：curator 入 pending 后不进召回池（:846）也不进 bot 记忆上下文（bots.py:273-274 只取 active）——这正是门控目的，但意味着 L0 注入面缩小，需靠 memory_evals 与使用观察确认无回归感。

## 6. 若继续暂缓：明确触发条件

轻量替代路径（不翻转 D1，先攒证据）：

- **观察点（独立小件，S 级，不依赖 C3）**：C2 `memory_health_report` 增「observed 单证据 active 且 created_at>30d」清单（零写方，同 M2 形态）。
- **触发立项**：该清单量 >50 条（或单用户 >20），或出现 ≥1 起 observed 误召回的实际投诉/事故 → 按本文 §3/§4 修正设计立项。
- **触发维持暂缓**：清单量长期低位（<10 条/两周）→ 维持不立项，观察期数据攒满 2 周后随下次记忆域批次复评。

## 7. 证据与自核

- 行号自核：本文引用的全部行号在 6f5b199 工作树以 grep -n / sed 逐条定位复核（846/416/552-560/561/601-603/870/1092-1112/1470-1490/1607/1679/1734；curator 92/746/885/1054/1094/1260/1560/1600；main 1250/2711；tests/evals 如文中）。
- 实读方法：UserMemoryService 全部写方法（remember/approve/reject/pending/undo_event/archive/merge_supersede/hard_delete/_restore_snapshot）+ curator 路由/sweep/体检 + 全仓写点 grep（含 user_profile、bots、repository）交叉核对。
- 未做：运行时数据（各 status/source_category 行数分布）不可静态获得，本文不引用未实测数字。
