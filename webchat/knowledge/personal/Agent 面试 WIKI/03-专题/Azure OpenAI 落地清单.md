---
title: "Azure OpenAI 落地清单"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/部署
来源: "Azure OpenAI Service 实践整理"
复杂度: 进阶
aliases:
  - AOAI 落地
  - Azure OpenAI 架构
---

# Azure OpenAI 落地清单

> [!info] 一句话
> 用了 Azure OpenAI，**模型这一层你不用管了**（批处理、KV 缓存、GPU 调度都是微软的）；但配额从「机器」变成了「配额池」，于是架构重点从**扩容**转成**配额分配**。

## 一、谁负责什么

| 能力 | Azure 给 | 你还要建 |
|---|---|---|
| 模型推理 | ✅ 部署、批处理、KV 缓存 | — |
| 流式输出 | ✅ SSE | 网关透传与续传 |
| 内容安全 | ✅ 内置过滤 + Content Safety | 命中后的业务分支与审计 |
| 配额 | ✅ 按 deployment 的 TPM/RPM | **配额感知路由、排队、降级** |
| 会话/记忆 | ❌ | 会话表、run 表、profile |
| 知识库/检索 | ❌（可选用 AI Search） | 索引、ACL、增量同步 |
| Agent 循环 | ❌（可选用 Agents/Functions） | 循环、工具、沙箱、门禁 |
| 评测 | ❌ | 评测集、裁判、回归 |

**结论：Azure 替代的是「推理集群」，不是「应用后端」。**

## 二、整体架构

![[2026-11-10-Agent面试-系统架构图.png]]

> 左半是请求下行（浏览器 → 网关 → API → 队列 → Worker → 模型/检索），右半是事件回传（总线 → SSE 网关 → 浏览器），底部是共享的数据与治理层。

## 三、组件怎么选

| 需求 | Azure 侧 | 关键点 |
|---|---|---|
| 统一入口与限流 | **API Management** | 有 token 级限流、语义缓存、重试策略 |
| 向量检索 | **Azure AI Search** | 混合检索 + 语义排序 + **文档级安全过滤** |
| 异步任务 | **Service Bus** | 会话/顺序投递，适合 run 队列 |
| 计算 | Container Apps / AKS | 网关与 worker 分开扩缩 |
| 密钥 | **Key Vault + Managed Identity** | 不要 API key 硬编码 |
| 网络 | **Private Endpoint / VNet** | 关公网访问 |
| 观测 | App Insights + Azure Monitor | TokenTransaction、429 率、延迟 |
| 门禁 | Entra ID + RBAC | `Cognitive Services OpenAI User` 角色 |

## 四、配额策略（最容易被低估）

- **PTU 兜基线 + 标准部署吃峰值**：PTU 按小时计费、可预测；标准按 TPM 弹性但会 429
- **多 deployment 组池**：同模型多部署（或跨区域），网关按剩余配额分发
- **按租户分配 TPM**：大客户独立池，小客户共享池——否则一个大客户能打满全局
- **429 是常态不是异常**：退避 + 尊重 `Retry-After` + 重新入队
- **提额要提前**：银行场景走审批，通常不是当天能拿到

## 五、合规五条

1. **滥用监控留存**：确认是否已关闭或申请豁免，否则请求可能被留存
2. **数据驻留**：部署区域决定数据落哪，跨境业务按区域分池
3. **客户托管密钥（CMK）**：金融场景常要求
4. **网络**：Private Endpoint + 禁用公网
5. **日志**：不落原文，只落 `trace_id / token 数 / finish_reason`

## 六、成本控制

- 按 **deployment + 租户** 打标签，否则无法分摊
- 监控 `TokenTransaction` 与 429 率：429 高说明配额不够，不是模型慢
- 语义缓存（APIM）对 FAQ 类重复问题收益明显；对个性化对话基本无效
- 长 prompt 是成本主因：上下文压缩比换小模型更有效

## 七、四周落地

1. 第 1 周：APIM + 单 deployment + AI Search 单索引，打通流式
2. 第 2 周：会话/run 表 + 配额感知路由 + 429 重投
3. 第 3 周：文档级 ACL + 增量同步 + 引用
4. 第 4 周：评测集 + 监控看板 + 灰度（按租户切流量）

## 八、六个坑

