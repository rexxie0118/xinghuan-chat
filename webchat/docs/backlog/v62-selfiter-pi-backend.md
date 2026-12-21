# v62 规格：selfiter 切换 pi 后端（自主开发能力换心脏）

> 状态：待开发 · 前置：v61 已合并（main `b549645`），`PiImplementerBackend` stub 已就位。
> 分支：`v62-selfiter-pi`（从 origin/main 切出）。
> 动机：v61 后 pi 常驻引擎在 chat 里已验证（真实执行/缓存/计量/审计）；selfiter 的自主实现
> 仍在用 mini bash 循环（单线程命令、无文件编辑工具、6 步上限）。切 pi 后端 = 星环能真正
> 重构、多文件编辑、自跑测试——自我迭代闭环的核心升级。

## 1. 目标 / 非目标

**目标**
1. `PiImplementerBackend` 从 stub 变为完整实现：在隔离 worktree 里驱动 pi 完成任务实现。
2. `ImplementerBackend` 接口形式化（mini / script / pi 三个实现并列），配置切换：
   `WEBCHAT_SELFITER_BACKEND=mini|pi`（**默认 mini**，真实验证一轮后再翻转）。
3. 轨迹持久化：pi 会话 JSONL 落 `data/runs/selfiter/<run_id>/`，作为轨迹审计物（替代 mini 的 trajectory.json 语义）。
4. 成本归因：复用 `pi_usage_events`（user_id=触发者，conversation_id=track id），走 v61 24h 配额与 v60 TokenBudget。
5. 审计与安全：权限画像同 chat（no-extensions/no-MCP/工具白名单），bash 审计逐条落盘。

**非目标**
- 不改五闸门流程（实现 → 门禁 → 分支 commit → 人工审 diff）。
- 不做容器化（自主跑在宿主 worktree 里，隔离靠 worktree + 闸门；容器化跟随 M1.5 真实验证后另行评估）。
- 不做 mini→pi 升级（自主跑直接选后端，无动态升级）。

## 2. 实现要点

- **进程模型**：每任务一个专用 pi RPC 进程（非常驻，跑完即收），`--session-dir data/runs/selfiter/<run_id>`；
  崩溃重启沿用 bounded backoff；总超时 900s（stub 已有默认值）。
- **cwd** = 隔离 worktree；pi 的项目信任关闭（不可加载 worktree 内扩展）。
- **提示纪律**（继承 MiniAgentImplementer 的硬教训，写进 system prompt / 任务首条）：
  只跑自己写的测试文件；禁止 git 写操作（add/commit/stash 等）；全量套件是门禁的事。
- **预算**：任务级 TokenBudget（默认沿用 selfiter 120k，env 可调）；超限 → TrackResult(phase="cost_guard") 现有语义。
- **失败语义**：pi 进程不可用 → 回退 mini 后端并在 TrackResult.warning 注明（自主跑不因引擎缺失而失败）。
- `webchat config` / CLI 参数：`--backend pi|mini` 覆盖 env。

## 3. 分期与验收

### 单期实现（预估 2 天）
- fake pi 进程单测：会话落盘、预算拦截、失败回退、轨迹文件。
- `WEBCHAT_SELFITER_BACKEND=pi` 全链路 fake e2e（track → implement → gate → commit）。
- **验收**：227+ 测试全绿；默认仍 mini（行为零变化）；pi 后端被显式选中时一切门禁照常。

### 真实自主跑（验收旗舰，合并后执行）
- 从 backlog 选一个小任务（建议：**KB 路由策略第一步**——给 `common` 库补 HR 高频文档，或路由提示词优化），
  用 `--backend pi` 让星环自己实现，走完整闭环：实现 → 门禁 → 分支 commit → 人工审 diff。
- **验收**：真跑一次成功交付；pi 会话轨迹可审计；成本归因正确。

## 4. 风险

| 风险 | 缓解 |
|---|---|
| pi 自主跑成本高于 mini | 任务级预算 + 24h 配额双闸；真实跑前看 M0 实测单价（~¥0.0004/轮）估算 |
| pi 在宿主 worktree 全权限 | 无容器边界（同现状 mini）；闸门 + 审计 + 单用户前提；容器化待 M1.5 真实验证后评估 |
| pi 改坏 worktree 外文件 | worktree 隔离本身；审计可追责；不碰 main |
