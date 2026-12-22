---
title: "Web 产品接入 Agent 的六件事"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/构建
来源: "工程实践整理"
复杂度: 高级
aliases:
  - 网页接入 Agent
  - SaaS 接 Agent
---

# Web 产品接入 Agent 的六件事

> [!info] 一句话
> 一个已经有网页版 AI 对话的产品，要变成「每个用户有自己的知识库和 agent」，本质是做六件事：**租户与知识范围、服务边界、状态、上下文、偏好、知识增量**。六件事各有归属层，混做就会耦合。

## 一、知识库按用户隔离

数据模型三层：`tenant → user → collection`。一个 `collection` 就是一个知识库单元，用户对 collection 是多对多（个人库 + 共享库）。

检索时**必须带过滤**：`filter: {collection_id in 可见集合}`。

两种实现：

| 方式 | 做法 | 适合 |
|---|---|---|
| 逻辑隔离 | 一张表/一个集合，每条带 `tenant_id + collection_id`，RLS 或前置过滤 | 多数 SaaS |
| 物理隔离 | 每租户独立库/独立表 | 强合规、大客户 |

**权限做在检索层，不是 UI 层**：前置过滤 + 结果后校验，两道都要有。

## 二、跨 repo 接 Agent：走服务契约，不共享代码

不要 iframe、不要直接 import 另一个仓库的代码。定义三个接口：

```
POST /v1/runs           # 发起，返回 run_id；可流式（SSE）
GET  /v1/runs/{id}      # 查状态与结果（断线重连、刷新页面用）
POST /v1/runs/{id}/cancel
```

请求体只传「引用」不传「全量历史」：

```json
{
  "tenant_id": "...", "user_id": "...",
  "conversation_id": "...", "run_id": "...",
  "message": "...", "attachments": [],
  "kb_scope": ["collection_a", "collection_b"],
  "locale": "zh-CN", "agent_version": "2026-11-01"
}
```

- **鉴权**：web 后端签发短期 JWT（含 user/tenant/scopes），agent 服务验签，不共享 session
- **幂等**：`Idempotency-Key` = hash(conversation_id + message_id)，防重复提交
- **超时与降级**：web 侧设超时，超时返回「处理中 + run_id」，前端轮询
- **可观测**：`trace_id` 贯穿两端，日志能串起来

## 三、状态分三层，各归各家

| 状态 | 存哪 | 内容 |
|---|---|---|
| 会话 | **web 侧** Postgres | 消息列表、标题、更新时间 |
| 运行 | **agent 侧** 事件日志 | 步骤、工具调用、中间结果 |
| 用户 | 画像/记忆库 | 偏好、事实、任务状态 |

原则：**web 只持引用（run_id / conversation_id），不持 agent 内部状态**。这样 agent 换实现、重启、换版本都不影响前端。

## 四、上下文管理放在 agent 侧

前端只传 `message + conversation_id`，上下文由 agent 组装：

```
system（产品约束）
→ 用户画像（≤200 token）
→ 滚动摘要（决策/约束/未完成项）
→ 最近 N 轮原文
→ 检索结果（带编号）
→ 当前输入
```

- 每层给 token 配额，超了从旧到新压
- 摘要进库、原文也进库（可回溯）
- 前缀稳定（system + 画像 + 摘要不变）以吃到前缀缓存

## 五、偏好怎么提炼

三种信号，别只做一种：

1. **显式**：设置页填写的偏好（最可靠）
2. **隐式**：点踩、改写、追问、放弃（噪声大但真实）
3. **推断**：会话结束后用 LLM 抽取候选

流程：**异步任务**（会话结束或每天）→ 抽取候选 → 置信度 → 写入 profile（带 `source / confidence / updated_at`）→ 注入 system。

- 冲突取新，保留历史
- 用户可见、可改、可删；提供「不要记住这个」
- 别每轮实时抽取：贵且噪声大

