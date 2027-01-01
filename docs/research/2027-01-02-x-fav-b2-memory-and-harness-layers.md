# X 收藏夹精读第二批（#21+#22 记忆域 + #23 引擎边界）——记忆分层改造点与 workflow 引擎三层职责对照（2027-01-02）

> 任务来源：X 收藏夹精读第二批，分组底稿 B 组动作建议第 2 条（`/Users/mac/.orca/bots/bot/shared/x-bookmarks-leads-grouped.md`）：
> 「精读 21 + 22 → 给 memory_curator / user_memory 出 2-3 条改造点，可立项」+ A 组 #23「三层职责划分，对照星环 workflow 引擎边界（防过度工程）」。
> 三篇原文全部实拉（未凭记忆转述），检索路径与勘误见 §0.2 / §8。纯调研文档，不改产品代码与架构文档
> （无新框/新箭头/副标题变化，按判定口诀不触发动架构）。结论只给决策输入，不代替 owner 下结论。

## 0. 结论速览

### 0.1 一句话结论

**Part 1（#21+#22）**：两文是同一问题的两个视角——#21（Coding Agent 记忆自进化实践）给出「三层边界 + 双循环 + Memory→Skill 编译」的工程实现面，#22（企业级分层记忆）给出「五类记忆 × 存储匹配 + Memory Router + Governance」的治理框架面，**互补且互相印证**（都反对单一存储承载一切、都把「失效/遗忘」列为记忆系统一等公民）。对星环：现有 L0/L1/L2 分层与 sweep 生命周期已在两文框架内，最大的结构性欠账不在算法层而在**写入口三头执行**（耦合审计已知痛点，本报告给出与两文原则一致的收口路径）；最不该抄的是 Memory→Skill 自动编译（P8 不支持，见 §1.5-C4 防过度工程判断）。

**Part 2（#23）**：#23 的 7 层阶梯给出逐层判据。星环 workflow 引擎 **L1/L2（harness）、L3/L5/L6（check/graph/gates）核心面均已达标且部分领先**（eval 定义级门禁、scope 快照冻结、irreversible 哨兵、审批分级都在生态扫描对象中无等价物）；**最明确的欠层是 L4（loop feedback）**：节点级 retry_policy 无 DSL 字段（与生态调研报告落后面互相印证）、无死路记录/同错双现升级规则；L7（learning）有雏形（eval_scenarios 门禁）但缺「失败教训强制归层」规则。防过度工程按 #23 原话：L4 补齐是小刀（DSL 加字段），**L7 不做代码面**（归层规则写进迭代纪律即可），三档 undo 分级、习惯箭头检测、per-call 人审均不立项。

### 0.2 原文定位与勘误

| 项 | 内容 |
|---|---|
| #21 署名勘误 | 任务规格与线索底稿署名「royalun」——**系误归**。实际作者为 **我喜欢秋天 @FishWoWaterA**（与第一批 #8 勘误同型：底稿把 FishWoWaterA 的文章归到 royalun 名下；royalun 的真实句柄是 @YDeng55525，其名下确有同主题《Agent 自进化的下一站》一文，检索时易混）。文章标题唯一，定位无误 |
| #21 原文 | X Article：[@FishWoWaterA status/2137549427598627253](https://x.com/FishWoWaterA/status/2137549427598627253)，发布 2026-12-28 22:01，25 min read。实拉数据：55K views / 54 replies / 95 reposts / 494 likes / 739 bookmarks，作者 3,245 followers。Orca 内置浏览器（已登录 X 会话）直读全文 |
| #22 句柄勘误 | 底稿署名「royalun @YDeng552525」——作者与文章正确，**句柄少算一位**：实际为 **@YDeng55525**（@YDeng552525 不存在，访问返回 "This account doesn't exist"） |
| #22 内容勘误 | 底稿描述含「观察→感知→评估→推理→行动」——**原文中不存在此管线**（原文结构是五类记忆 × 存储匹配 + Memory Router + Governance 八项，无感知-行动循环表述）。疑为截图抓取时混入相邻内容或转述加工，精读以原文为准 |
| #22 原文 | X Article：[@YDeng55525 status/2137490981171912803](https://x.com/YDeng55525/status/2137490981171912803)，发布 2026-12-28 18:08，11 min read。实拉数据：12.4K views / 7 replies / 30 reposts / 143 likes / 242 bookmarks，作者 456 followers。Orca 内置浏览器直读全文 |
| #23 原文 | X Article：[@m4lkxx status/2114338456750997922](https://x.com/m4lkxx/status/2114338456750997922)，作者 m4lka @m4lkxx，发布 2026-10-25 20:49，9 min read。实拉数据：9.2M views / 178 replies / 542 reposts / 3.7K likes / 14K bookmarks，作者 24.1K followers（底稿「英文高赞 3.7K」与 likes 吻合）。Orca 内置浏览器直读全文 |
| 检索方法备注 | agent-reach web 渠道 RATE_LIMITED（限流约 44 分钟，本任务未等待）；DDG/Bing/Marginalia 的 curl 直连全部返回空。实际路径 = Orca 内置浏览器（已登录 X 会话）X 站内搜索直接定位：#21 经 `"Agent RSI"` 搜索、#22 经中文标题精确搜索、#23 经英文标题精确搜索，三篇均一次命中并直读全文，**无镜像中转、零绕路**（吸收第一批教训后省约 40 分钟） |

---

# Part 1 记忆域成对精读（#21 + #22）

## 一、#21 精读：《Agent RSI 02：Memory 进化与 Skill 工作流》（FishWoWaterA，2026-12-28）

### 1.1 文章身份与证据等级

