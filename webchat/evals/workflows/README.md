# 多 bot 三跳链路评测集（workflow evals）

> 任务：multi-bot-eval-3hop（流水线直达第四跑）。上游「票据收集」bot → 报销 bot（核心：
> 表单/合计/限额走确定性节点）→ approval_gate → 提交 → 下游「记账归档」bot。
> 全部场景**机械断言**（字符串/计数/结构相等、Decimal 重算、事件序），不依赖 LLM 主观打分；
> 评测零真实 LLM token（llm_step 未使用，chat provider 全程零调用断言强制）。

## 资产结构

```
webchat/evals/workflows/
├── fixtures/
│   ├── expense-3hop.workflow.json   # 三跳链路 DSL + eval_scenarios（promote 门禁格式）
│   ├── users.json                   # 发起人/同部门 manager/他部门用户/admin
│   └── bots.json                    # 三个链路 bot + 他部门隔离探针 bot
├── scenarios/01…08*.json            # 8 个场景（7 必做 + 1 附加），可机械消费
└── README.md                        # 本文档
webchat/tests/test_workflow_eval_set.py        # 机械 runner（快套件，night-runner 消费）
webchat/tests_slow/test_workflow_eval_set_api.py  # 场景 04 的 API 边界补充（slow 套件）
```

runner（`test_workflow_eval_set.py`）消费场景 JSON 的 `steps`（start / drain /
slot_fill / approve / reject / topup / run / crash / snapshot / redeliver / assert，
每步带内联 expect）与 `assertions`（30 余种机械检查），并强制两条全局纪律：

- 引擎 `FakeChat` 全程零调用——评测链路只允许 ScriptedKernel stub（P8 成本护栏）；
- 每条失败信息以 `[场景id/变体]` 开头并指明坏在哪一步/哪一跳（P2 可读性）。

## 链路定义（expense-3hop）

```
intake(bot: expense-intake)           # 上游票据收集：附件/文本 → 结构化槽位（LLM 提取，
  │                                   #   输出原文进 journal 成 raw-fact）
draft(bot: reimburse-core)            # 报销 bot：基于上游原文起草表单（raw-fact 接力）
form(form_slot)                       # 表单填充（权威槽位，decimal(2) 强制类型）
total(transform)                      # round(住宿 + 餐费, 2)——Decimal 确定性合计（P2）
check_limit(condition)                # 限额校验 total ≷ 1000（声明式路由，非 LLM）
  ├─ ≤1000 → gate(approval_gate)      # manager(scope) 人审挂起
  │            └─ submit(tool_step, irreversible)   # 批准后提交（gate 前置门禁）
  │                 └─ bookkeep(bot: bookkeeper-archive)  # 下游记账+归档+通知
  └─ >1000 → deny_over_limit(tool_step)             # 确定性驳回分支
```

- 幂等键 `expense:{inputs.employee_id}:{inputs.period}`（P9：重复提交命中同一实例）；
- 三跳 bot_step 均以 bot 自身 scope 执行（权限不继承），scope 快照随实例冻结；
- bot_step 派发事件携带原始事实证据（上游 journal 产物原样 + 渲染后 question + 槽位
  原样值）——raw-fact 直传，不做有损总结（8e5f859 的证据契约）。

## 场景集：每个场景锁定的行为

### 01 端到端三跳（`01-end-to-end-three-hops.json`）

完整链路走通：三跳按依赖序逐跳派发（intake→draft→bookkeep）；每跳
`bot_step_dispatched` 证据与上游产物**逐字节相等**（raw-fact 直传断言，等于脚本回复
原文而非其子串/摘要）；每跳以自己的 persona / `bot:{id}` 身份执行；provenance 各归
各 bot；P8 分账 by_bot 各 1 次。

### 02 审批驳回路径（`02-approval-rejection-append-only.json`）

manager 驳回后：`approval_decided(rejected)` 事件带审批人与理由；gate 在 journal 落
failed 条目（含「审批被拒绝」）；实例终态 `failed`；submit（irreversible）从未执行、
下游从未派发；事件 seq 严格递增，实例重跑后事件流与 journal **逐字节不变**
（append-only 可完整回放）；终态实例对晚到任务无副作用。

### 03 金额一致性（`03-amount-consistency-p2.json`，两个变体）