## 六、知识库要能增量

```
POST /v1/collections                    建库
POST /v1/collections/{id}/documents     上传（返回 202 + job_id）
GET  /v1/jobs/{id}                      解析/切分/嵌入进度
DELETE /v1/collections/{id}/documents/{doc_id}
```

- 每块带 `doc_id + version + content_hash`，只重算变更
- 删除要穿透索引与缓存，软删也要在检索侧过滤
- 每库配一组回归题，开放前跑一遍

## 已有能力盘点：登录、会话历史、Confluence/Jira

如果产品已经有这三样，六件事里其实已经完成一半：

| 已有能力 | 直接对应 | 还缺什么 |
|---|---|---|
| 登录（有 user_id） | 租户与用户身份 | 把身份透传到 agent 与检索层（不是只做页面鉴权） |
| 会话历史 | 状态层的第一层（conversation） | run 级状态、agent 侧事件日志、断点恢复 |
| Confluence / Jira 接入 | 知识来源 | 权限映射、增量同步、删除检测、「知识 vs 事务」的区分 |

**最值得先确认的一件事**：现在的 Confluence/Jira 接入用的是**服务账号**还是**用户自己的 OAuth token**？

- 用**用户 token 代访问**：权限天然正确、审计天然到人，代价是 token 刷新与限流
- 用**服务账号**：实现简单，但检索结果会包含用户本无权限的页面——**这是最典型的越权事故来源**

如果是后者，不要靠「检索时再问一句」，要在索引里存 ACL，并在检索时过滤。

## Confluence / Jira：三个决策

### ① 权限怎么映射（最关键）

| 方案 | 做法 | 代价 |
|---|---|---|
| 实时校验 | 每次检索后拿用户 token 回查页面权限 | 准，但慢且吃 API 配额 |
| ACL 快照 | 同步时把空间/页面权限、项目/issue 安全级别落成本地 ACL 表 | 快，但权限变更会滞后 |
| **混合（推荐）** | ACL 快照做前置过滤 + 命中结果二次校验 + 定期对账 | 复杂度中等，安全与性能平衡 |

Confluence 的权限粒度是「空间 + 页面限制」，Jira 是「项目 + issue 安全级别 + 字段级」——**两层都要映射，别只做空间/项目级**。

### ② 增量怎么同步

- 初次全量，之后按 `lastModified` 拉增量（Confluence 用 CQL、Jira 用 JQL）
- 有 webhook 就接 webhook 触发，没有就定时轮询
- 每篇记 `page_id / version / content_hash`，只重算变更
- **删除检测**：定期对账「本地有、远端没了」的条目，否则会一直检索到已删页面

### ③ 知识 vs 事务：Jira 不该全量灌进向量库

| 数据 | 适合 | 原因 |
|---|---|---|
| Confluence 页面 | 向量检索（RAG） | 长文本、知识型、更新相对慢 |
| Jira issue | **工具调用（按 key 精确查）** | 事务型、状态高频变化、语义检索噪声大 |

把几千条 issue 灌进向量库，结果是「召回一堆相似的旧工单」，而用户真正想要的是「JIRA-1234 现在什么状态」。**前者用 RAG，后者用工具。**

### 调整后的组件图

```mermaid
flowchart LR
  C[Confluence] --> S[连接器 同步 worker]
  J[Jira] --> S
  S --> ACL[(ACL 快照)]
  S --> IDX[(向量索引<br/>仅知识型内容)]
  U[用户提问] --> G{检索网关}
  G -->|前置过滤| IDX
  G -->|权限校验| ACL
  G -->|按 key 精确查| API[Jira/Confluence API]
  IDX --> R[重排 + 生成]
  API --> R
```

## 系统架构全景

一个能扛住「多用户 + 多知识源 + 外部 agent」的架构，大致分七层。**每一层只做一件事，且只依赖下一层的接口**——这是它能演进的前提。

