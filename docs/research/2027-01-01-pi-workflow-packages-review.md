# 参考实现评审：pi workflow 包两例（安全 + 设计）

> P10 首次执行。评审对象：`@quintinshaw/pi-dynamic-workflows@3.19.1`、
> `@tintinweb/pi-subagents@0.27.0`（npm tarball，非仓库 checkout）。
> 方法：解包静态审查（依赖/脚本/网络/env/eval 扫描 + 架构阅读），未安装、未执行。
> 局限：未比对 npm tarball 与 GitHub 仓库一致性；若要安装须锁精确版本并补仓库比对。

## 一、安全审查（两包均通过，可进入试用评估）

| 检查项 | quintinshaw | tintinweb |
|---|---|---|
| 运行时依赖 | 仅 `acorn`（知名 JS 解析器） | `ajv`（schema 校验）、`croner`（cron）、`nanoid`——均知名 |
| 安装脚本 | 无 postinstall 钩子 | 无 |
| 网络外呼 | 仅 `web-tools.ts` 的 **Bing 搜索**（声明的 web-search 工具功能，非遥测） | 无（仅注释里的 agentskills.io 规范链接） |
| 遥测/上报 | 未发现 | 未发现 |
| eval / new Function | 未发现 | **主动禁用**（见下） |
| env 读取 | 仅 `PI_CODING_AGENT_DIR` 等 pi 自身路径变量 | 仅 pi 会话目录变量 |
| 子进程 | git worktree 操作（预期功能） | spawn 子 pi 进程（预期功能） |

P1 遗留：正式安装时锁精确版本（`@x.y.z`），并抽查 npm 包与 GitHub 仓库构建一致性；
先用 `pi -e` 单次试用再入 settings。

## 二、设计审查

### tintinweb：确定性日志（journal）工作流 —— 最有价值的参考

- **架构**：workflow 脚本跑在 `vm.createContext` 隔离 realm；每次 agent 调用追加
  journal 条目；**resume = journal 前缀重放**（Temporal 式确定性重放）。
- **关键细节（全部可直接抄）**：
  1. `codeGeneration: { strings: false }` 关闭 eval/Function，作者诚实标注
     "这是确定性边界，不是对抗恶意脚本的安全边界"（P1 表述典范）
  2. **禁 `Date.now()` / `Math.random()`**——否则重放前缀分叉；错误信息本身就是
     给模型的教育（"把时间戳通过参数传入"）
  3. journal 条目 = **位置 + 该步决定因素的全量哈希** 双键；重放遇到首个不匹配
     即停，之后全部真实执行（乱序复用 = 复用不同上游条件下的结果）
  4. 失败的 agent 在 journal 里记为失败、**永不被重放为成功**——恢复某个死在第
     5 步的运行就是为了重跑第 5 步
  5. 带 `resume` 会话的调用**整体放弃缓存**（粗但正确，避免跨运行 id 悬空）
- **编排**：子 pi 进程并行 spawn，工具拒绝链、turn 上限、parallel spawn 命名去重。

### quintinshaw：动态工作流 + 工程化纪律

- **架构**：内置 workflow 库（deep-research / code-review / adversarial-review…）、
  agent registry + 模型路由、per-agent usage 记账、delivery-state、fs 持久化、
  worktree 隔离、/workflows TUI。
- **值得注意的工程实践**：workflow 语法有**文档自动生成 + docs:check 回归**
  （`generate-workflow-capabilities.ts --check`），还有 comprehension 测试
  （`run-workflow-comprehension.ts`）——把"模型是否理解 workflow 语法"当回归
  测试跑。对应我们的教训：DSL 变更必须同步文档+评测，机械门禁（P10/P7 的交叉点）。

## 三、可直接借用清单