| 坑 | 症状 | 防法 |
|---|---|---|
| deployment 名硬编码 | 换部署要改代码 | 配置中心 + 逻辑名映射 |
| `api-version` 不一致 | 行为随版本变 | 统一封装 SDK，版本入配置 |
| 把 `content_filter` 当 500 | 大量无意义重试 | 单独分支处理 + 提示用户 |
| 只按 QPS 限流 | 长 prompt 打爆 TPM | 按 token 预算限流 |
| 跨区域调用 | 延迟高、数据出境 | 就近部署 + 区域路由 |
| token 计数偏差 | 账单与预估对不上 | 以返回的 usage 为准，不用本地估算做结算 |

## 九、后端怎么写（模块骨架）

**先做模块化单体，不要一上来拆微服务。** 模块边界就是未来的服务边界，等真的需要独立扩容时再拆。

```
src/
├── api/            # BFF：鉴权、会话 CRUD、创建 run、SSE 端点
├── orchestrator/   # run 生命周期、上下文打包、事件落库
├── agent/          # 循环、工具注册、Skill 加载（制品）
├── retrieval/      # AI Search 查询、ACL 过滤、重排
├── inference/      # AOAI 客户端、配额路由、429/过滤处理
├── connectors/     # Confluence/Jira 同步
├── workers/        # 队列消费者
└── shared/         # 配置、模型、遥测、错误类型
```

### ① AOAI 客户端：一个地方管住所有调用

```python
from azure.identity.aio import DefaultAzureCredential, get_bearer_token_provider
from openai import AsyncAzureOpenAI

class Inference:
    def __init__(self, endpoint: str, deployments: dict[str, str]):
        cred = DefaultAzureCredential()
        token = get_bearer_token_provider(cred, "https://cognitiveservices.azure.com/.default")
        self._client = AsyncAzureOpenAI(
            azure_endpoint=endpoint, azure_ad_token_provider=token,
            api_version="2024-10-21", max_retries=0,   # 重试自己控
        )
        self._dep = deployments                          # 逻辑名 -> deployment

    async def stream(self, logical_model: str, messages, cancel):
        kwargs = dict(model=self._dep[logical_model], messages=messages,
                      stream=True, stream_options={"include_usage": True})
        stream = await self._client.chat.completions.create(**kwargs)
        async for chunk in stream:
            if cancel.is_cancelled: break
            if chunk.choices:
                yield ("delta", chunk.choices[0].delta.content, chunk.choices[0].finish_reason)
            if chunk.usage:
                yield ("usage", chunk.usage, None)
```

三个要点：**只用托管身份**（不出现 key）、`max_retries=0`（重试策略要按 429 与是否已出流分别处理）、`include_usage` 拿准确 token 数。

### ② SSE 端点：只做转发，不做生成

```python
@app.get("/v1/runs/{run_id}/events")
async def events(run_id: str, request: Request, last_event_id: int = 0):
    async def gen():
        async for ev in bus.subscribe(run_id, from_seq=last_event_id):
            if await request.is_disconnected():
                break
            yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {ev.json}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
```

`id:` 是续传的关键；`X-Accel-Buffering: no` 关掉代理缓冲。

### ③ Worker：领任务 → 组上下文 → 跑循环 → 发事件

```python
async def handle(msg):
    run = await runs.get(msg.run_id)
    ctx = await orchestrator.build_context(run)   # profile + summary + retrieved
    async with runs.lease(run.id):                # 租约，防重复执行
        async for kind, payload, finish in inference.stream(run.model, ctx, run.cancel):
            if kind == "delta" and payload:
                await bus.publish(run.id, Delta(run.id, payload))
            elif kind == "usage":
                await runs.record_usage(run.id, payload)
        await runs.finish(run.id, status="succeeded")
```

### ④ 检索：过滤写在查询里，而不是结果里

```python
hits = await search.search(
    search_text=query,
    filter=f"collection_id in ({ids}) and classification_le({level})",
    query_type="semantic", top=20,
    vector_queries=[VectorizedQuery(embedding, k=50, fields="content_vector")],
)
```

### ⑤ 配置与开关

- deployment 名、api-version、配额权重、超时全部进配置中心，**不进代码**
- 每个租户的并发与 token 预算单独配置
- 灰度按租户/用户分桶，不按请求随机

## 十、写法上的六个约定

