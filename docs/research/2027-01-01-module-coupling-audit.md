# 模块耦合深度审计（重构代价基线）

- 日期：2027-01-01
- 基线 commit：`f73da5f`（= origin/main @ 2027-01-01，worktree mako，分支 `rexxie0118/xinghuan-coupling-audit-baseline`）
- 性质：纯调研文档。不改产品代码、不改架构文档。作为后续重构（拆分/换后端/改 schema）的引用基线。
- 方法：AST 解析 import（区分模块级 vs 函数级 lazy import）+ SQL 字面量按 AST 字符串扫描（读/写语句区分）。行号全部对准 `f73da5f`，可直接抽查。

---

## 0. 方法与可复现性

| 项 | 做法 |
|---|---|
| import 图 | `ast.parse` 全部 `webchat/**/*.py`（排除 tests/tests_slow/_archived/docs/examples/static/plugins/data）与 `kb/**/*.py`；`Import`/`ImportFrom` 全遍历（含函数体内）；相对导入按 PEP 328 解析；区分「模块级（import 时执行）」与「函数级 lazy / TYPE_CHECKING」两类边 |
| DB 矩阵 | 从 `CREATE TABLE` 常量收集表名（30 张）；对每个模块的每个**字符串字面量**（含 f-string 常量片段）跑 `INSERT INTO / UPDATE / DELETE FROM`（写）与 `FROM / JOIN`（读，剔除同字面量内写语句自身的 FROM）；行号取字面量起始行 |
| 环检测 | Tarjan SCC，分别跑「全部边」与「仅模块级边」两个图 |
| 局限 | SQL 若经变量拼接/参数化表名则扫不到（本仓库未发现此模式）；`executemany` 与多语句字符串按同一字面量计一次；前端 `webchat/static/app.js` 的 HTTP 契约不在静态图内，另行标注 |

本文所有「模块级」= import 时即执行；「lazy」= 函数体内或 TYPE_CHECKING 内，import 时不执行但运行时依赖存在。

---

## 1. 静态依赖图深化

### 1.1 规模

- webchat 包：**82 个模块**（顶层 70 + `sandbox/` 8 + `runtime/` 6）；顶层 `webchat/*.py` 合计 35,303 行，`sandbox/` 1,640 + `runtime/` 866，总计约 37.8k 行（`wc -l` 实测）。
- kb 包：**29 个模块**，与 webchat 平级、独立可运行（`python -m kb`）。
- 总边数（webchat+kb，含 lazy）：~260 条；仅模块级边：~230 条。

### 1.2 快速扫描复现与修正

| 快速扫描结论 | 本次复核 | 差异解释 |
|---|---|---|
| 循环依赖 0 | **import 时 0 成立**；运行时级 lazy 环 **3 组**（见 §1.5） | 快扫只看模块级边；函数体内 import 构成运行时环但不炸 import |
| util 扇入 23 | 模块级 23 ✓（另有 lazy 2：context_tree / conversation_compact） | 一致 |
| db 扇入 21 | 模块级 21 ✓（另有函数内 lazy 3：grounding:283 / selfiter:524 / selfiter_worker:86） | 一致 |
| main.py 扇出 33 | **42**（41 个 webchat 目标含包自身引用 + kb.ingest；另含 2 处函数内重复 import，不计新增目标） | 快扫口径未含 sandbox/runtime 子模块逐个计数 |
| agent.py 扇出 20 | **26**（模块级 25 + lazy 1） | 同上，runtime.* 三模块单列 |
| workflow.py 只依赖 db+util | 模块级 `db`、`util`、`webchat`(包) ✓；另有 lazy `sandbox`（workflow.py:3078 wire 时 build runner）与 db 定义 4 张 workflow 表 | 基本成立，补 lazy 一条 |

### 1.3 扇入 / 扇出 Top 表（基线数字）

扇入 Top（模块级 + lazy，括号为 lazy 数）：

| 模块 | 扇入 | 行数 | 备注 |
|---|---|---|---|
| webchat.util | 25 (2) | 46 | 纯工具（iso/new_id），无依赖 ✓ |
| webchat.db | 24 (3) | 759 | schema 唯一权威 + connect/init_db，零扇出 ✓ |
| webchat.config | 10 (3) | 408 | Settings，零扇出 ✓ |
| webchat.observability | 8 | 204 | AuditLog + contextvars |
| webchat.sandbox | 9 (2) | 158 | 协议 + 注册表（含 `webchat` 包 6 处裸 import 之一） |
| webchat.tools | 6 | 904 | ToolRegistry，被 agent/main/worker/evals/external_agent/code_mode 引 |
| webchat.user_memory | 6 | 1479 | 记忆域主服务 |
| webchat.agent_defs | 6 (1) | 446 | Agent 定义导入/解析 |
| webchat.cost_guard | 5 (1) | 330 | token 成本闸门 |
| webchat.runtime.failures | 5 | 211 | 熔断/重试分类 |
| webchat.agent | 5 (2) | 2577 | 被主要入口引；2 个 lazy 是反向环（§1.5） |
| webchat.history_search | 4 | 268 | PG FTS 检索 + messages GIN 索引维护（history_search.py:24-30） |
| webchat.runtime.cancel | 4 | 69 | CancellationToken |
| webchat.artifacts / object_store / complexity / pi_agent / pi_handoff | 3 | — | — |

扇出 Top：

| 模块 | 扇出 | 行数 | 备注 |
|---|---|---|---|
| webchat.main | 42 (2) | 3370 | FastAPI 全部路由 + 组装 |
| webchat.agent | 26 (1) | 2577 | AgentRunner 编排 |
| webchat.worker | 16 | 413 | 队列消费者 + 组装（与 main 重复组装 12+ 个组件，见 §5） |
| webchat.selfiter | 10 (全部 lazy) | 1128 | CLI 驱动的自迭代 |
| webchat.evals | 10 | 322 | 评测驱动 |
| webchat.memory_evals | 7 | 481 | 记忆域评测 |
| webchat.pi_agent | 6 (2) | 1526 | pi 子进程 RPC 客户端 |
| webchat.mini_agent | 5 | 426 | mini 路径 |
| webchat.run_checkpoints | 5 | 219 | checkpoint 存取 + 状态编解码 |
| webchat.workflow | 3 (1) | 3133 | DSL 引擎（模块面极窄） |

