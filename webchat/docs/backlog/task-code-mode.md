# 任务：Code Mode 原型——模型生成代码、沙箱编排工具、只回传必要结果

> 参考：Anthropic Programmatic Tool Calling / Cloudflare Code Mode。
> 动机（实证）：pi 工具循环是 JSON tool calling，每轮工具结果全量回上下文；
> selfiter 曾因 20k TokenThresholdReached 提前中止（commit f3d9e5e）。
> 目标：确定性计算交给代码，不确定性决策交给模型（P8）。
> 原则：P6 接口先行、P7 先度量后合并、P3 零回归（开关门禁默认关）。
> 状态：**已完成（2026-12-31）**，gate 默认关闭合入。

## 现状约束（开工时）

- 工具统一走 `ToolRegistry.call_tool(name, arguments)`（webchat/tools.py）。
- 沙箱是一次性执行：`SandboxRunner.run(RunRequest)` → `RunResult`，
  LocalSubprocessRunner 用 `subprocess` + `communicate`（webchat/sandbox/local.py）。
- 沙箱内代码无法直接访问宿主的 ToolRegistry——需要一条**回调协议**。

## 交付（实现说明）

1. **回调协议（stdio JSON 行协议）** —— `webchat/sandbox/__init__.py` 定义契约
   （`CALLBACK_MARKER`、`CodeModeSpec`、`RunRequest.code_mode`），
   `webchat/sandbox/local.py` 实现：子进程向 stdout 写一行
   `@@XH_TOOL_CALL@@ {"seq":1,"tool":...,"arguments":{...}}`，父进程
   （webchat 进程内，持有 registry）执行 `call` 后把结果 JSON 写回子进程 stdin；
   子进程继续运行直到正常退出。stdin 在回调模式下保持打开（初始载荷走 argv）。
   - 安全约束：callback 仅 LocalSubprocessRunner 启用（`request.code_mode`
     其余 runner 忽略，Apple/Docker 在文件头注明扩展点，P6）；
     `Settings.sandbox` 非 local 时即使 gate 打开也不注册 code_mode.run
     （P1：不让代码悄悄落到更弱的执行后端）；只开放
     `Settings.code_mode_allow_tools` 白名单（默认空 = 全禁）；每次运行
     callback 次数上限 `Settings.code_mode_max_callbacks`（默认 32，超限
     回应错误并 kill 进程组中断）；总时长仍受 run timeout 约束；全部
     callback 记入 `RunResult.callbacks` trace 与 `audit_events`（每次
     callback 一条 `tool_call` + 每次运行一条 `code_mode_run` 含明细）。
   - 子进程崩溃 / 管道断裂 / 损坏 marker 行：父进程全部软处理，返回
     RunResult 不抛异常（P4）。
2. **stub 生成** —— `build_tool_stubs(registry, allowlist)`（webchat/code_mode.py）
   生成 `xh_tools.py`：函数名 `xh-kb.search` → `xh_kb_search`，类型提示与
   默认值来自 list_tools 的 schema，docstring 含工具描述与参数说明；运行时
   `_call` 走上述行协议；协议/白名单/超限错误抛 `XhToolError`，工具自身
   `isError` 作为数据返回。代码里 `from xh_tools import xh_kb_search` 即可调用。
   入口包装 `_xh_entry.py` 保持 `-I` 隔离（脚本目录不进 sys.path）的同时
   通过 `runpy` 以 `__main__` 运行用户代码。
3. **新工具 `code_mode.run`** —— 注册进 ToolRegistry（`register_code_mode_tool`
   由 `build_tool_registry` 调用，gate `Settings.code_mode_enabled` 默认 false，
   关闭时工具不可见）。入参 `{code, timeout}`（timeout 默认 30s、硬上限
   `code_mode_max_timeout` 60s）；文件物化 stub + 入口包装 + 用户代码 →
   LocalSubprocessRunner(code_mode) 执行；stdout 尾部 `## RESULT` 段
   （≤4000 字符）作为返回给模型的聚合结果（无标记时退化回传 stdout 尾部
   并注明）；callback 明细只进 trace/audit 与 `RunResult.callbacks`，不进
   模型上下文。工具 description 附白名单 stub 的紧凑 API 摘要。