```mermaid
flowchart TD
  subgraph 客户端
    W[Web / 桌面<br/>会话列表 · 上传 · SSE]
  end
  subgraph 接入层 BFF
    B[鉴权 SSO/OIDC<br/>会话 API · 附件签名 URL]
  end
  subgraph 编排层 无状态
    O[会话与 run 生命周期<br/>上下文打包 · 流式转发 · 落库]
  end
  subgraph Agent 服务 独立 repo
    A[Agent Loop<br/>工具 · 沙箱 · 自己的事件日志]
  end
  subgraph 检索层
    R[改写 → 向量/BM25 → ACL 过滤 → 重排<br/>返回带 provenance 的块]
  end
  subgraph 连接器与同步
    C[Confluence / Jira / 上传<br/>增量 · ACL 快照 · 删除对账]
  end
  subgraph 数据层
    PG[(Postgres<br/>会话/run/ACL/profile)]
    V[(向量索引<br/>chunks + metadata)]
    S3[(对象存储<br/>原文件)]
    Q[[队列<br/>同步与抽取任务]]
  end
  W --> B --> O
  O --> R
  O --> A
  R --> V
  R --> PG
  C --> Q
  Q --> C
  C --> V
  C --> PG
  W -.直传.-> S3
  O --> S3
  A -.回调/查询.-> O
```

### 各层职责与边界

| 层 | 负责 | **不负责** | 关键接口 |
|---|---|---|---|
| 客户端 | 展示、上传、SSE 接收 | 不拼上下文、不做权限 | `POST /messages`（流式） |
| 接入层 BFF | 鉴权、会话 CRUD、签名 URL | 不做业务编排 | `POST /sessions/{id}/messages` |
| 编排层 | 会话与 run 状态、打包上下文、转发流、落库 | 不实现 agent 循环 | `POST /v1/runs`（调 agent） |
| Agent 服务 | 决策、工具、沙箱、自己的步骤日志 | 不碰会话库、不做 ACL | `GET /v1/runs/{id}` |
| 检索层 | 改写、召回、ACL 过滤、重排、出处 | 不做生成 | `POST /retrieve` |
| 连接器 | 增量同步、ACL 快照、删除对账 | 不做检索 | 队列任务 |
| 数据层 | 持久化 | — | — |

### 一个关键分工：谁组装上下文

**检索在网关，组装在 agent。** 理由：

- 检索必须做 ACL 过滤，而 ACL 只在检索层有——所以不能交给 agent
- 预算与裁剪需要知道模型窗口和 prompt 结构——所以不能交给 web

接口上传递「料」而不是「历史」：

```json
{
  "message": "...",
  "profile": {"tone": "concise", "language": "zh-CN"},
  "history_summary": "...",
  "recent_turns": [{"role": "user", "content": "..."}],
  "retrieved": [{"chunk_id": "...", "text": "...", "source": "confluence", "url": "...", "version": 12}]
}
```

agent 决定用多少、怎么排、超了砍谁；web 不需要懂模型。

### 核心数据模型

| 表 | 关键字段 | 说明 |
|---|---|---|
| `conversations` | id, tenant_id, user_id, title, retention | 会话归属与保留策略 |
| `messages` | id, conversation_id, role, content, run_id | 消息与 run 绑定 |
| `runs` | id, conversation_id, agent_version, status, cost | 支撑编辑/停止/重跑 |
| `collections` | id, tenant_id, name, visibility | 知识库单元 |
| `collection_members` | collection_id, user_id, role | 谁能检索哪个库 |
| `documents` | id, collection_id, source, external_id, version, content_hash, deleted_at | 增量与删除的基础 |
| `chunks` | id, document_id, seq, text, embedding, acl_tags | 检索单元，带出处与权限标签 |
| `profiles` | user_id, key, value, confidence, source | 偏好，可追溯可删 |
| `acl_snapshots` | source, object_id, principals, updated_at | 源系统权限快照 |