1. **全异步**：一个 SSE 连接不能占一个线程
2. **取消要贯穿**：`CancellationToken` 一路传到 AOAI 请求，用户关闭页面就停
3. **错误分类**：429（可重试）、`content_filter`（业务分支）、超时（降级）、5xx（重试+熔断）
4. **已出流不重试**：第一个 token 到达后，任何重试都会让用户看到重复内容
5. **id 全链路**：`trace_id / run_id / message_id` 三个 id 贯穿日志
6. **录制回放**：把请求/响应存成 fixture，测试不依赖真实配额

## 十一、要不要建 worker 集群

先纠正一个常见误解：**Azure OpenAI 只提供推理，不提供任务队列、状态机、重试编排、人工审批。** 所以问题不是「用了 AOAI 还需不需要执行层」，而是「你的执行有没有超出一次 HTTP 请求的生命周期」。

| 场景 | 需要异步执行层吗 | 最小形态 |
|---|---|---|
| 单轮问答、流式、30 秒内结束 | 否 | API 内联透传 |
| 带 RAG 的单轮（检索 + 一次生成） | 否（检索同步） | API 内联，注意检索超时 |
| 文档入库、Confluence/Jira 同步 | **是** | 队列 + 后台进程 |
| 多步 Agent、工具调用 | **是** | worker + run 表 |
| 需要断点续跑、审批中断 | **是** | worker + 状态机 |
| 批量生成（几百份报告） | **是** | 队列 + 批处理 |
| 定时任务（每日摘要） | **是** | 定时触发器 |

**结论：几乎一定需要「异步执行层」，但不一定需要「常驻集群」。**

### 两张对照图

**方案 A：无 Worker 集群**（同步直连 + Service Bus + Functions）

![[2026-11-10-Agent面试-架构A-无Worker集群.png]]

**方案 B：有 Worker 集群**（常驻消费 · Agent Hub · 多步工作流 · Human-in-Loop）

![[2026-11-10-Agent面试-架构B-有Worker集群.png]]

| 对比项 | 方案 A | 方案 B |
|---|---|---|
| 执行位置 | Functions（按需、无状态） | 常驻 Worker 池（Container Apps） |
| 单次时长 | 受平台超时约束（消费计划约 10 分钟） | 基本不限，可跑几十分钟 |
| 断点续跑 | 困难（无跨步状态） | 检查点 + 租约，天然支持 |
| Human-in-Loop | 只能靠外部表 + 轮询 | 挂起/恢复内建，`waiting_approval` 状态 |
| 多步工作流 | 不适合 | 适合（Planner/Executor/Checkpoint） |
| 常驻缓存 | 无（冷启动重建） | 有（连接池、制品、前缀映射） |
| 成本 | 按调用计费，低流量更省 | 常驻计费，低流量不划算 |
| 适合阶段 | 当前（单轮 + 同步任务） | 接 Agent Hub / 多步 / 审批之后 |

### Azure 上的四级起步路线

| 级别 | 用什么 | 什么时候升 |
|---|---|---|
| L0 | API 内联，请求内跑完 | 单次 < 30 秒、无工具 |
| L1 | **Azure Functions 消费 Service Bus** | 有后台任务，但量小、可容忍冷启动 |
| L2 | **Container Apps Job / 常驻 Container App** | 任务变长、需要常驻连接池与制品缓存 |
| L3 | 多池 + 优先级 + 租户隔离 | 大客户 SLA、配额分层 |

另外一条捷径：**需要「多步 + 人工审批 + 超时重试」时，优先看 Durable Functions**——它自带持久状态、定时器、外部事件（等人审批就是外部事件），可以省掉自己写 run 表和租约。

### 什么时候必须从函数升级到常驻 worker

- 单次执行超过平台超时（消费计划默认 10 分钟）
- 需要常驻缓存（模型连接池、Skill 制品、前缀缓存映射）
- 冷启动会破坏体验（交互式长任务）
- 需要精细的租户隔离与配额分配
- 需要长连接（SSE 网关本身更适合常驻）

### 一句话判断

**看「一次执行有没有可能超过 60 秒、需不需要人中途介入」。** 两个都否，就在 API 里跑完；有一个是，就需要队列 + 执行层，形态可以从 Functions 开始，不必一上来就是集群。

## 关联

- [[Web 产品接入 Agent 的六件事]]：整体架构与其余五件事
- [[企业 AI 助手的接入路线图]]：节奏与取舍
- [[RAG 技法与生产化]]：检索侧设计
- [[12-Token 成本]]：成本与缓存机制