系列第 2 篇（01 期讲 Prompt 自进化，03 期讲 Tool/Workflow 自进化）。结构：第一性原理（三层边界、两原型、五阶段生命周期）→ 四套主流实现源码/文档级拆解（CC/Codex/OpenClaw/Hermes）+ Pi/Letta 两条支线 → Personal Agent 场景差异 → Memory→Skill 编译范式。证据等级：实现拆解部分锚定公开文档与源码（codex-rs/memories/ 等给了明确路径），其中 **Claude Code Auto Dream 一节作者自注「基于第三方二进制与实测报告，未写入官方文档，行为可能随版本迭代」**——引用时需带此保留；方法论综合部分为作者判断。

### 1.2 三层边界（Context Engineering / Memory / Memory Evolution）

| 维度 | Context Engineering | Memory | Memory Evolution |
|---|---|---|---|
| 核心问题 | 这一轮该让模型看到什么 | 跨会话该保留什么、怎么组织 | 哪些经验被结果证明有效、以何种形态留存 |
| 时间尺度 | 单轮到单会话 | 跨会话（天到月） | 跨任务、跨版本持续演进 |
| 关键对象 | 当前窗口、会话日志、缓存前缀 | 指令文件、记忆索引、主题笔记 | 候选经验、冲突关系、Skill 版本、回归集 |
| 驱动信号 | 窗口容量、缓存命中、任务进度 | 用户纠正、显式记录、会话结束 | 执行结果、测试通过率、使用频次、时效衰减 |
| 典型机制 | Compaction、按需读取、工具裁剪 | `CLAUDE.md`/`MEMORY.md`/混合检索 | Dreaming 整理、冲突改写、Memory→Skill 编译 |

关键论断：**「只做前两层，记忆库用上几周就会膨胀失真；真正决定长期上限的是第三层。」** 第三层压住记忆腐化靠三件事：按验证结果筛选晋升、后台整理中消解冲突与淘汰过时条目、将高频且步骤稳定的经验编译为可执行 Skill。

双循环抽象：Inner Loop（推理→工具→反馈，秒到分钟）；Outer Loop（轨迹采集→**归因验证**→记忆整理/技能更新→**回归校验**→版本切换，小时到周）。Memory 是两条循环之间共享的持久状态；Context Engineering 工作在 Inner Loop 内部，Memory Evolution 是 Outer Loop。

### 1.3 两个底层机制原型

- **Reflexion（语言反馈闭环）**：固定权重下用自然语言替代数值梯度——Actor 执行、Evaluator 按单测/环境信号打分、Self-Reflection 把失败原因提炼成短经验存入情景记忆。两条工程原则：**失败反思必须锚定外部客观反馈**（不能凭空复盘）；**记忆文本必须短小且直指纠偏动作**（否则稀释注意力）。
- **Voyager（语义索引 + 可执行代码双层）**：环境验证通过的成功程序沉淀进技能库，每段代码配一段自然语言描述作检索键——检索按语义匹配描述，执行直接加载确定性代码。这是今天 SKILL.md「description 路由 + scripts 承载流程」的直接原型。

### 1.4 五阶段生命周期

抽取（Extraction，过滤寒暄/中间试错，带时间戳与作用域）→ 组织（Organization，分层存放，读时 Token 预算可控）→ 召回（Retrieval，目录导航/BM25/向量/混合重排，最小切片）→ 整理与演化（Consolidation/Dreaming，后台异步：合并重复、按证据强度改写矛盾、相对时间归一化为绝对日期、高频流程提炼成 Skill）→ 遗忘与失效（Forgetting & Invalidation，长期未命中/代码库已重构/偏好已改变的条目衰减、归档或标记失效）。

### 1.5 四套实现拆解要点（对本报告有用的工程细节）

| 实现 | 读时预算 | 后台整理/Dreaming | 冲突消解与裁剪 | 版本与回滚 |
|---|---|---|---|---|
| **Claude Code** | 启动仅载 `MEMORY.md` 前 200 行/25KB，主题文件按需读 | Auto Dream（v2.1.220 第三方实测）：会话数阈值触发 + 目录锁 + **中断回滚**；四阶段 Orient→Gather signal→Consolidate→Prune and index | 去重、合并矛盾、**相对时间转绝对日期**、精简索引；`/doctor prompt-audit` 扫描规则重叠与自相矛盾 | 加锁整理支持中断回滚，带 modified 时间戳 |
| **OpenAI Codex**（开源 codex-rs/memories/） | `memory_summary.md` 常驻导航，其余按需检索 | Phase 1 逐会话并行抽取（lease 抢占防并发、脱敏 `[REDACTED_SECRET]`、succeeded/succeeded_no_output/failed 三态+退避）；Phase 2 全局锁 + **Git 基线增量整理**（冷记忆按 max_unused_days 剔除、usage_count 优先排序、thread_id 升序渲染防 diff 抖动、无变更零模型调用、断网子 Agent 三重硬隔离） | consolidation.md 四条治理规则：偏好优先于流水账；**重复超一次即编译 SKILL.md**；回写指针与跨层去重；基于证据来源的删除传播与防注入（原始会话不可变证据，工具输出视为数据非指令） | 本地 Git 基线管理，断网子 Agent 仅写本地 |
| **OpenClaw** | 常驻精炼文件 + SQLite 混合检索 | 压缩前刷写（flush before compaction）+ **Light/REM/Deep 三阶段 Dreaming**；Deep 晋升门控 = 综合召回分 + 累计召回次数 + 独立查询数阈值，自动排除不可信来源 | 向量+BM25 融合 × **30 天半衰期时效衰减** × 重要性权重，MMR 重排去重 | Markdown 日记可审计，`DREAMS.md` 留痕 |
| **Hermes Agent** | 硬上限 MEMORY.md 2,200 + USER.md 1,375 字符（常驻约 1,300 tokens），**启动冻结快照保 Prompt Cache 100% 命中** | 触及字符上限强制合并（工具拒绝追加倒逼删改）+ 后台周期性自改进审查 | 写入安全扫描（注入/外泄/不可见 Unicode；`write_approval` 人工审批） | 磁盘明文可读，支持人工审批 |