全量 82 模块基线表（模块 / 行数 / 扇入 / 扇出，含 lazy）：

```
webchat.agent            2577/ 5/26    webchat.agent_defs        446/ 6/ 1
webchat.app_settings       58/ 2/ 2    webchat.artifacts         112/ 3/ 1
webchat.bot_scripts       177/ 2/ 1    webchat.bots              453/ 2/ 3
webchat.code_mode         470/ 1/ 3    webchat.complexity        276/ 3/ 0
webchat.concurrency       148/ 1/ 0    webchat.config            408/10/ 0
webchat.connectors        451/ 2/ 2    webchat.container_workspaces 360/ 2/ 3
webchat.context_tree      847/ 0/ 2    webchat.conversation_compact 313/ 1/ 1
webchat.conversation_summaries 255/ 2/1 webchat.cost_guard        330/ 5/ 0
webchat.db                759/24/ 0    webchat.evals             322/ 0/10
webchat.evals_kb_cn        50/ 0/ 0    webchat.evals_v2          403/ 1/ 1
webchat.evals_v2_generate 540/ 0/ 1    webchat.external_agent    252/ 2/ 4
webchat.ghcli             239/ 0/ 1    webchat.github_importer   437/ 2/ 1
webchat.grounding         291/ 0/ 2    webchat.history_search    268/ 4/ 0
webchat.jobs              365/ 2/ 0    webchat.kb_pg_migrate     196/ 1/ 1
webchat.kb_pgvector_migrate 103/0/ 1   webchat.kbcli             172/ 0/ 1
webchat.main             3370/ 1/42    webchat.memory_curator   1728/ 2/ 4
webchat.memory_evals      481/ 0/ 7    webchat.memory_semantic    88/ 1/ 0
webchat.mini_agent        426/ 2/ 5    webchat.object_store       63/ 3/ 1
webchat.observability     204/ 9/ 2    webchat.oidc              286/ 1/ 3
webchat.oidc_idp          400/ 0/ 1    webchat.pg_migrate        313/ 0/ 3
webchat.pg_roles          188/ 2/ 1    webchat.pi_agent         1526/ 3/ 6
webchat.pi_extensions     188/ 1/ 0    webchat.pi_handoff        156/ 3/ 0
webchat.pi_report         120/ 0/ 2    webchat.pi_usage          268/ 3/ 2
webchat.procedural_memory 483/ 1/ 1    webchat.ratelimit          52/ 1/ 0
webchat.repository        361/ 0/ 1    webchat.route_tier        197/ 1/ 0
webchat.run_checkpoints   219/ 2/ 5    webchat.runtime            23/ 2/ 0
webchat.runtime.cancel     69/ 4/ 1    webchat.runtime.failures  211/ 5/ 0
webchat.runtime.hooks      64/ 2/ 0    webchat.runtime.injection  72/ 3/ 0
webchat.runtime.kernel     67/ 0/ 2    webchat.sandbox           158/ 9/ 0
webchat.sandbox.apple     306/ 0/ 4    webchat.sandbox.apple_network 46/ 3/ 0
webchat.sandbox.apple_pool 170/ 1/ 1   webchat.sandbox.apple_runtime 254/ 3/ 1
webchat.sandbox.docker_runtime 277/1/0 webchat.sandbox.local     429/ 2/ 2
webchat.security           62/ 2/ 0    webchat.selfiter         1128/ 0/11
webchat.selfiter_queue    188/ 3/ 0    webchat.selfiter_worker   244/ 0/ 4
webchat.semantic_cache    623/ 1/ 4    webchat.skill_router      404/ 3/ 1
webchat.skills_registry   454/ 2/ 2    webchat.tools             904/ 6/ 3
webchat.user_memory      1479/ 6/ 2    webchat.user_profile      629/ 2/ 3
webchat.util               46/25/ 0    webchat.vaultcli          542/ 0/ 0
webchat.webcli            113/ 0/ 1    webchat.websearch         687/ 3/ 0
webchat.worker            413/ 0/16    webchat.workflow         3133/ 2/ 4
```

kb 包内部（29 模块）摘要：扇入 Top = `kb.util` 16、`kb.textutil` 10、`kb.vectors` 5；扇出 Top = `kb.context_assembler` 3（其中 2 条 lazy 反向到 webchat，见 §1.5）。kb 内部模块级分层干净（lib→domain 单向）。

### 1.4 分层视图（模块级边）

```
L4 入口      main(3370) worker(413) __main__ | CLI: kbcli vaultcli webcli ghcli
             迁移: pg_migrate kb_pg_migrate kb_pgvector_migrate
             ↓（入口层向下任意引，健康）
L3 执行      agent(2577) workflow(3133) pi_agent mini_agent external_agent
             tools code_mode | sandbox/*(协议+4 实现) runtime/*(kernel 6 件套)
             selfiter* evals*（编排/评测，依赖 L3+L2）
             ↓
L2 领域服务  knowledge user_memory user_profile memory_* context_tree
             conversation_* skill_router complexity route_tier cost_guard
             grounding websearch connectors container_workspaces
             agent_defs bots bot_scripts skills_registry pi_usage pi_report
             oidc oidc_idp pg_roles
             ↓
L1 存储基础设施 repository history_search jobs run_checkpoints
             semantic_cache artifacts object_store app_settings
             ↓
L0 底座      db config util observability security ratelimit concurrency

kb（独立包） kb-lib: util textutil config db vectors terms providers/*
             kb-domain: ingest retrieval rag answer ontology extraction
             memory graph_summary dreaming context_assembler context_budget
             audit cli evaluate backfill_embeddings parsers
             webchat→kb 模块级边 17 条；kb→webchat 模块级边 0 条（lazy 4+ 条）
```

推导出的分层张力（非 architecture.md 明文违例，是新基线记录）：