### 两条主流程

**问答（同步、流式）**

```
Web → BFF（鉴权）→ 编排层（读会话、读 profile）
   → 检索层（改写 → 召回 → ACL 过滤 → 重排）
   → Agent 服务（SSE）
   → 编排层（边转发边落库）
   → Web（渲染 + 引用）
```

**同步（异步、可重放）**

```
webhook / 定时 → 队列 → 连接器（拉增量 + ACL 快照）
   → 解析 → 切分 → 嵌入 → upsert（带 version）
   → 删除对账（本地有、远端没了 → 打墓碑）
   → 审计日志
```

### 最小可用版 vs 完整版

| 阶段 | 做法 | 什么时候演进 |
|---|---|---|
| MVP | 单体服务 + Postgres + pgvector，agent 同进程 | 用户 < 千人、单一知识源 |
| 拆分 | agent 独立部署（走 HTTP 契约） | 需要独立发版、独立扩容 |
| 完整 | 检索网关 + 连接器服务 + 队列 + 独立 ACL 表 | 多知识源、多租户、合规要求 |

**不要一上来就做完整版**。先单体跑通「会话 + 检索 + 引用」三件事，拆分的时机是「同一个改动要动两个团队」的时候。

### Agent 逻辑在前端还是后端

**后端。前端只做「薄客户端」。** 这不是风格选择，是四条硬约束：

| 约束 | 为什么前端不行 |
|---|---|
| 凭证 | 模型 key、Confluence/Jira token 放进浏览器就等于公开 |
| 长时运行 | 循环要跑几十秒到几分钟，标签页会关、网络会断、休眠会挂起 |
| 权限 | ACL 必须由服务端执行，前端传什么都不可信 |
| 审计与成本 | 谁在什么时候花了多少 token、调了什么工具，必须服务端留痕 |

前端该做的四件事：**渲染流、收集输入、上传附件、承接「人在环」的确认**（危险操作弹窗）。再加上断线重连——用 `run_id` 把丢掉的流接回来。

**唯一需要本地执行的情况**：桌面客户端或 IDE 插件（能访问本地文件、剪贴板、本机命令）。Web 页面的沙箱决定了它做不到这些——这不是架构偏好，是浏览器不允许。

**一个常见误区**：把 agent 循环写在 BFF 里同步跑。BFF 是无状态短请求层，长任务会占住连接、拖垮扩缩容。正确做法是「编排层创建 run → 立即返回 run_id → 用 SSE 或轮询取结果」。

### 多用户并发：后端怎么管每一个 session

先把「session」拆开，否则讨论会混：

| 说法 | 实际指什么 | 谁管 |
|---|---|---|
| HTTP 会话 | 登录态（Cookie/JWT） | 接入层，无状态 |
| 业务会话 | conversation（一个聊天窗口） | 编排层，存 Postgres |
| 执行单元 | run（一次 agent 跑完） | 队列 + worker |
| 推流连接 | SSE/WebSocket 长连接 | 连接网关 |

真正需要「并发管理」的是 **run**：它耗时长、占模型配额、可能中断。会话本身只是一个 id。

### 核心模型：无状态服务 + 队列 + worker + 事件总线

```mermaid
flowchart LR
  C[客户端] -->|POST /messages| B[BFF 无状态]
  B -->|创建 run| PG[(Postgres)]
  B -->|入队| Q[[队列]]
  Q --> W1[worker 1]
  Q --> W2[worker 2]
  Q --> W3[worker n]
  W1 -->|事件| BUS[[事件总线]]
  W2 --> BUS
  W3 --> BUS
  BUS -->|按 run_id 路由| G[SSE 网关]
  G --> C
  W1 --> PG
```

四条规矩：