4. **度量对比（P7 验收核心）** —— `webchat/tests/test_code_mode_benchmark.py`：
   同一多工具任务（xh-kb 检索 ~2KB + xh-time 取日期 + 汇总，FakeChat 固定
   脚本），N 轮 tool loop vs 一次 code_run，token 估算用
   `kb.context_budget.estimate_tokens/estimate_messages`（含每轮重发
   tools schema）。

### 度量结果（2026-12-31 实测，本机）

| 指标 | tool loop（3 轮：2 工具 + 终答） | code_run（1 工具 + 终答） | 差异 |
| --- | --- | --- | --- |
| prompt token 估算（含 schema 重发） | 4207 | 791 | **-81%** |
| LLM 调用次数 | 3 | 2 | -1 |
| 墙钟（实测，FakeChat 无 LLM 延迟） | 0.002s | 0.094s | +92ms 子进程开销 |
| 端到端投影（+1.8s/次 LLM 往返，GOALS G2 首字 1.31–2.33s 取中值） | 5.40s | 3.69s | **-31%** |
| 进入模型上下文的工具结果字符 | 1976 | 140 | **-93%** |

复跑：`.venv/bin/python -m unittest webchat.tests.test_code_mode_benchmark -v`
（断言 code_run prompt tokens < loop 的一半、LLM 次数更少、工具结果字符
减半以上；数字打印在测试输出里）。

5. **测试** —— `webchat/tests/test_code_mode.py`（18 例）：协议往返（工具级 +
   registry 级）、白名单拒绝（子进程收到 XhToolError）、callback 超限中断
   （exit=-9、`callback_over_limit`、不挂父）、子进程硬崩溃不挂父、stub
   schema 正确（签名/默认值/docstring/可编译/可执行）、enabled=false 时
   工具不可见、sandbox 非 local 时 gate 打开也不注册（P1）、run timeout、
   工具 isError 作为数据、trace/audit 记录、经典 RunResult payload 形状不变
   （P3 零回归）。

## 配置（Settings / env）

| Settings 字段 | env | 默认 | 含义 |
| --- | --- | --- | --- |
| `code_mode_enabled` | `WEBCHAT_CODE_MODE_ENABLED` | false | gate：false 时 `code_mode.run` 不注册不可见 |
| `code_mode_allow_tools` | `WEBCHAT_CODE_MODE_ALLOW_TOOLS` | ""（全禁） | 逗号分隔白名单（registry 工具全名，如 `xh-kb.search,xh-time.now`） |
| `code_mode_max_callbacks` | `WEBCHAT_CODE_MODE_MAX_CALLBACKS` | 32 | 每次运行 callback 上限（超限中断） |
| `code_mode_max_timeout` | `WEBCHAT_CODE_MODE_TIMEOUT_SECONDS` | 60 | code_run 入参 timeout 的硬上限 |

任务规格里的「code_mode.enabled / settings.code_mode_allow_tools」落地为
上述 Settings 平铺字段（与 `tools_enabled` 等既有惯例一致）。

## 边界

- 不做 Apple/Docker runner 的 callback（两文件头已注明扩展点：把行协议
  桥接到容器 attach/exec 流）；不做并行子任务编排；不改 mini/pi 现有
  tool loop 行为（开关关闭时零变化：经典 RunResult 键集合不变、
  registry 默认无 code_mode.run）。
- 后续（未做）：真实 LLM 端到端（把 code_mode.run 接进 mini/pi 的工具
  面）、Apple Container 回调桥、stub 的 `**kwargs` 退化参数名场景。

## 验收

- [x] 新增 unittest 全绿（test_code_mode 18 例、test_code_mode_benchmark 1 例）；
      tool loop 回归：test_tool_loop / test_tools / test_tools_pool 不变绿；
- [x] secret scan 0（`git show HEAD | grep -cE ...` 于提交时核验）；
- [x] 度量对比数据入报告（上表 + 测试输出）；
- [x] 架构判定：引擎框（AgentKernel/AgentRunner = Tool Registry 所在框）
      副标题 + Local subprocess 副标题更新，无新增框/箭头 → 新增
      `architecture/2026-12-31-code-mode.svg`（复制当前图改副标题）、
      current-architecture.html 同步、manifest.json 更新。