1. **run_checkpoints（L1 存储）模块级 import L2 领域类型**：`from .complexity import DEFAULT_LEVEL, ComplexityResult`（webchat/run_checkpoints.py:34）、`from .skill_router import SkillMatch`（:36）。checkpoint 编解码知道领域类型，导致 L1→L2 反向张力；因 complexity/skill_router 不回头引它，未成环。
2. **sandbox.apple / sandbox.local（L3 执行）import object_store（L1）**：sandbox.apple.py / sandbox.local.py 直接用对象存储落 artifact——执行实现依赖存储设施，方向正确，但意味着换 ArtifactStore 时 sandbox 与 artifacts 要同批改（§5 R3 牵连面）。
3. **main 与 worker 各自重复组装**：两处都 build KnowledgeRegistry/SandboxRunner/ToolRegistry/UserMemoryService/AgentRunner/AppSettingsStore/BotStore/ScriptStore（webchat/main.py:612-625 一带；webchat/worker.py:55-70）。组装逻辑双份，改任一构造签名需同改两处（历史上已发生过两处行为漂移：worker 内联了 bot persona/approval 镜像逻辑，webchat/worker.py:137-182 注释明说「Mirror the in-process bot handling (main.py)」，persona/SKILL.md merge 同规则在 :152-158）。

### 1.5 环检测

**import 时（模块级边）：0 个环** —— 快扫结论成立。全部模块可被任意顺序安全 import。

**运行时级（含 lazy 边）：3 组环**，全部靠 lazy/TYPE_CHECKING 人为断开：

| 环 | 边的证据 | 断开方式 |
|---|---|---|
| agent ↔ run_checkpoints ↔ semantic_cache | agent.py:45-53 模块级引 run_checkpoints；agent.py:66 模块级引 semantic_cache；run_checkpoints.py:39-40 TYPE_CHECKING + run_checkpoints.py:137 函数内 `from .agent import AgentResult`；semantic_cache.py:414 函数内 `from .agent import AgentResult, _step`（注释明说「延迟导入避免与 webchat.agent 的模块级循环」） | 类型反向依赖：低层模块需要高层的结果类型（AgentResult）做 checkpoint/缓存解码 |
| tools ↔ code_mode | tools.py:901 函数内 `from .code_mode import register_code_mode_tool`（build_registry 时按门禁注册）；code_mode.py:32 模块级 `from .tools import ToolRegistry, ToolResult` | 功能开关插拔用 lazy 注册 |
| webchat ↔ kb（包级） | webchat→kb 模块级 17 条（agent.py:30-31、knowledge.py:30-39 等）；kb→webchat 全部函数级 lazy：kb/answer.py:343（注释「imported lazily: kb remains web-runtime independent」）、kb/context_assembler.py:475,515,570、kb/graph_summary.py:429-430、kb/audit.py:32、kb/retrieval.py:645、kb/backfill_embeddings.py:86 | kb 的「独立」只成立于 import 时；运行时 kb.answer 调 webchat.grounding、kb.context_assembler 调 webchat.context_tree/conversation_compact |

### 1.6 与 architecture.md 分层声明对照

architecture.md（webchat/docs/architecture.md）明文约束逐条核对：

| 声明 | 核对结果 |
|---|---|
| 「关键约束：AgentRunner 不直接调用 subprocess」（architecture.md L26-28） | **达标**：agent.py 无 `import subprocess`；RunRequest 走 SandboxRunner 协议（agent.py:1919 构建 RunRequest）。 |
| FastAPI → AgentRunner → KnowledgeRegistry/SandboxRunner 分层 | 达标；main.py 直接 new KnowledgeRegistry 并调 service.retrieve 属入口层合法使用。 |
| 「Agent 定义只改 agent_defs 层」「外部 Agent 服务未来做 AgentBackend」 | 与现状一致（external_agent.py 尚未协议化，architecture.md 自己声明了这一点）。 |
| 未声明但值得记入基线 | **subprocess 绕过 SandboxRunner 协议的位置共 5 处**：tools.py:23,178（工具实现内 Popen）、pi_agent.py:21,124（pi 常驻子进程 RPC）、selfiter_worker.py:19、selfiter.py:26、vaultcli.py:18。architecture.md 只约束 AgentRunner，这些位置合法，但换 Docker/K8s runner 时它们**不在**协议保护内——换后端代价评估必须把它们算进去（§5）。 |

结论：**无 architecture.md 明文违例**。真正的耦合风险不在静态分层（干净），而在 §2 的表级共享、§3 的队列契约与 §4 的 JSON blob 隐式契约。

---

## 2. DB 表级共享矩阵

表共 **30 张**：28 张 DDL 在 webchat/db.py（schema 唯一权威），2 张例外由使用方自带 DDL：`query_cache`（semantic_cache.py:20 注释 PG 预建 + :85 SQLite 惰性建表）、`user_profile`（user_profile.py:27）。pg_migrate.py 无建表，仅按 `TABLES` 清单拷贝 20 张（webchat/pg_migrate.py:29-52）——**该清单落后于 30 张现状**（缺 bots/workflow_*/run_checkpoints/app_settings/query_cache/user_profile/conversation_nodes/branches/compacts/skills_registry），迁移覆盖面是隐性问题。

写法约定：下表「W」=运行时写（INSERT/UPDATE/DELETE）；`db.py` 在 init_db 内的 UPDATE/SELECT（如 db.py:476,698 的 user_memories 幂等迁移回填）是**一次性 schema 迁移**，单列为 M，不算运行时写方。