1. **服务无状态**：任何实例都能接任何请求，状态全在 Postgres 与 Redis 里
2. **请求与执行分离**：API 只负责「创建 run + 返回 run_id」，执行在 worker
3. **事件走总线**：worker 不直接写客户端 socket，而是发事件，由持有该连接的网关实例转发
4. **断线不影响执行**：客户端断开后 worker 继续跑，事件落库；重连按 `last_event_id` 续传

### 四个并发闸门

| 层级 | 限制什么 | 实现 |
|---|---|---|
| 用户 | 同时最多 1–2 个 run | Redis 计数 + TTL |
| 会话 | **同一会话同一时刻只允许一个活跃 run** | 会话级锁（`SELECT ... FOR UPDATE` 或 advisory lock） |
| 租户 | 总并发与总 token 预算 | 令牌桶 + 预算预占 |
| 全局 | 保护模型配额与下游 | 队列深度上限 + 优先级 |

第二条最容易被忽略：两个 run 同时写同一个会话，上下文会互相踩，历史顺序也会乱。**串行化会话，并行化用户。**

#### 四种角色，别混成两个

一个常见的心智模型是「API 建 run → orchestrator 处理 → 返回」。方向对，但**「处理」这个词把两个角色揉在了一起**：

| 角色 | 生命周期 | 做什么 | 不做什么 |
|---|---|---|---|
| **API** | 毫秒级 | 鉴权、建 run、入队、返回 `run_id` | 不执行、不阻塞等结果 |
| **调度器 / 路由器** | 毫秒级 | 选池、限流、优先级、按 `agent_version` 分流、灰度 | 不执行循环、不碰模型 |
| **Worker 集群** | 秒到分钟 | 领任务、跑 agent 循环、调模型与工具、发事件 | 不认连接、不直接写 socket |
| **SSE 网关** | 与连接同寿命 | 持有长连接、按 `run_id` 订阅事件、下发与续传 | 不执行、不存业务状态 |

关键判断：**谁耗时长，谁就该是 worker；谁只做决策，谁就该是无状态的薄层。**

如果把「执行」放进 orchestrator，它就会变成 worker——扩缩容不再均匀（有的实例在跑长任务、有的在空转），滚动发布也会杀掉正在跑的 run。

### 请求链路的完整顺序

```
前端 POST /messages
  → API：鉴权 → 建 run（status=queued）→ 入队 → 立刻返回 run_id（<100ms）
  → 调度器：按租户/版本/优先级选池，限流后投递给 worker
  → Worker：领任务（带租约）→ 跑循环 → 每步发事件
  → 事件总线：按 run_id 路由
  → SSE 网关：找到持有该连接（或已断开待续传）的会话，下发
  → 前端：渲染；断线则带 Last-Event-ID 重连
```

**「独立 router」不是必需品。** 单产品、单池、无灰度时，API 直接入队、worker 直接消费就够了。加这一层的唯一理由是：你已经需要多池、优先级、租户隔离或按版本分流。

### 流式推理怎么同时服务多用户

先分两种情形，答案完全不同：

| 情形 | 你负责什么 | 核心矛盾 |
|---|---|---|
| **调模型 API**（多数企业） | 连接池、并发闸门、限流、超时、背压 | 配额与连接数 |
| **自建推理**（有 GPU 集群） | 批处理、KV 缓存、副本调度 | 显存与被饿死的请求 |

### 情形一：调 API

```
浏览器 → 网关（鉴权/限流）→ API 客户端（连接池 + 信号量）→ 模型 API（流式）
```

- **连接池**：HTTP/2 多路复用，池大小按并发设，不要每次新建连接
- **并发闸门**：按用户/租户/全局三层信号量，超过就排队或拒绝（比超时更好）
- **限流口径**：看 TPM/RPM 两个维度，不是只看 QPS
- **超时分级**：连接超时、首 token 超时、总时长超时——只设总超时会让用户干等
- **背压**：下游（前端）读得慢，要能暂停上游读取，否则内存爆
- **重试边界**：只在「还没吐出第一个 token」时重试；已经开始输出就不能重发，否则用户看到两遍

