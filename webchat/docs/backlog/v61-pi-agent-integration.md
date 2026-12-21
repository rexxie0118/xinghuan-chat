# v61 规格：pi 常驻 Agent 集成（含动态路由升级）

> 状态：待开发 · 前置依赖：**v60 成本护栏必须先合并**
> 评估结论：可行且契合度高（详见本文件「背景」）。集成对象：pi coding agent（MIT，pin 版本）。
> 人只负责审 diff；实现方式遵循 HANDOFF.md 的自主迭代闭环规则。

## 1. 背景与动机

- 现有两条执行引擎：AgentRunner（调度器 + MCP 工具循环，1736 行）与 mini agent（bash 循环，300 行）。
  mini 快而轻（实测 2 步 0.9s）但**无状态、6 步上限、只有 bash**；复杂任务、长任务、需要跨消息记忆的场景无引擎可接。
- pi（`@earendil-works/pi-coding-agent`）提供：RPC 长驻子进程模式（JSONL 双向）、持久会话（`--session-dir` + resume/fork）、
  compaction、完整 coding 工具链、**DeepSeek 内置 provider**（复用现有 key）。
- 安全边界恰好对齐：pi 官方要求跑在容器内（无内置沙箱）；星环已有每用户 apple 容器 +
  `runtime_idle_*` 生命周期（stop 1800s / delete 7d / purge 30d）。
- **动机排序**：① selfiter 自主开发能力换心脏（pi 驱动，能重构/调试/跑测试）② 用户侧常驻 agent ③ 上下文管理白拿。

## 2. 目标 / 非目标

**目标**
1. pi 以 `--mode rpc` 常驻进程形态跑在用户容器内，Python 侧 `PiRpcClient` 管理（启动/心跳/空闲回收/崩溃重启）。
2. 会话持久化：`--session-dir` 挂用户卷，容器停止后 `--resume` 续接（复用 checkpoint 模式）。
3. 动态路由升级：mini 运行中变复杂 → 交接包 → pi 接手（单向，每会话 ≤1 次）。
4. 事件映射：pi JSONL 事件（`message_update` delta / tool / `agent_settled`）→ 现有 SSE。
5. 成本计量：从 pi 事件提取 usage，接入 v60 护栏（配额、告警、归因到用户）。
6. selfiter 切换：`MiniAgentImplementer` 增加 pi 后端（先不做，接口预留，见 M3）。

**非目标**
- 不做 pi→mini 的降级回流（单向升级）。
- 不做多用户 BYOK（先共享 key + 配额，BYOK 另立规格）。
- 不做 pi 扩展生态开放给用户（权限画像默认最小集）。
- 不替换 AgentRunner 的路由地位（pi 是它手里的一张新牌）。

## 3. 架构

```
FastAPI（现有）
  └─ 用户容器（现有 apple 容器池 / 本地沙箱兜底）
       └─ pi --mode rpc --session-dir /data/pi-sessions --provider deepseek   ← 常驻
            ↕ JSONL over stdin/stdout（子进程 exec，经 SandboxRunner）
  PiRpcClient（新，webchat/pi_agent.py）：
    start / prompt / steer / abort / wait agent_settled / 崩溃重启(指数退避, ≤3)
    事件 → SSE：message_update.text_delta → delta 事件
              tool_execution*   → status 事件（"pi 正在执行 …"）
              agent_settled     → done 事件
  AgentRunner 分流（agent.py 决策树第 ⑤ 环后新增）：
    mode=agent & pi_enabled & (任务复杂 or 升级) → PiAgentAdapter
```

- 镜像：容器镜像加 Node ≥22.19 + pi CLI（pin 版本，`pi --version` 进镜像构建产物）。
- 密钥：`DEEPSEEK_API_KEY` 经容器 env 注入（现有通道），不落盘、不进镜像层。
- 权限画像（M2）：`--no-approve` + 禁扩展（`noExtensions`）+ 工具白名单（settings）+ 项目信任关闭（`--no-trust` 等效配置），杜绝用户工作区内容加载可执行扩展。

## 4. 动态路由与升级协议

**升级触发（三选一，先到先得）**
1. mini system prompt 增加第三种合法回复 `ESCALATE:`（模型自判搞不定时）；
2. `exit_status == LimitsExceeded`（6 步耗尽即"任务比预想复杂"）；
3. 会话内 token 消耗超阈值（v60 计量数据）。

**交接包**（写容器内 `HANDOFF.md`，pi 开局读 + 作为首条 prompt 的附件）：
```
原任务 / 已完成（含文件路径）/ 已失败（命令+returncode，防重蹈）/ 当前卡点 / 剩余预算
```
来源：mini 的 `trajectory.json`（现成全量轨迹）压缩为摘要——一次 LLM 调用。
Phase 2（可选）：按 pi session-format 把轨迹转 JSONL，`importFromJsonl` 无损续接。