| 表 | 写模块（行号） | 读模块（行号） | 风险标注 |
|---|---|---|---|
| **user_memories** | user_memory（16 处，399-1420）／memory_curator（1015,1200,1211,1320,1392）／user_profile:559-562（归档）／db.py:476,698（M 迁移） | user_memory（32 处）／memory_curator（1000,1373,1546）／user_profile（153,359,382,550,577）／db.py:476（M） | **跨域共写，最高风险**：画像域（user_profile）对记忆域主表直写 `status='archived'`；curator 域批量 supersede。语义契约（P5 supersede/tombstone 规则）散在三个模块 |
| **audit_events** | observability:86（AuditLog.record）／grounding:27+242（私有 _INSERT）／user_memory:227（_audit）／memory_curator:1516,1649（私有 INSERT） | observability（132,152,157 query/get）／memory_curator（1459,1598,1613）／main.py:1853-1875（/api/audit undo 链路，经 audit.get + memory_store.undo_event） | **4 个模块各持一份相同的 INSERT 字面量**，schema 漂移风险最高（§4 J2、§5 R1） |
| **agents** | agent_defs（275,303 save）／main.py:2241（entrypoint 端点直 UPDATE） | agent_defs（296,391,420）／skill_router:196／main.py:2244 | 管理端点绕过 store 层直写单列，改动面小但属「表级共享」 |
| **department_agents** | agent_defs:350（seed）／main.py:2196（管理端点） | agent_defs（345,404,425）／skill_router:219／main.py:2162,2200 | 同上 |
| **conversation_summaries** | conversation_summaries:156-165（owner `_save` :155）／memory_curator:577（锚点追加）／user_memory:1464（失效标记 stale） | conversation_summaries:115／memory_curator:562 | **跨域共写**：curator 直接 UPDATE 另一模块的 `key_items` JSON blob（§4 J12）；user_memory 只置 stale 列（轻） |
| **memory_attachments** | memory_curator（1327,1399）／user_memory:1190 | user_memory（1210,1220） | 记忆域内部分工，风险低 |
| messages | repository:305（唯一写方） | repository（176,200,257,337,347,355）／history_search（190,198,218）／user_memory:344／user_profile（173,211）／db.py:698（M） | 写收敛良好 ✓；读方多属检索/画像域，可接受 |
| conversations | repository（155,218,232,244,266,319） | repository／history_search／main.py:891／user_profile:185 | 同上 |
| users | repository（39,64,73） | repository／main.py:1891／workflow.py:2214（_load_user 取 role/department） | workflow 读 users 属权限快照需要，可接受 |
| pi_usage_events | pi_usage:64（唯一写方） | pi_usage（89-212）／pi_report:41／user_profile:194（月度用量） | ✓ |
| agents_runs (agent_runs) | artifacts:94（record_run） | artifacts:106 | ✓ 单读写对 |
| 其余 19 张（users/sessions/bots/connectors/container_*/conversation_nodes/branches/compacts/skills_registry/query_cache/user_profile/user_runtimes/pi_escalations/workflow_*/run_checkpoints/app_settings/memory 之外） | 各自 owner 模块单写 | owner 自读（+workflow_instances 读 users 见上） | **单写单读，健康**：context_tree、conversation_compact、bots、connectors、container_workspaces、skills_registry、semantic_cache、workflow 四表、run_checkpoints、user_profile、app_settings、pi_usage/pi_escalations 等 |

**跨域共写表汇总（隐式耦合重点）**：`user_memories`（3 域共写）、`audit_events`（4 域共写）、`conversation_summaries`（3 模块共写）、`agents`、`department_agents`（store + 管理端点双写）。前三张是 P5（append-only/tombstone）语义的多头执行点，任何 schema/语义改动需三/四个模块同批改 + 三套测试对齐。

---

## 3. 队列消息契约

系统共 **3 个队列 + 2 个持久化状态层**。

### 3.1 Redis JobQueue（webchat/jobs.py；生产者 main.py，消费者 worker.py）

- 消息载体：Redis hash `webchat:jobs:job:{id}` + 三条 list `webchat:jobs:{ready,processing,dead}`（jobs.py:141-147）。Job 字段（jobs.py:21-39）：`id,user_id,conversation_id,kind,payload,status,result,error,created_at,updated_at,attempts,max_retries,lease_until,worker_id`；payload 为**无 schema JSON dict**。
- 生产者→消费者对：
  - `kind="agent_run"`：main.py:1537-1550 产出，payload = `{content, mode, agent_id, bot_id, user_message_id, kb_id}`；worker.py:99-281 消费。
  - `kind="workflow_run"`：main.py:3136-3145 产出，payload = `{instance_id, definition_id}`；worker.py:283-310 消费（引擎 dark-launch 关闭时 fail(retryable=False)，worker.py:290-296）。
- 生命周期：enqueue（lpush ready + hash 落库 + 7 天 TTL，jobs.py:164-183）→ dequeue（`blmove ready→processing` + attempts+1 + `lease_until=now+600s` 可配 `WEBCHAT_JOB_LEASE_SECONDS`，worker.py:394 / jobs.py:143,206-241）→ complete（写 result + lrem processing，jobs.py:250-265）或 fail（retryable 且 attempts≤max_retries(默认 3,`WEBCHAT_JOB_MAX_RETRIES`) → 回 ready；否则进 dead，jobs.py:267-294）→ lease 过期恢复 `requeue_expired`（dequeue 前置调用，jobs.py:206,296-338：过期任务按 attempts≥max 分流 dead/ready）。
- 幂等键语义：**消息级**幂等靠 `message_id = f"jobmsg-{job.id}"` 确定性 ID（worker.py:314-316），重投递先查已有消息、撞唯一约束再查一次（worker.py:317-334）；**业务级**幂等不在队列层——workflow_run 由实例 `idempotency_key` 承担（§3.3）。job.id 本身是 `job_{uuid4}`（jobs.py:357-365），**非确定性**：同一业务动作重试产生新 job id，因此 agent_run 的重跑幂等完全依赖 run_checkpoints + jobmsg 约定。
- 死信：`dead` list + hash status=failed；无独立重放接口（`queue.metrics()` 暴露 ready/processing/deep 计数，jobs.py:343-350）。InMemory 实现无重试：fail 即死（jobs.py:116-122），本地测试与生产行为不同——评估可靠性改动时注意口径。

### 3.2 selfiter 文件队列（webchat/selfiter_queue.py；生产者 agent.py:308，消费者 selfiter_worker.py）