支线：**Pi** 极简自治路线——「绝不在用户不知情时偷偷往上下文塞东西」，核心四工具 + AGENTS.md，刻意不内置 auto-memory 与后台 Dreaming，把保留权 100% 交还开发者（Self-Extension 优先）；**Letta Code / Entire**——Git 管理记忆目录（Context Repositories，branch/diff/commit）+ Sleep-time Compute / 夜间 Dreaming。

两派分野与选型分水岭（作者原话大意）：轻量文件化分层 + 后台整理派（零运维、人可审、天然兼容 Git，适合单机）vs 外部记忆引擎派（A-MEM/Mem0/Zep Graphiti/Hindsight——双时态图谱 valid_at/invalid_at 天然支持历史状态回溯）；**单机开发、看重人工可改和零运维，文件化分层就够；一旦需要跨端共享、多实体关系推理或审计历史时间线，才上外部双时态引擎。**

### 1.6 Personal Agent（非 Coding Agent）的四个本质差异

1. **反馈信号退化**：从确定性客观裁判（编译器/单测/CI）退化为模糊、延迟、隐式反馈（沉默不等于满意）。Memory Evolution 不能照搬「任务通过即晋升」，须引入**多轮采纳率、人工编辑距离、重复纠正次数**作弱监督信号，晋升门槛设为「低打扰确认」或「多次一致观察后才固化」。
2. **作用域与隔离**：仓库天然边界消失，须显式建多维命名空间（场景/角色）、实体与关系索引、隐私与共享边界打标（仅本人可见/可用于对外起草/禁止跨会话留存），敏感信息提供查看、更正与一键遗忘入口。
3. **时间衰减与偏好漂移**：区分**事实半衰期**（姓名/常用工具=长半衰期；「最近在忙 X」=短半衰期带 TTL 自动淡出）；冲突时**双时态软失效**（标 invalid_at 保留历史脉络）优于粗暴覆盖。
4. **Skill 沉淀形态**：从确定性脚本变为软性工作流——清晰触发边界与防打扰约束、授权分级（只读自动跑，对外发消息/改日程/花钱必须把确认写死在 Skill 契约）、风格可微调。

### 1.7 Memory→Skill 编译范式

