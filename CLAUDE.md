# CLAUDE.md · 星环 Chat

做任何涉及权衡的改动之前，先读这两个文件（一个字都不长，但都是裁决规则）：

- **[PRINCIPLES.md](PRINCIPLES.md)** — P1–P10 持久决策规则，按优先级排列；两条冲突时排前面的赢。示例：
  - P1 安全与隔离优先；P2 诚实优先于讨好；P3 零回归优先（全套 unittest + evals 前后对比是门禁）；
  - P4 软失败优先于阻断；P5 原样真相层（append-only + tombstone）；P6 接口先行；
  - P7 先度量后合并；P8 最低够用引擎 + 成本护栏；P9 状态外置与幂等恢复（进程可死，任务不丢，重跑不重复）；
  - P10 设计先查生态（时效敏感选型必须用 agent-reach 拉最新高星实现作参考，训练记忆只作线索）。
- **[GOALS.md](GOALS.md)** — 成功度量（指标/基线/目标/护栏/测量方法），"这样改算不算变好"以此为准。

## 硬性验收（每个任务 / 每个动架构的提交）

见 `webchat/docs/README.md` 的验收清单。要点：

1. 全套 unittest 绿 + secret scan 0；影响检索质量/延迟的改动附 evals 前后对比；
2. **动架构（新增/修改组件、模块边界、数据流、存储、进程拓扑）的提交必须带图**：
   新增 `webchat/docs/architecture/<date>-<name>.svg` + 同步更新
   `webchat/docs/current-architecture.html` + bump `webchat/docs/manifest.json` 的 `updated_at`；
   旧图只追加不覆盖；
3. 判定口诀：架构图里多一个框、多一条箭头、或某框副标题变化 = 动架构。

## 派工规则（Orca worker）

- **所有 worker 派工一律使用 GLM 模型**（如 `--model glm-5.3`），不使用 DeepSeek——
  余额受限，402 insufficient_balance 已两次中断任务（2026-12-31，Rex 指定）。
- 派工验收沿用本文件「硬性验收」与 webchat/docs/README.md 清单。

## 项目地图

- 运行入口：`python -m webchat`（Web, :8787） / `python -m webchat.worker`（队列 Worker）
- 任务规格与 backlog：`webchat/docs/backlog/`；迭代记录：`webchat/docs/iterations/`
- 当前架构视图：`webchat/docs/current-architecture.html`；历史图：`webchat/docs/architecture/`
- 交接归档（运维 + 待办）：`HANDOFF.md`