- 目录即队列：`{data_dir}/selfiter_queue/{queued,running,done,specs}`（selfiter_queue.py:57-61）；job = JSON 文件 `{id,status,title,instructions,spec_path,backend,created_by,conversation_id,created_at,started_at,finished_at}`（selfiter_queue.py:103-116）；spec 全文另存 `specs/{job_id}.md`（:99-100）。
- 生产者：agent.py:308-315 聊天内 `/selfiter` 触发 `enqueue(queue_root(settings), ...)`。消费者：selfiter_worker.py:223-243 常驻轮询（--loop）或单次（--once），每个 job 以 subprocess 跑 `webchat.selfiter run`（selfiter_worker.py:8-9,193）。
- 契约风险：状态迁移靠**目录移动 + JSON 改写**，无 lease/死信（crash 后 running/ 目录残留需人工挪回）；`backend` 字段字符串约定（"mini"/"pi"）无枚举校验。与 Redis 队列是**两套并行语义**。

### 3.3 run_checkpoints 状态层（webchat/run_checkpoints.py；生产/消费 agent.py ↔ worker.py）

- 表 `run_checkpoints` 一行一 job：`(job_id PK, user_id, conversation_id, phase, state_json, updated_at)`（db.py:127-137）。
- 阶段机：`rag_done(0) → pipeline_done(1) → sandbox_done(2) → final_done(3)`（run_checkpoints.py:44-54）；save 是 upsert（ON CONFLICT(job_id)，:166-195），load 返回 `{phase, state}`（:196-211），clear 在 complete/死信时删行（worker.py:266,279,375；:213-217）。
- resume 契约：`resume={"phase":..., "state":...}` 传入 AgentRunner，`phase_reached` 决定跳段（run_checkpoints.py:57-60；agent.py 消费）；final 态短路重放只补写消息（worker.py:158-162 + `_complete_from_checkpoint` :344-372）。
- 状态编解码：`result_to_state/result_from_state`（:122-163）把 AgentResult 九字段扁平 JSON 化，读侧防御性 `str()/list()/dict()` 无 schema；`skill_match_to_state/from_state`（:63-98）、`classification_to_state/from_state`（:101-138）各自成对。**字段增删 = agent.py、worker.py、run_checkpoints.py 三处联动**（§5 矩阵）。

### 3.4 workflow 事件与 journal（webchat/workflow.py）

- `workflow_events` append-only（P5）：唯一写方 WorkflowEngine._append_event（workflow.py:2062-2126，进程内锁串行分配 seq + `uq_workflow_events_seq` 唯一索引兜底，db.py:447-448）与定义级 _append_definition_event（:2121-2150，instance_id=''）。字段：`(id, instance_id, definition_id, seq, ts, actor, event_type, payload_json)`（db.py:427-441）。读方：`list_events`（:2168）→ main.py:3176-3182 API `/api/workflows/instances/{id}/events`；引擎内部续跑扫描（:2489）。已知遗留（记事本 2027-01-02 接线小节）：PG 撞唯一索引需整事务回滚，靠队列任务级重试兑底，未实测。
- `workflow_journal`：append 位置序 `position` 唯一（`uq_workflow_journal_position`，db.py:463-464）；WorkflowJournal.append（workflow.py:846-878）/mark_failed（:880-897）；重放按 `(node_id, input_hash)` 游标匹配（:830,2194 读），`compute_input_hash`（:899）是幂等键的另一半。
- 幂等键：实例级 `_derive_instance_key = "auto:" + sha256(definition_id + dsl_version + 规范化 inputs)`（:1314-1335）＋显式键优先（DSL `idempotency_key` 模板渲染，create_instance :1906-1926）；唯一索引 `uq_workflow_instances_idempotency WHERE idempotency_key<>''`（db.py:424-425）。重复提交返回既有实例不重放副作用（create_instance 幂等命中 :1928-1933 + start_instance 幂等短路 :1859-1860）。

---

## 4. JSON blob 契约清单

标注：🟥=无写入校验且跨模块/跨域、静默漂移风险高；🟧=无 schema 但读写集中或读侧防御；🟩=有写入校验。