生产级 Skill 声明式契约：name/version/description/triggers/preconditions/**permissions/deny**/steps/postconditions/**provenance**（绑定原始轨迹与回归测试集，退化可溯源回滚）。五阶段编译管线：轨迹采集过滤 → 模式聚类候选（重复 ≥2-3 次）→ **分层归因路由**（局部事实/易变偏好留 Memory；可重复、步骤稳定、可独立验证的流程编译 SKILL.md；跨任务通用策略进 Global Prompt 交给 GEPA/DSPy）→ 沙箱离线回归验证 → 版本发布与衰退监控。

评论区增量证据（实拉）：@Hao「AGENTS.md 从 3715 字符删到 189，一半规则早过期只是没人提醒」（失效审计的真实痛点）；@deeping「跨 Agent 共享错题本，117 个测试本来挂 1，单喂笔记修完反挂 3——最难的不是整理，是验证它真长记性还是帮倒忙」（回归校验必要性）；@Fez「多 agent 共用记忆旧结论无失效标记互相污染；改成每 agent 只写自己候选区、验证通过才晋升共享层、**冲突靠证据而不是时间戳裁决**」；@Pirlo_Jiang「Memory=你是谁，Skill=事怎么做，Git=这套方法怎么演变」。

## 二、#22 精读：《企业级 Agent Memory 架构之争：向量数据库还是 Markdown？真正的答案可能是分层记忆》（royalun @YDeng55525，2026-12-28）

### 2.1 文章身份与论证结构

企业解决方案架构视角的短论（11 min read），纯立场文（无自家实验数据），价值在框架完整性。结构：两条技术路线 → 企业级真正要记什么（五分类）→ 分层混合架构（Memory Router）→ 一条核心原则（Vector Index ≠ Source of Truth）→ 治理八项 → 结论。

### 2.2 两条路线的工程问题清单

- **路线 A（向量）**问题：文本切分破坏完整语义；Embedding 模型升级需重建索引；更新与索引有延迟；**相似度高不代表业务事实正确**；检索结果可能包含已失效历史信息。核心句：「向量数据库解决的是信息相关性问题，而不是业务事实的真实性问题。」
- **路线 B（文件/结构化）**问题：大规模文件搜索增加 Token 与工具调用成本；关键词匹配遗漏语义相关；要求 Agent 具备检索规划能力；文件并发写入、权限隔离和状态一致性需额外设计。
- 作者立场：**不是二选一，问题是「不同类型记忆应该采用怎样的存储、检索和治理机制」。**

### 2.3 五类记忆 × 存储匹配（原文核心表）

| 类型 | 内容 | 匹配存储 |
|---|---|---|
| ① Working Memory | 当前会话、任务上下文、中间推理、工具调用状态 | Context Window / Redis / Session Store |
| ② Episodic Memory | 历史对话、沟通记录、任务执行过程、历史决策及背景 | Event Store / SQL / 全文检索 / 向量检索 |
| ③ Semantic Memory | 企业知识、产品文档、行业方案、技术规范、历史经验 | Vector DB / Hybrid Search / Knowledge Graph |
| ④ Procedural Memory | 工作流程、操作规范、任务执行策略、工具使用说明 | Markdown / Skills / Workflow / 版本化文件 |
| ⑤ Business State | 客户信息、合同状态、项目进度、审批结果、资源配置 | SQL / 业务系统 API / 具备事务能力的数据库 |

关键提醒：**业务状态不是语义记忆，是 Agent 必须准确获取的权威事实**；不同类型信息的一致性、时效性和检索要求不同，用同一种数据库承载所有 Memory 未必合理。

### 2.4 Memory Router 与核心原则

Memory Router 按任务意图、数据类型、权限范围和时效性要求决定访问哪类记忆（例子：当前预算→CRM/SQL；类似方案→向量检索；评审流程→SOP/Skills/版本化 Markdown；上次会议→事件检索；执行到哪步→Working Memory）。

**Vector Index ≠ Source of Truth**：预算从 100 万调到 60 万，若历史记忆未失效，向量检索仍召回 100 万——语义相关性没错，业务事实上错了。因此关键业务数据须有权威数据源分层：SQL/Business API 存权威状态、Document Store 存原始文档及版本、Vector Index 只提供语义检索、Metadata 关联来源/版本/时间/权限、Validation Layer 校验关键事实有效性。「Agent 可以通过向量索引**发现**信息，但关键业务事实应回到权威数据源**确认**。」

### 2.5 治理八项（Governance）

Memory Lifecycle（创建/更新/归档/删除）、Access Control（权限与租户隔离）、Memory Versioning（版本与历史追溯）、Conflict Resolution（新旧记忆冲突处理）、Temporal Awareness（时效性与失效机制）、Data Provenance（来源与证据链）、**Memory Evaluation（召回率、事实准确率、过期记忆命中率）**、Observability（检索路径、工具调用、延迟与 Token 成本）。收束句：「Markdown 的透明性并不天然等于安全性，向量数据库的语义检索能力也不天然等于准确性。」

评论区增量：@nanhaio7「个人和小团队没必要一上来就上向量库；先把会反复改的规则放 Markdown、一次性对话留在外面；**记忆系统先解决删什么，再谈存多少**」；@dhonglang「它记着我上个月的预算，死活按旧的算」（失效缺失的真实用户伤害案例）。

## 三、两文关系：互补且互相印证

| 议题 | #21（编码侧实践） | #22（企业侧治理） | 交叉印证 |
|---|---|---|---|
| 单一存储承载一切 | 两派分野：文件化 vs 外部引擎，按场景选 | 五类记忆五种存储 | 都反对「一种数据库装下所有记忆」 |
| 失效/遗忘 | 五阶段生命周期含 Forgetting & Invalidation；事实半衰期 + TTL | Temporal Awareness + 过期预算案例（100万→60万） | **都把失效列为记忆系统一等公民**（评论区伤害案例都出自失效缺失） |
| 检索定位 | 检索是五阶段之一，混合重排+最小切片 | 向量只做「发现」，事实回权威源「确认」 | 向量/相似度不是真相裁决者 |
| 晋升门控 | Deep 晋升三阈值；Reflexion「锚定外部客观反馈」 | Memory Evaluation 三指标 | 晋升要证据，不要自我报告 |
| 治理主体 | 自动化 Outer Loop（回归校验+版本切换） | Governance 八项（人工/组织侧保障） | 自动治理 + 人工治理面互补 |

成对读的价值：#21 回答「记忆怎么自己变好」（机制），#22 回答「记忆怎么不出事」（治理）；星环两边都需要——机制面已有 curator sweep，治理面散落在 approval/disputed/audit，缺的是统一视图（见 §5/§6）。

## 四、对照星环记忆体系现状（证据均为实读代码，行号对齐 e380ce9）

**分层现状**：星环已是三层——L2=`messages` 表（append-only 原样真相，curator 明文承诺不碰，memory_curator.py:3-11）、L1=会话摘要 + `key_items` 锚点目录（:538-589）、L0=`user_memories` 结构化条目（kinds fact/preference/task × scopes personal/department/org × statuses 六态 × source_categories user_stated/observed/inferred，user_memory.py:23-26）。curator 双触发：事件触发（Judge→Route→Structure→Dedup→Increment，含 TokenBudget、幂等 ledger、provenance 反馈回路护栏）+ 时间触发 sweep（task TTL 30d / hits=0 且 90d 未用归档 / 归档 180d 硬删+摘要留痕，sweep 间隔 ≥20h）。

**与两文框架的映射**：L0/L1/L2 ≈ #22 的分层思想（但按「派生层级」而非「记忆类型」划分）；sweep ≈ #21 的 Dreaming（时间触发版）；写时去重（lexical 0.90 + LLM 语义裁判）+ sweep 合并（0.85-0.90 区间 LLM 裁判）≈ Consolidate；`source_category=observed` 不再 inflate evidence ≈ Reflexion 反馈回路护栏；disputed 状态 + approve/reject 人工裁决 ≈ #22 Conflict Resolution 的人工面。**框架同构，缺口是局部的，不是范式级的**——这个判断决定了下面改造点的量级都不大。

**已知痛点（耦合审计，docs/research/2027-01-01-module-coupling-audit.md）**：`user_memories` **3 域共写最重**（user_memory 16 处写 / memory_curator 批量 supersede+expire / user_profile.py:559-562 直写 `status='archived'`）；**P5 行语义三头执行**（J20：supersede/tombstone/snapshot 契约散在三模块，`valid_to`/`superseded_by`/status 枚举无集中定义，改错即破坏 undo_event 可回滚性）。

## 五、memory_curator.py（1728 行）改造点

> 每条格式：改什么 → 原文依据 → 星环现状 → 代价量级（S=单文件内小改+测试 / M=跨文件+测试面扩展）→ 可否独立立项。所有改造点均维持 Bitter-lesson 边界（不碰 L2）与 soft-fail 语义。

### C1 相对时间归一化（写入与合并两处）——代价 S，可独立立项

- **原文依据**：#21 CC Consolidate 阶段「把『昨天』『上周』改写为明确的绝对日期（如『昨天升级了节点』→『2026-12-26 升级了节点』）」；Codex 同类。评论区 @Hao 的 3715→189 痛点一半源于过期相对时间。
- **星环现状**：judge prompt（memory_curator.py:144-151）与 sweep 合并裁判（:106-109）均无此规则；`kind=task` 有 30d TTL 兜底，但 fact/preference 类没有——「最近在用 X 工具」这类条目过期后只能等 90 天归档，期间照常召回。
- **改法**：① `_SYSTEM` 增加一条规则：longterm 条目中的相对时间表述必须改写为绝对日期（会话上下文里有时间戳可用）；② `_sweep_merge` 的 `_SWEEP_SYSTEM` prompt 增加「含相对时间且可归一的旧条目优先合并」。纯 prompt + 少量断言，零 schema 变更，**不新增写方、不触三头执行**。
- **立项判断**：可独立立项，一次小批次（prompt + memory_evals 用例各 1-2 个）即可。建议与 C2 同批。

### C2 记忆体检报告（只读审计面）——代价 S，可独立立项（低优先）

- **原文依据**：#21 CC `/doctor prompt-audit`（扫描 MEMORY.md/规则/Skill 描述间的重叠与自相矛盾，开发者确认后收敛）；#22 Governance 的 Memory Evaluation/Observability 两项。评论区 @Hao 是需求证明。
- **星环现状**：sweep 自动做 merge/archive/hard-delete，但**没有面向人的体检视图**——冲突对（disputed 组）、低置信条目、含相对时间的疑似过期条目、被 supersede 链长度等只有 `current_lifecycle_report`（:1539）的粗粒度计数。管理端能看「有多少」，看不出「哪些该清」。
- **改法**：扩展 `current_lifecycle_report` 或新增只读方法，产出四张清单（disputed 未裁决组 / confidence<0.5 的 active 条目 / 含相对时间副词的条目 / superseded_by 链 >2 的簇），复用 `_digest` 不落原文，零写操作。
- **立项判断**：可独立立项；**只读设计刻意避开三头执行痛点**（不给 user_memories 增写方）。UI 面可后置，先出 API。优先级低于 C1/U1。

### C3 观察记忆晋升门控（pending → active 需证据）——代价 M，**不建议独立立项**（捆绑判断，防过度工程样本）

- **原文依据**：#21 OpenClaw Deep 晋升三阈值（综合召回分+累计召回次数+独立查询数）；Personal Agent 差异 §3.1「多次一致观察后才固化」；评论区 @Fez「每 agent 只写候选区，验证通过才晋升，冲突靠证据不靠时间戳」。
- **星环现状**：curator 写入的 observed 记忆经 remember() 直接 active（有 provenance 护栏：召回不再 inflate evidence，但**首写即生效**）；`pending` 状态目前只服务于人工审批面。
- **为什么暂不立项**：① 语义上星环已有等效护栏——recall 打分里 importance/confidence 权重 + observed 证据不膨胀，比 OpenClaw 的场景克制；② 结构上它会**加重耦合审计最痛的三头执行**：新增「pending→active 自动流转」状态机规则后，user_memory/curator/user_profile 三方都要遵守同一流转语义，而该语义目前恰恰是散的（J20）。先做 U1/U2（收口）再做 C3 才是正确顺序——这正是 #22「先治理后增强」与耦合审计 R 系建议的同构结论。
- **立项判断**：**不独立立项**；作为 U1 完成后的二期候选。若 owner 认为误召回伤害明显，再提前。

### C4（防过度工程判断，非改造点）Memory→Skill 自动编译——现在不做

#21 的明星特性（Codex「重复超一次即编译 SKILL.md」）对星环的对应物是把高频流程编译成 workflow 定义。**现在不立项**：① 星环 workflow 定义已有定义级 eval 门禁（ promote 必须带 eval_scenarios），自动编译等于让机器生成需要人工门禁的制品，门禁语义冲突；② P8 最低够用引擎——手工把重复流程固化成 workflow 的成本目前很低（三跳评测集已验证 DSL 表达力），自动编译的收益还没出现；③ #23 L7 判据「同一类失败第二次出现才值得固化」可作为未来触发条件（见 §9）。留作观察项。

## 六、user_memory.py（1479 行）改造点

### U1 写入口收敛：user_memories 单一写面——代价 M，可独立立项（本报告第一优先）

- **原文依据**：#22 Governance 的 Memory Lifecycle 单点治理（「创建、更新、归档、删除」应有一致语义）；#21 @Fez 候选区/共享层模式（写入口分离，晋升有单点裁决）。
- **星环现状（= 耦合审计 §2/J20 原文）**：`user_memories` 三域共写——user_memory（主，16 处写）、memory_curator（批量 supersede/expire/merge/hard-delete，:1007-1351，_expire_row→_hard_delete_row）、user_profile.py:559-562 直写 `UPDATE user_memories SET status='archived', valid_to=?`。三头各自维护 supersede/tombstone 语义，无集中定义；耦合审计已给出现成路径：「user_profile 对 user_memories 的归档改调 UserMemoryService 方法」。
- **改法**：user_profile 归档改调 `UserMemoryService` 新增的 `archive(memory_id, ...)`（内部复用 `_expire_row` 同款语义 + audit 行）；curator 的 `_expire_row/_merge_pair/_hard_delete_row` 保持在其模块内但改为全部经由 UserMemoryService 暴露的写方法（或最小方案：仅收口 user_profile 一头——审计 R1 已证明单头收口是最低代价路径）。
- **代价量级**：M（跨 3 模块；牵连测试面 memory_evals 481 行 + test_user_memory + test_user_profile；undo 链路有 /api/audit undo 用例保护）。若取最小方案（只收 user_profile 直写）可降为 S-M。
- **立项判断**：**可独立立项，且建议排在 C1/C2 之后、C3 之前**。注意排序：耦合审计 R1（audit_events 写入口收敛）代价更低、已列为第一刀，本条是第二刀，不要并批。

### U2 行语义契约集中定义——代价 S，可独立立项（U1 的前置小步）

- **原文依据**：#21 Codex consolidation.md 四条治理规则的启发——「什么该记、怎么改、怎么删」写成**一处被所有执行方引用的规则文件**，而不是各头各自实现；#22 Memory Versioning（版本与历史追溯需要单一事实语义）。
- **星环现状**：user_memories 一行的合法状态机（六态枚举 + supersede 置 superseded_by/valid_to + tombstone 语义 + undo snapshot 回滚规则）散在三个模块的代码与 docstring 里；耦合审计 J20 原话「各写方自持语义，无集中定义」。
- **改法**：在 user_memory.py 集中定义——状态枚举已有（VALID_STATUSES），补的是**状态迁移白名单**（如 `active→archived 只能经 archive(); archived→deleted 只能经 forget(); supersede 必须带 superseded_by+valid_to`）与一个 `validate_transition()` 校验函数 + docstring 契约表；其他两模块先 import 引用（行为零变化），U1 收口时调用点自然对齐。纯声明式，**零行为变更**。
- **立项判断**：可独立立项；也可以作为 U1 的第一批提交先行（把 M 级重构拆出无风险的 S 级第一步）。

### U3（规模警戒项，防过度工程）召回候选窗口偏差——现在不立项，设警戒线

- **原文依据**：#21 OpenClaw 混合检索（BM25+向量+30 天半衰期+MMR）与 Hermes FTS5 回查，都是为「大规模记忆下召回质量」服务；#22 「大上快赶上向量库之前先想清楚」的克制立场（@nanhaio7 评论）。
- **星环现状（实读）**：`recall()` 候选池是 `ORDER BY last_used_at DESC LIMIT 200`（user_memory.py:748）——按最近使用排序截断，长尾未命中记忆可能永远进不了打分池；打分本身已是混合式（0.55 lexical + 0.20 importance + 0.15 confidence + 0.10 recency，:775-778），质量不差，差的是候选窗口的覆盖偏差。
- **为什么现在不立项**：单用户 active 记忆量当前远小于 200，窗口不构成实际偏差；OpenClaw 式全量混合检索是规模触发型改造，现在做是 P8 反例。
- **立项判断**：**不立项**；改法已想好（两轮取样：hits=0 一轮 + 最近使用一轮，或去掉 ORDER BY 改按相关性初筛——注意 kb/retrieval.py 的 FTS LIMIT 无 ORDER BY 教训，弃答护栏诊断报告已证明这类改动必须配稳定性探针）。设警戒线：单用户 active 记忆 >150 条时重提此项（进 backlog 备忘即可）。

## 七、Part 1 决策输入汇总

| 项 | 一句话 | 代价 | 立项建议 |
|---|---|---|---|
| C1 相对时间归一化 | prompt 一条规则 + 合并裁判一短语，治「过期偏好照常召回」 | S | ✅ 可独立，建议先做 |
| C2 记忆体检报告 | 只读四清单（disputed/低置信/相对时间/supersede 链），零写方 | S | ✅ 可独立，与 C1 同批 |
| C3 晋升门控 | observed 记忆 pending→active 需召回证据 | M | ❌ 暂缓；等 U1/U2 收口后作二期 |
| C4 Memory→Skill 自动编译 | 高频流程自动生成 workflow 定义 | L | ❌ 不立项；观察项，触发条件见 §9 |
| U1 写入口收敛 | user_profile 直写改走 UserMemoryService（最小方案）→ curator 写面同一服务 | M | ✅ 可独立；排在审计 R1 之后做 |
| U2 状态机契约集中 | 迁移白名单 + validate_transition()，零行为变更 | S | ✅ 可独立 / 作 U1 第一批 |
| U3 召回窗口偏差 | LIMIT 200 按最近使用截断的长尾偏差 | S-M | ⏸ 规模警戒（>150 条/用户再提） |

---

# Part 2 #23 精读：《Harness, Loops, Graphs: What Each Layer Fixes and What It Breaks》（m4lka @m4lkxx，2026-10-25）

## 八、文章要点与星环 workflow 引擎逐层对照

### 8.1 文章身份

英文高赞方法论长文（9.2M views / 3.7K likes / 14K bookmarks）。核心命题：「You are not using your agent. You are its loop.」——大多数「自主」设置里，人默默干着三个本该系统干的活：给模型一个工作场所（**Harness = what the agent CAN do → environment**）、判断它对不对（**Loop = what is actually TRUE → evidence**）、决定下一步（**Graph = what happens NEXT → authority**）。三层不是货架上的三件工具，是**一架梯子**：每层存在的原因是下一层以特定、可预测的方式坏掉。7 层阶梯 + 一个贯穿案例（bug report → fix → PR）。

### 8.2 七层要点（只列对本报告有用的判据）

- **L0 chat**：人是全部三个角色。L1 **harness: hands**：让 agent 触碰世界（shell/文件/测试/git）；harness 的定义：「把模型从架构图里拿掉，剩下的就是 harness」；「Ten narrow, documented tools beat forty overlapping ones」。
- **L2 harness: memory+walls**：上下文窗口是 RAM，harness 是磁盘（PROGRESS.md/goal/tried/known/next/never）；**墙**=「模型错了也依然成立的东西」：最小权限、隔离 worktree/沙箱、命令 allow-list、硬 token/时间预算；「A wall is not an instruction——『请别碰 migrations』是愿望，agent 没有的权限才是墙」。
- **L3 loop: the check**：循环四步 produce/check/correct/repeat，**唯一重要的是 check**；证据按「多难伪造」排序：deterministic（测试 exit 0/schema/build）> observable（trace 证明真跑了）> independent（独立上下文的评审者）> self-report（最弱）；「**A check is only as strong as the weakest thing it accepts as proof**」；「写 check 就是写 spec——写不出 check 说明还没理解任务」；check 必须**能失败且看着它失败一次**（修复前就通过的测试证明不了任何事）。
- **L4 loop: feedback**：裁决（"wrong"）≠ 反馈（"wrong here, in this way, and you already tried that"）——EXPECTED/SAW/FENCE/DEAD ENDS 四件套（DEAD ENDS 是「循环自己的记忆」，让第 3 次尝试不能悄悄变回第 1 次）；退出规则三条：green→done；**same SAW twice→stop and escalate**（拿到完全相同结果=已停止从循环中学习）；budget spent→escalate；「A loop can fix the work. **A loop cannot fix the question**」。
- **L5 graph: shape**：NODE（一进一出有界任务）/EDGE（真实依赖）/STATE（节点间存续）；对每条边做 **early-start test**：「B 在 A 完成前启动会坏掉什么？」——答案是「没什么」则这条边是习惯不是依赖，等它就是浪费；四个设计判断：在会各自坏掉的地方切节点；**每个 worker 自己的房间**（共享上下文的四个 agent 不是团队，是戴四顶帽子的一 个 agent，第一个写下的意见变成所有人的意见）；**same-answer question**（同输入必须同输出的步骤=代码：合并/排序/去重/计数，模型只用于「不同答案也可能都对」的步骤）；gate 放在**工作离开节点的位置**而不是最后（最后才 gate=所有错误已混在一起）；「A loop asks『is this piece right?』A graph asks『are these the right pieces?』——两个都要，每个节点内部跑自己的 L4 循环」。
- **L6 graph: gates**：**freeze what passed**（过 gate 的产出变只读，下游不许重开；失败只重跑失败节点；「重跑已通过的工作是让它坏掉的全新机会，毫无回报」）；**gate on the price of undo** 三档：ONE-CLICK UNDO（revert commit——docs/tests/单函数，green 即发）/ CLEANUP UNDO（shared helpers/schemas/auth flow——green+trace+第二意见）/ **NO UNDO**（migrations/deletes/已发邮件/$——**没有分数可打，0.95/0.99 都不存在，只有人签字**）；「model labels the change, **code decides what the label unlocks**」（模型说「这动了 auth」，「auth」要一道还是两道审批是运行前写在代码里的）；「把注意力只花在 undo 不存在的地方——你是图里最贵最慢的节点」。
- **L7 learning**：失败属于层，教训只有落在拥有它的层才粘得住（看不了生产日志→加只读日志工具=HARNESS；重试上周死路→never 清单=HARNESS memory；没复现测试就宣布修好→新增必需 check=LOOP；审计重叠→新增切分规则=GRAPH）；「**A lesson is a constraint, not a transcript**——不把上周日志喂给下周运行，喂的是那些日志教会你的那一条规则」；判据：「**The same class of failure never costs you twice**」。

自测表（原文）：copy-paste 于 chat 和终端之间→L1；重试已试过的路→L2；"done"在你检查前无意义→L3；重试烧在同一个错上→L4；每步都对但整体慢→L5；一个失败=返工、一切需要你→L6；同一个错每周出现→L7。

攀登规则（原文，防过度工程的直接依据）：**「You cannot skip levels」**——十个没有 check 的 agent 只给你十倍清理量；**「You design from the middle」**——先在纸上写出 L3 check，说得出 green 是什么，才知道 harness 需要哪些工具证明它、graph 该把 gate 放哪；**「Most tasks are done at Level 4」**——只在当前层的失败代价 > 建下一层的代价时才爬。

### 8.3 星环 workflow 引擎逐层对照（证据：webchat/workflow.py e380ce9 + docs/research/2027-01-02-agent-ecosystem-comparison.md + 迭代日志）

| #23 层 | 星环对应物 | 判定 |
|---|---|---|
| L1 harness: hands | SandboxRunner（container/OS 原语）、tool_step/script_step、MCP 池；落后面：沙箱档位（LocalHardenedRunner 设计稿待做，生态调研 §5.2） | ✅ 达标，加固项已有案 |
| L2 harness: memory+walls | 隔离 worktree、`tool_whitelist_json` 随定义审批冻结（未注册工具拒绝批准，fail-closed）、`scope_snapshot_json` 随实例持久化、P8 预算（default_budget max_llm_calls/max_total_tokens，超限 budget_exhausted 挂起）——「模型错了也成立的墙」已成型 | ✅ 达标且领先（冻结快照跨恢复不漂移，生态扫描无等价物） |
| L3 loop: check | **定义级 eval 门禁**（`eval_scenarios` 无场景不可 promoted；dry-run 也走 cost_guard）——正是「check 必须能失败且在 promote 前看着它失败」的平台化 | ✅ 达标且领先（生态调研 §维度 6：扫描对象中无等价物） |
| L4 loop: feedback | 有：journal 失败条目不复用（失败步重放为真实重执行）、error_backoff 挂起、队列 dead letter（**任务级**）。缺：**节点级 retry/退避策略无 DSL 字段**（生态调研维度 4 已列落后面）；**无 DEAD ENDS 等价物**（死路记录进节点状态）；**无 same-SAW-twice 升级**（同输入同输出的重试循环没有显式熔断，靠预算兜底） | ⚠️ **最明确欠层**（但小刀） |
| L5 graph: shape | 8 节点 DSL + edges DAG + condition 剪枝 + `_ready_nodes` 拓扑推进（fan-out 结构支持，:2983-3007；汇聚点 skipped 前置不阻塞、全 skipped 级联剪枝）+ bot_step 委派常驻 bot = 「每个 worker 自己的房间」的引擎化（bot 现场 stateful 隔离已测试钉住） | ✅ 达标 |
| L6 graph: gates | approval_gate（manager/admin 分级 + pending_approvals 可见性面）、irreversible 节点 started 写前哨兵、审批随实例冻结 = 「code decides what the label unlocks」的星环实现正是 scope 快照。缺口：undo 是二值（irreversible vs 可撤销 + audit undo_event），无 #23 三档分级 | ✅ 核心达标；三档分级**不建议做**（见 §9） |
| L7 learning | 雏形：eval_scenarios 门禁 = 「同一失败固化为一条可回归场景」；缺失：**失败教训强制归层**的规则（失败后改 prompt 还是加工具还是加 check 还是切节点，无归因约定，实际靠 worker 自觉） | ⚠️ 雏形有，规则缺（零代码可补） |

### 8.4 越层 / 欠层结论

**欠层（按优先级）**：
1. **L4 节点级重试语义**——与生态调研「落后面」互相印证。最小改法：DSL 节点参数加 `retry: {max_attempts, backoff}`（默认 0 保持现状，dark launch 不动存量），journal 已天然支持失败条目+重试条目序列（`_try_replay` 注释明示「失败条目匹配当前步时被透明消费——若其后紧随同哈希的成功重试条目则复用」），**journal/重放语义零改动**，纯 DSL 字段 + handler 循环。代价 S-M。可独立立项。盲区复核补注（评审进程 2027-01-02）：机制零改动成立；retry 进入 params 后该节点 input_hash 变化，重放语义不变但既有无版本概念的本地复用路径需在实现时以测试覆盖（对齐三跳批次产品观察②的边缘，该边缘已与多 worker 实例租约同列主账）。
2. **L7 归层规则（零代码）**——把「同一类失败第二次出现时，必须明确归层（工具面/check 面/图结构面）再动手修」写进迭代/评审纪律；产物形态是 backlog 条目或 eval 场景，不是新组件。代价 0。
3. L4 的 DEAD ENDS / same-SAW-twice——**暂不做**：引擎内单节点幂等重试由（1）覆盖后，同错双现的实际场景更多落在 selfiter/mini 闸门（已有自检循环），先观察 workflow 生产误重试率再决定，防过度工程。

**越层风险（当前无违例，列防复发线）**：引擎目前没有把「learning」做进运行时（没有把历史运行日志自动灌进 prompt 的机制）——这正是 #23 「lesson is a constraint, not a transcript」反对的形态，**保持现状**；同理，不把 loop（自检重试）下沉进 graph 节点之外的引擎全局层（现在是节点级/定义级各管各的，职责干净）。

### 8.5 防过度工程清单（#23 原话背书 P8）

| 不做 | #23 依据 |
|---|---|
| 三档 undo 分级 DSL 字段 | 星环「二值 irreversible + 人审兜底 + audit 留痕」已覆盖 NO-UNDO 档的核心（人签字）；三档是锦上添花，等出现「cleanup 级改动误发」的真实案例再议 |
| 习惯箭头检测（early-start test 自动化） | 那是设计评审方法，不是引擎功能；写进 workflow 定义评审 checklist 即可 |
| per-call 人审（can_use_tool 式） | 审批粒度保持「定义/脚本级」；生态调研已确认这是落后面但代价高，#23 的「把注意力只花在 undo 不存在的地方」支持维持现状 |
| 全图重编排 / subgraph 嵌套提前做 | 「Most tasks are done at Level 4」「climb only when current-level failure costs more than building the next」——阶段三 backlog 里的 subgraph/委托按此判据到时再评估 |
| 把记忆/教训自动编译进运行时 | C4 + L7 同一判断 |

## 九、总决策输入（不代替 owner 下结论）

1. **记忆域小批两连**：C1+C2（S×2，一批次，纯 curator 内部 + 只读 API）→ U2（S，契约集中零行为变更）→ U1（M，写入口收口，排审计 R1 之后）。C3/C4/U3 缓立项，理由与触发条件已给。
2. **引擎小刀一刀**：节点级 `retry` DSL 字段（L4 欠层，journal 语义零改动）；L7 归层规则零代码进迭代纪律。
3. **两条规矩互相印证**（既有规则获得第三方背书，无需动作）：worker↔worker 只传原文事实 ≈ 「lesson is a constraint, not a transcript」；评审请求单点盲区自查 ≈ 「check 只有在它能失败时才有意义」。

## 十、如实记录（P2）

- 三篇全文均为 Orca 内置浏览器（已登录 X 会话）站内搜索一次命中直读，无镜像、无绕路；agent-reach web 渠道限流未用、curl 搜索引擎全空（细节见 §0.2）。
- #21 作者自注 CC Auto Dream 基于「第三方二进制与实测报告」（非官方文档），本报告照录此保留。
- #22 为立场框架文，无实验数据，其「五类记忆」分类与 #21 的实现清单互不冲突但口径不同（按记忆类型 vs 按派生层级），本报告 §四 已注明星环属后者。
- 评论区引文为实拉原文片段，已注明作者；点赞数等平台数据为 2027-01-02 快照，会漂移。
- 本报告全部结论未在星环做任何实测（纯调研）；改造点代价量级是按耦合审计矩阵的静态估计，立项后以实际测试面为准。
