# Docs publishing rules

每个迭代必须新增两样东西，且不删除历史：

1. `iterations/<date>-<nn>.html`：迭代记录 + 当次 todo 快照；
2. `architecture/<date>-<name>.svg`：架构图。

然后更新 `manifest.json`：

- 新增 iteration 条目，指向记录和本次架构图；
- 新增 architecture 条目；
- 更新 `updated_at`。

约束：

- 旧架构图只追加，不覆盖；
- 记录里写清楚「已做 / 未做 / 风险 / 下一步」；
- 架构图只画当前真实状态，计划和现状用不同颜色或标注区分；
- docs 页面通过 `/docs/` 访问。

## 验收清单（每个任务 / 每个动架构的提交）

- [ ] 全套 unittest 绿 + secret scan 0；影响检索质量/延迟的改动附 evals 前后对比；
- [ ] **动了架构（新增/修改组件、模块边界、数据流、存储、进程拓扑）的提交，必须带图**：
      新增增量 `<date>-<name>.svg` 并同步更新 `current-architecture.html`
      （图 + 运行栈 + 数据流 + 边界），且 bump `manifest.json` 的 `updated_at`；
      缺图不许合入——2026-12-23 ~ 12-29 约 30 个提交断档即是反例；
- [ ] 只改实现不动架构的提交可不带图，但若使 current-architecture 失真，同样必须更新。
- [ ] selfiter 实现的新工具/技能必须自带 eval 场景（门禁强制，见 backlog/task-selfiter-eval-gate）。
- [ ] 引导全应用/含 ONNX 灌库的慢测试放 `webchat/tests_slow/`（目录即规则，不进 selfiter 闸门 4 快套件）；快套件 <3 分钟，全量在 night-runner。

> 判定口诀：如果新架构图里会多一个框、多一条箭头、或某个框的副标题变了，
> 这个提交就是「动架构」，必须带图。

研究笔记：

- `memory-trends.html`：Agent 记忆趋势、证据、噪音与 backlog，Docs 侧栏「Agent 记忆趋势」进入。

当前视图：

- `current-architecture.html`：当前主架构与运行栈，Docs 侧栏「当前架构 / 运行栈」进入。