| # | Blob | 生产者（写） | 消费者（读） | 写入校验 | 风险 |
|---|---|---|---|---|---|
| J1 | `messages.citations_json` / `meta_json` | repository.add_message（repository.py:287-331，dump_json 原样落库）；内容由 agent.py `AgentResult.message_meta()`（agent.py:111-119：mode/engine/trace/warnings/suggestions/graph + **meta 任意展开**）决定 | repository.row_to_message（:281-282）→ main.py SSE/历史 API → 前端 app.js；run_checkpoints.result_to_state 复制同结构（run_checkpoints.py:122-131） | 无。meta 键集合 = message_meta 固定键 + 各路径 `meta={"answer_mode":...}` 自由扩展（agent.py 内多处） | 🟥 前端与 SSE 消费的实际键集无任何文档/schema；新增 answer_mode 等键静默生效 |
| J2 | `audit_events.metadata_json` | 4 个模块各自 INSERT：observability:86、grounding:27+242、user_memory:227（`{**metadata, memory_id}`）、memory_curator:1516,1649 | observability.query/get（:132-157）→ main.py:1853-1875 undo 链路 → **user_memory.undo_event（user_memory.py:990-1026）按 `metadata["snapshot"]/["op"]/["superseded_snapshots"]/["previous_status"]` 解释并回滚** | 无。undo 只对 component='memory' 且有 snapshot 的事件生效；其他模块写入的 metadata 键集互不知晓 | 🟥 **写读分离最严重的一例**：undo 的正确性依赖写方当年放对的 snapshot 形状，无任何校验或版本号 |
| J3 | `run_checkpoints.state_json` | worker.py:checkpoint_cb → RunCheckpointStore.save（run_checkpoints.py:166-195）；内容 = result_to_state / 阶段态 | worker.py resume 短路 + agent.py phase 跳段；result_from_state（:136-163）防御性重建 AgentResult | 无 schema；读侧字段级默认值兜底 | 🟧 读侧防御到位；但字段更名会让旧 checkpoint 静默降级为空字段（软失败 P4，不报错） |
| J4 | `container_checkpoints.state_json` | container_workspaces.py:168,256 | 同模块 :199 | 无 | 🟩 单模块内闭环（风险自包含） |
| J5 | `bots.state_json`（bot「现场」） | refresh_bot_state（bots.py:131-168）——**LLM 生成的 JSON**，parse_state_json（:104-127）剥围栏/抽花括号，只验「是 dict」 | BotStore.list/get（:47）→ worker.py:163（bot_state 传入 kernel）+ main.py SSE 同路径 | 仅「能 parse 成 dict」；键集完全由 LLM 自由发挥 | 🟥 LLM 输出直接成为持久契约；prompt 约定「键尽量少」无强制 |
| J6 | `workflow_definitions.dsl_json` | create_definition/update_definition（workflow.py:1491-1600）→ **parse_dsl 结构校验（:611-817）：name/version/nodes/edges、8 种节点类型分支校验（_validate_node :518-609）、环检测、SAFE_NODE_ID 正则（:98）** | get_definition → create_instance 钉进实例（:1966 dump_json(dsl)）；执行期解释 | 🟩 写入强校验 + 版本冻结 | 🟩 |
| J7 | `workflow_definitions.eval_scenarios` | create_definition:1512（仅 `_jsonable(eval_scenarios or [])`） | promote_definition:1795-1799（**只查非空**，不执行）；dry-run 执行器属后续批次（记事本 2027-01-02 接线小节遗留项） | 无结构校验（「期望节点路径/产物断言」格式无 schema） | 🟥 场景格式现在无消费者，等 dry-run 落地时格式即契约——现在不定 schema，将来全是历史包袱（对比 J17：文件版 eval 有 schema_version 门） |
| J8 | `workflow_definitions.tool_whitelist_json` | approve/promote 时 `_compute_tool_whitelist`（:1338-1352）+ `_validate_tool_whitelist`（:1728）写入（:1593-1601,1810-1814） | create_instance `_build_scope_snapshot`（:1861-1892）→ `scope_snapshot_json.tools` → 执行期 tool_step fail-closed 校验（:1018-1022） | 🟩 注册表白名单核验 | 🟩（与 J9 构成快照对） |
| J9 | `workflow_instances.scope_snapshot_json` | create_instance 落库（:1944-1968，结构见 _build_scope_snapshot :1861-1892：tools/bots/definition_scope/approved_by/frozen_at） | 挂起恢复/重放按快照执行（权限不漂移，P1） | 写入是推导值非自由输入 | 🟩（但若 J8/J5 bot 定义漂移，快照与 live 检查的双轨语义要盯） |
| J10 | `workflow_instances.node_states_json / budget_json / usage_json` | 引擎执行循环（:1947,2039,2354,2465,2516,2522,2571） | 引擎自身 + `_instance_summary`（:1296-1318）→ API | 无 schema，引擎私有 | 🟩 单写方闭环 |
| J11 | `workflow_events.payload_json` / `workflow_journal.output_json` | _append_event:2099 / journal.append:865（_jsonable 归一） | list_events:2168、重放:2194 | payload 形状随 event_type 自由 | 🟧 append-only 层，读侧仅展示/重放；event_type 无枚举注册表 |
| J12 | `conversation_summaries.key_items` | owner `_save`（conversation_summaries.py:155-166，JSON list[str]）+ memory_curator 锚点追加（:562 读、:577 写，merge 后整串覆写） | SummaryGenerator._row（:119-133，防御解析） | 无 schema；curator 侧 merge 防御（load_json + isinstance list，:570-575） | 🟧 双写方但双方都防御；P5 角度看「整串覆写」是派生层允许的操作 |
| J13 | `agents.files_json` | agent_defs.build_agent/save_agent（:155-247,272）→ 导入时强校验（1MB markdown/512KB 单文件/5MB 总量/路径清洗/entrypoint∈files/runtime 枚举/timeout 钳制，:166-247） | get_agent → ImportedAgent.files → worker.py:170-184（bot script 转 agent）与 agent.py 执行 | 🟩 写入强校验 | 🟩 |
| J14 | `connectors.spec_json` | connectors.py:230-322（owner 模块 CRUD） | 同模块 | 无 schema，单模块闭环 | 🟩 |
| J15 | `agent_runs.execution_json` | artifacts.record_run（:94） | artifacts:106（查询） | 无 schema；内容来自 sandbox RunResult + meta | 🟧 |
| J16 | `connectors`→`query_cache.citations_json` | semantic_cache.py:112-121（只缓存带 KB 引用的成功回答，模块头注释 :24-38） | semantic_cache_lookup（:99-109）→ agent.py:639 | 缓存键含 `answer_version` 版本化（cache_query），失效钩子挂 knowledge reindex/增删 | 🟧 有版本化键设计 ✓；citations 形状沿用 J1（同样无 schema） |
| J17 | evals 用例文件 `evals_v2.json`（文件型） | 人工/生成器维护；evals_v2.py:24 DEFAULT_CASES | load_cases（:133-150）：**schema_version==2 强校验 + validate_cases 逐 case 校验**（:120-132） | 🟩 文件契约有版本号 | 🟩 |
| J18 | selfiter job JSON（文件型） | selfiter_queue.enqueue（:90-116） | list_jobs/get_job/finish + selfiter_worker | 无 schema；status 靠目录名约定 | 🟧 |
| J19 | persona 配置（两形态）：a) Agent markdown frontmatter（agent_defs.py:112-131 自写解析，键 name/description/entrypoint/runtime/timeout）；b) bots.persona 列 + skill_md 正文 merge（worker.py:152-158 `persona + "\n\n" + skill_body`） | 导入/建 bot API | agent.py 渲染 system prompt；worker 镜像同逻辑（:139-182） | a) 弱校验（build_agent 查 entrypoint/runtime，frontmatter 键名小写归一但未知键静默忽略）；b) 无校验 | 🟧 merge 规则（正文拼在 persona 后）是 main.py 与 worker.py 双写的隐式契约，改一处必须改两处 |
| J20 | `user_memories` 行内结构（supersede/tombstone/snapshot） | user_memory（主）、memory_curator（批量）、user_profile:559-562（archived） | 三方互读 + undo_event 快照回滚 | 各写方自持语义（valid_to/superseded_by/status 枚举）无集中定义 | 🟥 与 §2 表级结论同源：P5 语义三头执行 |