### 情形二：自建推理

一个 GPU 副本同时服务几十上百个请求，靠四件事：

1. **连续批处理（continuous batching）**：不等一批凑齐，每生成一步都动态加入新请求、移除完成的——这是吞吐的第一来源
2. **PagedAttention**：KV 缓存按页管理，避免碎片，同样显存能装更多并发
3. **分块预填充（chunked prefill）**：长 prompt 切成小块插入，避免一个长请求把其他请求卡住
4. **预填充/解码分离（PD disaggregation）**：prefill 吃算力、decode 吃带宽，分到不同池子，各自扩缩容

外面再加：**多副本 + 按负载/前缀缓存亲和路由**，以及**准入控制**（`max_num_seqs`、`max_num_batched_tokens`）——宁可排队，也不要让显存爆掉集体失败。

### 连接层为什么必须和推理层分开

- SSE 连接寿命是分钟级，推理请求是秒级；混在一起会让长连接占住推理实例
- 推理副本重启/扩缩容时，连接断开会丢上下文
- 所以：**网关持有连接，推理只负责产出 token 流**，中间用流式 RPC，按 `message_id` 路由

### 容量怎么估

KV 缓存占用 ≈ `每 token KV 字节 × 上下文长度 × 并发数`，必须小于显存预留。所以：

- 上下文翻倍 → 并发砍半
- 想吃满并发，就要做前缀缓存（共享 system prompt 的 KV）
- 长上下文用户要和短请求分开池，否则会互相拖累

### 四个常见故障

| 故障 | 原因 | 症状 |
|---|---|---|
| 首 token 抖动 | 长 prompt 的 prefill 抢占 | P95 飙高但吞吐正常 |
| 集体超时 | 并发超过 KV 容量，触发抢占/重算 | 一起变慢，不是个别慢 |
| 单用户饿死其他人 | 没有公平调度 | 一个大请求卡住整批 |
| 流式中断 | 网关或 LB 的空闲超时 | 长回答被截断 |

### 如果模型来自 Azure OpenAI

模型层交给微软，但**配额从「机器」变成了「配额池」**，架构重点从扩容转成配额分配——配额感知路由、429 重投、降级链、合规留存，详见专页 [[Azure OpenAI 落地清单]]。

### worker 的租约与故障恢复

- 领取任务时加**租约**（lease）并定期心跳
- 心跳断了 → 租约过期 → 任务重新入队
- 所以 worker 里的副作用必须**幂等**（工具调用带幂等键），否则重派会重复下单
- 超时分级：单步超时、整 run 超时、排队超时（排队太久直接告诉用户「稍后重试」）

### 流式的三个细节

- **续传**：事件带自增 `seq`，重连时 `Last-Event-ID` 之后的补发
- **背压**：慢客户端要限速，缓冲超上限就合并或降采样（比如只发摘要），不要无限堆内存
- **心跳**：空闲时定期发注释帧，防止中间层把连接掐掉

### 容量怎么估

```
并发 run 数 ≈ QPS × 平均时长（秒）
worker 数 ≈ 并发 run 数 ÷ 每 worker 并发度（受模型限流约束）
SSE 连接数 ≈ 在线用户数 × 平均打开窗口数
```

单实例的 SSE 连接数主要受内存与文件描述符限制，10k 量级是常见起点；再多就横向扩网关，而不是把机器堆大。

### Agent 定义（SKILL.md / references / scripts）在哪加载

**在 worker 层加载，但不要从 git 直接读。** 正确链路是把 repo 当成源码，先构建成**不可变制品**，再由 worker 拉取。