**预算规则**：升级不清零——累计 = 已耗 + 新配额；每会话升级 ≤1 次；超配额如实告知用户并停止。
**体验**：升级时发 SSE status「任务较复杂，已切换强力 agent 继续」（pi 冷启动约数秒）。

## 5. 分期与验收

### M0 · PoC（1 天，止损点）
本地 `pi --mode rpc` + Python client：发 prompt→收 delta→`agent_settled`；`--resume` 续会话验证；DeepSeek 直连。
**验收**：一次会话跨两次进程存活，历史完整；usage 可从事件提取。

### M1 · 容器集成（2–3 天）
容器内 exec 启动 pi、session-dir 挂卷、SSE 映射、idle 生命周期接管、崩溃重启。
**验收**：admin 单用户端到端——web 发消息 → pi 流式回答 → 容器 idle 回收 → 再发消息自动 resume；
轨迹/会话文件落用户卷；176+ 测试全绿（新增 PiRpcClient 单测：fake pi 进程回放 JSONL）。

### M1.5 · Docker 适配器（追加 2026-12-21：硬件约束变更）

**背景**：开发机为 Intel Mac（i7-9750H/16GB），Apple `container` CLI 仅支持 Apple Silicon，永远不可用。
改用 **Colima + Docker**（`brew install colima docker`，VM 分配 2c/4GB，镜像 `linux/amd64` 原生）。
隔离语义：VM + 容器双层边界，对宿主 macOS 的隔离强于 Apple container，不打折。

范围：
1. `pi_container_runtime` 配置项（`docker` 默认 / `apple` 保留 / `local` 兜底），选择进程工厂。
2. Docker 进程工厂：argv 组装 `docker exec -e DEEPSEEK_API_KEY=… <ctr> pi --mode rpc …`；
   容器生命周期 `docker run -d --name … / stop / rm`（对齐 AppleContainerRuntime 的 ensure/inspect/stop 接口）。
3. 镜像：`node:22-bookworm`（amd64）+ 预装 pi CLI（npm，pin 版本）+ bash；构建脚本进仓库（`webchat/sandbox/docker/pi.Dockerfile`）。
4. fake docker CLI 单测（同 M1 fake 模式）；真实容器验证三项（exec / idle 停复 / 注入演练）等 Colima 就位后在本机执行。

**验收**：开关切 `docker` 后 fake e2e 全绿；Colima 就位后真实容器内跑通 prompt + resume + 注入演练并回填结论。

### M2 · 成本与安全加固（2–3 天，依赖 v60）
usage 计量入库（user_id 归因）、配额拦截、升级预算规则、权限画像、审计日志（pi 每条 bash 命令落 audit）。
**验收**：配额超限时优雅拒绝；注入演练（工作区放恶意指令文件）不逃逸容器；admin 面板可见每用户消耗。

### M3 · 动态路由 + selfiter 接口预留（2–3 天）
mini 升级协议 + 交接包 + 分流门控；`MiniAgentImplementer` 抽象出 `ImplementerBackend` 接口（pi 后端留 stub）。
**验收**：构造 6 步耗尽场景实测升级（交接包内容完整、pi 产出可交付）；`ESCALATE:` 单测；升级预算规则生效。
**验收后**：向非 admin 用户灰度开放（开关 `WEBCHAT_PI_AGENT`，默认关）。

## 6. 风险与止损

| 风险 | 缓解 | 止损 |
|---|---|---|
| pi RPC 非上游主路径，协议可能变 | pin 1.9.1；client 按 JSONL 协议文档实现并做协议快照测试 | PoC 不顺则放弃，沉没成本 1 天 |
| Node ≥22.19 进镜像 | 独立镜像 tag，主镜像不动 | 用 sidecar 容器跑 pi（仍是每用户隔离） |
| 余额烧穿 | v60 护栏先行 + 升级预算规则 | pi 仅 admin 可用 |
| 提示注入 | 容器边界 + 权限画像 + 审计 | 关闭用户文件上传进 pi 工作区 |
| 子进程故障域 | 崩溃重启 + 会话持久化（进程死了会话还在） | 回退 mini/tool loop（现有降级链不变） |

## 7. 迭代文档与交付要求

- 每期合并前：`webchat/docs/iterations/` 新增迭代页 + `manifest.json` 更新（规范见 HANDOFF.md §7）。
- 全程密钥零落盘（HANDOFF.md §8 红线），提交前 secret 扫描为 0。
- 交付物：`webchat/pi_agent.py`（client）+ `webchat/sandbox` 容器 exec 适配 + 决策树接线 + 单测/e2e。