**「无校验、静默漂移风险」清单（评审/重构优先级）**：J2（audit metadata undo 契约）＞ J1（message meta 前端契约）＞ J5（bot 现场 LLM JSON）＞ J7（eval_scenarios 无 schema 且消费者在路上）＞ J20（记忆行语义三头执行）。

---

## 5. 重构代价矩阵与建议

### 5.1 矩阵（改动类型 × 代价 × 安全网）

代价口径：低=单文件/单接口内可完成，全套 unittest 可兜底；中=2-4 文件联动或需数据迁移，evals/手工回归兜底；高=跨域多文件 + 持久契约变化 + 前端/API 可见。

| 模块 | 拆分 | 换后端 | 改语义 | 改 schema | 主要安全网 |
|---|---|---|---|---|---|
| **main.py**（3370/扇出42） | **高**：所有 FastAPI 路由+组装单文件；按域拆 APIRouter（chat/agents/workflows/admin/auth/selfiter）牵动每个端点的依赖闭包（settings/db/service 实例在 create_app 闭包里，main.py:612-816） | 中：web 框架替换被路由函数与 app.state 绑定（main.py:816 app.state.pi_usage_store 等） | 中：单端点改语义影响小（有 API tests） | 中：请求/响应模型改动有 test_api（tests_slow）+ test_jobs 覆盖 | webchat/tests/test_jobs.py、tests_slow/test_api、SSE 相关用例 |
| **agent.py**（2577/扇出26） | **高**：AgentRunner 与 skill/complexity/memory 协调交织；拆出需要先解 run_checkpoints/semantic_cache 的 AgentResult 反向类型依赖（§1.5） | 低-中：SandboxRunner 协议已隔离执行后端（architecture.md 约束达标）；pi/mini/external 各自模块化 ✓ | **高**：prompt/路由/引用任何语义变化直接打 G1/G2 指标，必须 evals 前后对比 | 中：meta 契约（J1）变更是前端可见面 | evals_v2 门（GOALS G1）、test_agent_*、test_answer_composition |
| **workflow.py**（3133/扇出3） | **低-中**：模块面窄、内部已是 DSL/journal/engine 三段；拆 `workflow_dsl.py`（WorkflowSpec/_validate_node/parse_dsl 纯函数区 ≈ webchat/workflow.py:468-740）几乎零风险 | 中：存储走 db.connect 同面；事件/journal 的 PG 并发语义未实测（唯一索引冲突整事务回滚，workflow.py:2076-2082 注释） | 中：执行语义变化有 28 项 test_workflow + 快套件 | 中：dsl/事件结构有版本位（version、schema 未编号），改 DSL 校验规则会影响存量 approved 定义 | test_workflow 28 例、worker/jobs 40 例、dark-launch 门（main.py:3148 _require_workflow_enabled） |
| **db.py**（759/扇入24） | 不需要 | **高**：SQLite↔PG 双栈是既有约束（is_integrity_error/advisory lock 分支已内嵌），任何新 DDL 必须双栈同写 | 低 | **高**：唯一 schema 权威，24 模块扇入；列变更牵动 §2 全部读写方；且 pg_migrate TABLES 清单已落后（§2），改 schema 还要同步迁移器 | test_infra、soft_delete/context_tree 等 DDL 相关用例 + init_db 幂等回归 |
| **repository.py**（361） | 低 | 低（conn 抽象已薄） | 中：会话/消息生命周期变化（tombstone）有专门测试 | 中：messages/conversations 写收敛在此，列变更牵 history_search/user_memory/user_profile 三个读方 | test_conversation_soft_delete、test_history_search |
| **user_memory.py**（1479）+ memory_curator/user_profile 写面 | **高**：user_memories 三域共写（§2）；收口成「唯一写入口服务」是跨 3 模块重构 | 中：embedder/语义判官可替换（semantic_judge 注入 :258-266） | **高**：P5 supersede/tombstone 语义三头执行，改错即破坏可回滚性（undo_event J2） | 中：行结构变更加上 audit snapshot（J2）双处 | memory_evals 481 行专测 + test_user_memory；undo 链路有 /api/audit undo 用例 |
| **jobs.py + worker.py**（队列契约） | 低 | 中：Redis→其他队列需保 lease/死信/重投语义（InMemory 与 Redis 行为已不一致，§3.1）；生产者只有 main 两处 ✓ | 中：消息字段增删是**双进程契约**（web 进程与 worker 进程版本可能不同步上线） | 中：payload 无 schema（§3.1），字段变更靠 worker 消费端 fail(retryable=False) 快速暴露 | test_jobs、test_enqueue_gate、worker 40 例 |
| **tools.py + code_mode.py**（工具面） | 低-中：lazy 注册已解耦（§1.5）；拆 MCP/内置/管道三类可独立做 | 中：沙箱外 Popen（tools.py:178）换协议执行要过 P1 审查 | 中：工具白名单/审批语义变化受 P1 约束 | 低 | test_code_mode、test_tools（如有）、pkg-allowlist 门 |
| **knowledge.py + kb 包边界** | **中-高**：webchat↔kb 运行时环（§1.5）——kb.answer→webchat.grounding、kb.context_assembler→webchat.context_tree；解环需把 grounding/context_tree 下沉 kb 或上浮接口 | 中：retriever/provider 已协议化（kb.providers）✓ | **高**：检索语义=P7 度量门，hit_rate 前后对比强制 | 中：kb schema（kb/db.py）独立演进，webchat.kb_pg_migrate 同步 | evals_v2 + test_cross_kb_retrieval + 检索延迟基准 |
| **observability.py + audit_events 写面** | 低：AuditLog 单类；**把 4 份私有 INSERT 收敛为 1** 属低代价高收益（§5.2 R1） | 低（append-only 表，换存储只需 conn 层） | 低 | 中：metadata_json 消费方 undo 依赖键集（J2），加字段安全、改名不安全 | observability 相关用例 + memory undo 用例 |
| **semantic_cache.py**（623） | 低 | 中：SQLite/PG 双 DDL（:20 注释 + :85）已是双栈 | 中：失效/版本化语义有明确注释与钩子 | 低：answer_version 键已是版本化设计 | test_semantic_cache + evals 对照 |
| **pi_agent.py**（1526） | 中：RPC 客户端+并发池+用量上报混在一起（:1320 pi_usage 事件） | 低-中：JSONL RPC 协议已定，换传输层可保留协议 | 中：并发/限额行为有专门测试 | 低 | test_pi_*（并发/限额）、usage 上报字段测试 |

