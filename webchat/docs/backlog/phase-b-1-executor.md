# Phase B-1 任务：Executor 拆分——执行层独立成池（10 万员工路线的第一大件）

> 父文档：scale-to-100k.md Phase B-1 · 触发条件：真实用户 > 50 或单机 pi 并发持续饱和
> 设计原则：**接口先行**——TaskMessage（入队）与 EventRecord（回传）两个协议一次定死，
> 之后每个阶段只加执行节点、不改协议。
> 现状铺垫（已就绪）：pi RPC=JSONL 进程边界协议（可加一跳）；确定性 session-id + resume
>（任一节点可续会话）；DOCKER_HOST 透传（远程 docker 可指）；事件→SSE 映射现成。

## 目标拓扑

```
[Mac / API]  FastAPI：HTTP/SSE、鉴权、ContextAssembler（装配在 API 侧，不下池）
             → 写 TaskMessage 入队（PG 表，SKIP LOCKED）
[Linux 盒子] Executor daemon ×1（同构可复制到 ×N）
             · 消费队列 → 本机 docker 原生起**按需沙箱**（每任务一个，用完销毁）
             · pi JSONL 事件 → EventRecord 写回（PG events 表 + NOTIFY）
[数据层]     PG（主库+KB+队列+events+会话文件）——PG 迁至 Linux 盒子（与执行层同址）
```

## 协议契约（冻结项）

### TaskMessage（API → 执行池）
```json
{ "task_id": "", "attempt": 1, "session_id": "pi-<deterministic>",
  "conversation_id": "", "user_id": "",
  "engine": "pi", "prompt": "", "context_sections": {/* assembler 产出 */},
  "resources": {"memory": "768m", "cpus": "1"}, "created_at": "" }
```

### EventRecord（执行池 → API）
```json
{ "task_id": "", "seq": 0, "type": "delta|status|tool|done|error",
  "payload": {}, "ts": "" }
```
投递：写 PG events 表 + `pg_notify`；API 侧 SSE 订阅 NOTIFY 转发（Psycopg LISTEN）。
Redis Stream 作为 Phase B-2 的升级路径，本阶段不引入。

## Executor daemon 设计（webchat/executor.py）

1. **消费循环**：`SELECT ... FOR UPDATE SKIP LOCKED` 认领任务 → 心跳续租（lease，
   崩溃后租约过期任务自动重投，attempt+1，上限 3 次）。
2. **沙箱策略**：**按任务一次性沙箱**（非 per-user 常驻）——密度优先；
   会话 JSONL 持久化到 PG（large object），下个任务 resume 时挂载。
   热用户优化（常驻容器）列为后续，不进 B-1。
3. **Runner 复用**：直接复用 `DockerContainerRuntime` + build_argv（本机 docker 无 VM 层），
   只把"spawn 进程"换成"spawn + 事件转发循环"。
4. **会话文件外置**：session JSONL 每步落 PG large object（key=确定性 session_id）；
   任何节点可按 session_id 取回并 `--resume`。
5. **可观测**：节点心跳表（executor_heartbeats），队列深度/租约过期/完成率指标。

## 全局并发调度

- 全局并发池：`pi_running < GLOBAL_CAP`（Redis 信号量是 B-2 升级；B-1 用 PG 乐观计数即可）
- 每用户公平性：同 user 超过 1 个运行中任务 → 新任务排队尾（防单用户独占）
- API 侧原有 cap=2 闸门退役，语义并入调度器

## 边界

- RAG 直答不经过执行池（无状态 API 直扩，与 Executor 无关）。
- 不做 K8s / 多区域 / Redis（B-2）；不做常驻热用户容器优化（后续）。
- Mac 退役为开发机，生产 = Linux 盒子（API+PG+Executor 同机起步，节点随时可拆）。

## 验收

- 双机拓扑跑通：Mac 发起 → Linux 盒执行 → SSE 实时回传（事件延迟 < 500ms）
- 崩溃演练：kill executor 运行中任务 → 租约过期重投 → resume 续跑（≥1 演练）
- 单节点 10 个并发任务资源公平分配；usage/审计归因不变（PG）
- 协议冻结：TaskMessage/EventRecord schema 有版本字段与文档
- 全套测试绿 + secret scan 0