| # | 借用物 | 来源 | 落到 xinghuan-chat 哪里 |
|---|---|---|---|
| 1 | **journal 前缀重放模型**（双键 + 失败不复用 + resume 放弃缓存） | tintinweb `journal.ts` | WorkflowInstance 的实例级 checkpoint 设计（P9 下沉）——比"存最后节点"更细：每步产物+输入哈希 |
| 2 | **确定性沙箱参数集**（fresh realm / codeGeneration off / 禁时钟随机 + 教育型错误文案） | tintinweb `worker-source.ts` | workflow `transform`/脚本节点的执行安全参数（不重复发明） |
| 3 | "确定性边界 ≠ 安全边界"的**诚实声明格式** | 同上 | 写进 workflow DSL 文档的安全章节 |
| 4 | **per-agent usage 记账** | quintinshaw `agent-usage.ts` | WorkflowInstance 预算记账字段（P8 实例级成本） |
| 5 | **workflow 语法 docs:check + comprehension 回归** | quintinshaw `scripts/` | workflow DSL 变更的机械门禁（接 eval-gate 模式） |

## 四、仅参考清单

| # | 项 | 为什么只参考 |
|---|---|---|
| 1 | croner 会话内 cron | 定时触发应属平台级（selfiter file queue 模式），不在 pi 会话内做 |
| 2 | 子 pi 进程编排 | 我们 bot_step 走平台 worker 队列；pi 只是执行后端之一 |
| 3 | 内置 deep-research / code-review workflows | 业务域不同；但其**阶段划分**可对照我们的 builtin workflow 清单 |
| 4 | TUI widget / fleet view | 我们的界面在 webchat 前端 |
| 5 | deep-research fan-out 到百级 subagent | 形态有趣但预算不可控（P8 会拒绝默认开启） |

## 五、边界重申

两包都是**开发者会话内**的多 agent 编排：单用户、OS 权限、无多租户 RBAC、
无业务审批门、无业务实体。xinghuan-chat 的业务工作流引擎（多租户 + 审批 +
实体 + 审计）仍按 `task-workflow-bots.md` 自研——本评审的价值是它的
journal/沙箱/记账/文档门禁四个设计点直接进我们的规格。

## 六、补充：@agimon-ai/po-workflow 快评（P10 用法 2 补齐）

拉取 `0.0.0-alpha.363`（npm search 里的描述即此包，需显式指定版本号，
latest dist-tag 指向未发布的 stage 版）。

**结论：不试装，仅参考。** 依据：

- 不是轻量扩展而是整个平台：15+ 个内部 `@agimon-ai/po-*` alpha 子包
  （approval/artifact/core/db/session/ui…），且**构建在 `@mastra/core@1.89`
  之上**，另拖 drizzle-orm/hono/effect 全家桶
- README 自述："Alpha: workflow and recovery contracts may change between
  releases"；Node≥24；无独立 CLI（必须整个 Po 宿主）
- 安全扫描：`workflowInspection` dist 文件命中 child_process/eval 模式——
  alpha + 重依赖下做完整安全审查成本不成比例，直接放弃

**可对照的三个设计点**（读文档即可，不必装）：

1. `*.workflow.yml` 的 **GitHub Actions 风格 jobs 语法**——与我们 DSL 的
   job 依赖描述对照查漏
2. **recovery 保存工具策略要求**："启动器用 code mode 需要 owner 与每个
   managed agent 都有 discover+exec 权限，run 会把这个要求存下来供恢复"——
   权限要求随实例持久化的思想，对应我们 bot_step 的 scope 快照
3. **approval 是独立子包**（`po-approval`）——审批作为一等公民分层，
   与我们 approval_gate 节点的独立实现一致

## 七、三种用法映射（对照最初提出，确认闭环）

| 最初提的用法 | 落点 |
|---|---|
| ① Rex 开发流直接试装（selfiter 编排/调研 fan-out） | **行动项**：安全审查已过，待 Rex 决定后锁版本 `pi install git:…@<commit>` 或 `pi -e` 试用；selfiter 编排属平台队列职责，不装进实现者会话（见 ③） |
| ② 作设计参考对照 WorkflowInstance 查漏 | 本评审三/六节：journal 双键、确定性沙箱、usage 记账、docs:check、po-workflow 的 jobs/recovery/approval 三点 |
| ③ bot_step 执行面分层：pi 是后端之一，会话内编排与平台级工作流不冲突 | 第五节「边界重申」+ 仅参考 #2 |

> 版本快照：本评审基于 2027-01-01 npm tarball；安装前需重核版本与仓库一致性。