### 5.2 三条最高收益建议

**R1（最低代价，先做）：audit_events 写入口收敛 + metadata 契约最小 schema。**
现状：4 个模块各持一份相同 INSERT 字面量（observability.py:86、grounding.py:27+242、user_memory.py:227、memory_curator.py:1516,1649），undo 链路按无版本号的 metadata 键集回滚（J2）。
落地路径：(1) 在 observability.AuditLog 增加事务内变体 `record_in_txn(conn, ...)`（grounding/user_memory/curator 都是「调用方事务内写」，现状 private INSERT 就为这个）；(2) 四处调用点改为传 conn 的单入口，删私有 SQL；(3) metadata 增加固定键 `schema_ver: 1` 与 `op` 枚举校验（undo 消费的键集在写侧集中校验）。
牵连面：4 文件 + ~6 个测试点；不改表结构、append-only 语义不变（P5 ✓）；全套 unittest 可兜底。预计 1 个 worker 批次。

**R2（中代价，护住最大漂移面）：JSON blob 契约注册表 + 写入校验（先 log-only 后强制）。**
现状：J1/J2/J5/J7/J20 五个无 schema blob，其中 J7 的消费者（dry-run 门禁）在路线图上，现在不定格式将来全是历史包袱。
落地路径：(1) 新增 `webchat/contracts.py`：纯数据模块，用 dataclass+手写 validate（不引第三方依赖，P8 成本护栏）定义 `MessageMeta`、`Citations`、`AuditMetadata`、`EvalScenario`、`BotState`(仅「键白名单+深度限制」) 五个最小 schema；(2) 写入口挂校验：repository.add_message、AuditLog.record_in_txn、workflow create_definition(eval_scenarios)、BotStore.set_state；(3) **第一周 log-only**（违例记 audit_events 或 LOG.warning，不阻断——P4 软失败），观察一周后再对新增写入 enforce，存量数据不回填；(4) run_checkpoints 的 state 编解码（J3）顺手集中到 contracts（字段增删从三处联动变一处）。
牵连面：新增 1 模块 + 5 写入口 + 3 测试文件；不动读侧防御逻辑（保留为兜底）。预计 1-2 个 worker 批次；对 G1/G2 指标零影响（不碰检索/生成路径）。

**R3（高代价高收益，排期做）：main.py 按域拆 APIRouter + 组装层统一。**
现状：main.py 3370 行/扇出 42，与 worker.py 双份组装（§1.4-3）；每加一个域都要改 main.py，是迭代摩擦的最大单点。
落地路径：(1) 第一步只拆**只读/低风险端点**（workflows/admin/audit/events → `webchat/routes/workflows.py` 等，用 APIRouter + Depends 注入），行为零变化；(2) 组装统一：把 KnowledgeRegistry/SandboxRunner/ToolRegistry/UserMemoryService/AgentRunner 的构造收进一个 `webchat/bootstrap.py`，main 与 worker 共用——顺带消除 worker 的 bot 镜像逻辑漂移风险（worker.py:137-182，merge 规则 :152-158）；(3) 收口跨域表写：agents/department_agents 管理端点改走 agent_defs 提供的 store 函数；user_profile 对 user_memories 的归档改调 UserMemoryService 方法（§2 前两行）；conversation_summaries.key_items 追加改走 SummaryGenerator 提供的 append 接口。
牵连面：main/worker/routes/bootstrap ≈6 文件 + 全部 API 级测试重跑（快套件 + tests_slow/test_api 3 例 + worker 40 例）；SSE 行为必须前后对比（G2 首字延迟）。建议拆成 3 个独立 worker 批次串行做，每批独立过全套门禁；不与检索/工作流迭代并行（P3 零回归优先）。

### 5.3 本次审计未覆盖（如实声明，P2）

- 前端 `webchat/static/app.js`（3700+ 行）与 API 的实际键级契约未逐端点核对（只确认 /api/audit undo 在用，app.js:3679-3682）。
- `webchat/plugins/`、`webchat/pi_extensions/*.ts` 的 TS 侧契约未入静态图。
- kb 包 29 模块只做了边界与内部扇入摘要，未做逐模块 JSON/表矩阵（kb.db 的表与 webchat db.py 分离，属另一基线）。
- 生产 PG 上的实际表清单未连库核对（静态 DDL 为准）；pg_migrate TABLES 落后结论基于代码清单（webchat/pg_migrate.py:29-52），未实测运行。

---

## 附：快速抽查入口

```
# 扇入/扇出与环
grep -n "from .run_checkpoints import" webchat/agent.py          # §1.5 环1 边
sed -n '410,417p' webchat/semantic_cache.py                      # lazy 反向 import 注释
sed -n '896,904p' webchat/tools.py                               # tools→code_mode lazy 注册

# 共写表
sed -n '555,575p' webchat/memory_curator.py                      # curator 写 conversation_summaries.key_items
sed -n '550,565p' webchat/user_profile.py                        # user_profile 归档 user_memories（UPDATE :560-561）
sed -n '20,35p' webchat/grounding.py                             # 私有 audit INSERT

# 队列与幂等
sed -n '313,335p' webchat/worker.py                              # jobmsg-{job_id} 幂等写
sed -n '1309,1335p' webchat/workflow.py                          # 实例幂等键推导
sed -n '2062,2085p' webchat/workflow.py                          # 事件 seq 锁 + 唯一索引注释

# JSON blob
sed -n '990,1000p' webchat/user_memory.py                        # undo_event 消费 metadata 契约
sed -n '134,150p' webchat/evals_v2.py                            # 文件型 eval 有 schema（对比 J7）
```
