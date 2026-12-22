# 规模蓝图：从单机原型到 10 万员工（scale-to-100k）

> 背景：公司 10 万员工。当前单机原型实测容量 ≤50 用户，差 3 个数量级。
> 结论：**架构形状正确（多租户骨架可保留），需要换引擎而非重写。**
> 本文档是 Phase A 启动依据；每阶段结束回顾一次假设。

## 1. 容量数学（规划假设）

| 项 | 假设 |
|---|---|
| 员工 / DAU | 100,000 / 5k–20k（渗透 5–20%） |
| 消息量 | ~10 条/人/日 → 5–20 万次对话/日 |
| 峰值并发 | 200–1,000 会话 |
| LLM 消耗 | 2–4k token/答 → **月 30–90 亿 token（¥1–10 万/月，真正大头）** |
| 执行池并发 | 50–200 个同时活跃的 agent/沙箱 |

## 2. 逐层判决

| 层 | 判决 | 说明 |
|---|---|---|
| RAG 直答 | ✅ 保留横扩 | 无状态（检索+LLM API），占流量 90%+，不需要容器 |
| 多租户骨架 | ✅ 全保留 | per-user 计量（pi_usage_events）/配额/审计/部门 KB 隔离 |
| 主库 | ⚠️ 已备好切换 | `db.py` 双方言（psycopg 类 + `WEBCHAT_DB_URL` 分发）；`pg_migrate.py` 带 `--verify` 全量对账 |
| KB 检索 | ⚠️ 迁移即用 | `kb_pg_migrate.py` + `kb_pgvector_migrate.py` + `WEBCHAT_KB_DB_URL` |
| per-user 常驻容器 | ❌ 换执行池 | 10 万常驻容器不可行；改"按需沙箱池"。**前置条件已满足**：v61 的确定性 session-id + 会话 JSONL + resume 即池化前提 |
| 自定义 IdP | ❌ 接企业 SSO | OIDC 客户端保留；IdP 改为 AD/SAML 代理 |
| 引擎（mini/pi） | ✅ 保留 | 引擎无关，跑在执行池里 |
| 部署形态 | ❌ LB + 多实例 | 单机+tunnel → Linux 原生 docker（无 VM 层）→ K8s |

## 3. 三阶段路线

### Phase A（0→1k 用户）：单台 Linux 盒子
- docker 原生（无 VM），service + PG 同机起步
- **PG 上线**（任务见 backlog Phase A-1）：`pg_migrate --verify` 对账后切 `WEBCHAT_DB_URL`
- KB 迁 pg + pgvector；每日 `pg_dump` 备份
- 容器限额收紧 + pi 并发闸门；非 admin 放开（mini + 受控升级）
- 验收：全员可用一周，配额/归因/审计在 PG 上正确工作

### Phase B（1k→10k）：拆状态 + 执行池

> 详细任务规格：`phase-b-1-executor.md`（Executor daemon + 协议契约，接口已冻结）。
- service ×2 behind LB；`active_runs`（取消令牌）与 SlidingWindowLimiter 移 Redis
- 执行节点池 ×3–5：沙箱按需秒建（对齐 v61 会话 resume），pi 会话文件落对象存储/PG
- LLM 网关：模型分级路由（RAG→便宜模型；agent→pi）、强制缓存、**部门预算硬顶**
- 验收：峰值 200 并发会话 P95 < 5s；单部门预算触顶不影响其他部门

### Phase C（10k→100k）：K8s 化
- 执行池 → gVisor/Firecracker 级沙箱（密度百倍）；多可用区
- 企业 SSO（AD/SAML 代理）+ 正式计费/计账
- 验收：1 万 DAU 稳态运行一个月；成本模型（infra vs LLM）复盘

## 4. 成本敏感度（Phase B/C 的核心约束）

LLM 账单 >> 基础设施（约 10 倍）。三个杠杆：
1. 模型分级路由（RAG 的 90% 流量用最便宜模型）
2. 提示缓存最大化（v61 已验证 92% 命中率的价值）
3. 部门级预算 = 硬顶而非告警

## 5. 当前不做什么

- 不做 K8s、不做多区域、不做 BYOK 计费——每阶段末回顾假设再动。
- 不把常驻容器带进 Phase B：执行池按需沙箱是 Phase B 的第一张 ticket。