三处金额相等：上游 raw-fact 提取合计 == transform(Decimal) 合计 == 下游收到合计，
且 runner 用 Decimal 重算槽位求和（ROUND_HALF_UP, 2 位）复核；下游 bot 回复注入被
篡改金额探针（999.99），断言它不出现在任何引擎侧确定性状态（journal 确定性节点产物/
工具参数/派发证据）——LLM 输出只落 bot 自己的 answer 字段，绝不回流金额路径。
`decimal-probe` 变体用 0.10+0.20=0.30 锁 Decimal 语义（浮点漂移会被字符串相等抓住）。

### 04 scope 隔离（`04-scope-isolation.json` + slow API 补充）

审批挂起时 `pending_approvals` 可见性矩阵：发起人可见不可批（member）、admin 可见
可批、另一部门 manager/member 完全不可见；**Item 19 起可见性按事件快照 scope 分级
扩展到当前卡点审批人（与 can_approve 同源）**，故同部门 manager 审批人可见可批，
权限面（can_approve 规则）零变化；他部门对定义也不可见；实例 scope 快照只含链路
三 bot，`foreign-sales-bot`（销售部）从不进入快照、从不被派发；每跳 kernel 以 bot
自身身份执行（发起人权限不传导）。
`tests_slow/test_workflow_eval_set_api.py` 把同一规则锁到 HTTP 边界：他部门/非审批人
用户对实例详情/事件/恢复入口一律 404；非发起人同部门 manager 能见待办+详情+事件。

> 原产品观察①（审批人非发起人 manager 不在 pending_approvals / 实例详情可见面内，
> 发现待办依赖发起人回帖/通知）已由 Item 19 修复，本场景断言未放开他部门/非审批人
> 边界（他部门 sales_manager/sales_member 仍 count=0）。

### 05 幂等（`05-idempotent-rerun.json`）

完成后四层去重：① 同幂等键再次 create_instance 返回同一实例（不新建）；② 终态实例
run() 是 no-op；③ workflow_bot_step 任务重投递（租约到期形态）凭 bot_step_result
事件去重；④ submit 恰好 1 次、每跳 kernel 恰好 1 次、事件/journal 不因重跑增行。

### 06 P8 预算（`06-budget-exhausted-p8.json`）

DSL 预算 patch 成 `max_llm_calls=2`：第三跳派发前被 headroom 拦下，实例挂起
`budget_exhausted`（软失败，事件带节点与用量）；`budget_topup` 追加后从 journal
快照继续——上游两跳不重跑、提交不重复，最终 completed 且 by_bot/by_node 分账正确，
topup 后预算值可断言。

### 07 故障恢复（`07-bot-failure-checkpoint-resume.json`）

下游 bookkeep 的 LLM 调用第一次注入故障（kernel 抛异常，worker 任务失败、实例停在
bot_wait、无 result 事件）；随后模拟进程死亡（status/suspend_reason 清零等价进程内存
消失，journal/事件/node_states 完整保留），`engine.run()` checkpoint 续跑：上游两跳
与 submit 零重执行、审批决定不被重复消费、bookkeep 同 input_hash 重派发且派发事件
不重复；任务重投递后正常完成，成功恰好一次（bot_step_result 事件 1 条）。

### 08 限额路由（附加，`08-over-limit-route-prune.json`）

total > 1000 走确定性驳回分支：deny_over_limit 执行（参数含合计 1500.00），
gate/submit/bookkeep 全部剪枝——不产生 approval_requested、不执行 irreversible
提交、不派发下游 bot；合计仍由 Decimal 精确算出。

## 消费方式

```bash
# 快套件（night-runner 与本地自查均覆盖）：
.venv/bin/python -m unittest webchat.tests.test_workflow_eval_set
# 场景 04 API 边界（slow 套件，夜跑全量覆盖）：
.venv/bin/python -m unittest webchat.tests_slow.test_workflow_eval_set_api
```

场景与 fixture 的 1:1 对齐由 `test_fixture_links_all_scenarios` 机械校验；promote
机械门禁（无 eval 场景不可 promoted）由 `test_promote_gate_requires_eval_scenarios`
锁定。新增场景：在 `scenarios/` 加 JSON（id 与 fixture.eval_scenarios 同步）即可被
runner 自动消费。

## 与其他资产的边界

- 检索质量评测（evals_v2）与本评测集正交：本集不动 kb/，零检索层改动；
- 引擎语义的单点回归归 `tests/test_workflow.py` / `tests/test_workflow_wiring.py`；
  本评测集锁的是**业务链路级行为**（三跳协作、金额契约、隔离、幂等、预算、恢复）。