```mermaid
flowchart LR
  R[企业 repo<br/>SKILL.md · references · scripts · manifest] --> CI[CI 打包<br/>校验 + 签名]
  CI --> AR[(制品仓库<br/>tar/OCI · 带 digest)]
  AR --> W[worker 启动/领任务时拉取]
  W --> V[校验 digest 与签名]
  V --> M[挂载到 run 的工作目录]
  M --> L[循环：读 SKILL.md → 按需读 references]
  M --> S[scripts 在沙箱子进程执行]
```

### 三种加载时机

| 方式 | 做法 | 代价 | 适合 |
|---|---|---|---|
| 打进镜像 | 定义随 worker 镜像一起构建 | 改一个字就要重新发布 | 单产品、定义稳定 |
| 启动时拉取 | worker 启动拉指定版本到本地缓存 | 发布快，需缓存管理 | 常规做法 |
| **按 run 拉取** | run 带 `agent_version`，worker 按需拉并缓存 | 最灵活，多版本并存 | 多 agent / 灰度 / 多租户 |

第三种最适合你们：**`agent_version` 跟着 run 走**，同一时刻可以并存两个版本做灰度，出问题把版本号切回去就行，不用回滚部署。

### 三个目录怎么用

- **SKILL.md**：启动只注入 `name + description`（几十 token），命中意图才读正文——这就是三级渐进披露
- **references/**：按需读单篇，不要把整个目录塞进上下文；大文件用「路径 + 摘要」引用
- **scripts/**：**必须在沙箱里跑**，不能作为 worker 进程内的函数。资源限额、无网络或白名单、只读挂载定义目录

### 一个 manifest 长什么样

```yaml
name: policy-assistant
version: 2026.11.1
digest: sha256:...
skills:
  - ./skills/policy-lookup
  - ./skills/ticket-triage
tools: [confluence.search, jira.get_issue]
limits: { timeout: 300s, cpu: 1, mem: 2Gi }
permissions: { network: deny, fs_read: [./references], fs_write: [./work] }
```

`digest` 与 `permissions` 是关键：前者保证「同一个版本号跑出来的是同一份代码」，后者让安全边界写在制品里，而不是靠 worker 全局配置。

### 四个坑

| 坑 | 后果 | 防法 |
|---|---|---|
| 从 git 直接读定义 | 分支漂移，同一版本行为不同 | 只认不可变制品 + digest 校验 |
| scripts 在 worker 进程内跑 | 一次恶意脚本拿到全部凭证 | 沙箱子进程 + 最小权限 |
| references 全量塞上下文 | token 爆炸、注意力稀释 | 按需读 + 路径引用 |
| 凭证写进 SKILL.md | 随制品扩散，无法轮换 | 由 runtime 注入短期 token |

## 落地顺序（四周）

0. 第 0 周：确认 Confluence/Jira 是用户 token 还是服务账号——决定后面所有权限设计
1. 第 1 周：接口契约 + 会话表 + 单库最小 RAG
2. 第 2 周：多租户过滤 + 上传异步化（状态机 + 断点续跑）
3. 第 3 周：上下文压缩 + 偏好抽取
4. 第 4 周：评测集 + 监控（召回、P95、成本）+ 灰度

## 五个必踩的坑

| 坑 | 后果 |
|---|---|
| 在 web 层拼上下文 | 前端与 agent 强耦合，改一次动两边 |
| 每次传全量历史 | token 成本爆炸，且与 agent 自己的记忆打架 |
| agent 直连业务库 | 绕过权限，审计断链 |
| 知识库更新不同步 | 用户照着旧政策操作 |
| 没有 run_id | 断线无法恢复、事故无法复盘 |

## 关联

- [[09-Harness]]：工具、沙箱、状态外置
- [[05-上下文压缩]]：预算与压缩
- [[06-记忆设计]]：偏好与长期记忆
- [[04-Agent 评测]]：每库回归题
- [[RAG 技法与生产化]]：更新、删除、多租户
- [[Personal Agent 核心要素]]：每人一个 agent 的边界
