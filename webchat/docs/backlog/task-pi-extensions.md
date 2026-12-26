# 任务：pi 扩展（权限门 + 审计桥 + 星环工具桥）

> 背景：星环的 pi agent 目前启动参数带 `--no-extensions --no-mcp --no-skills`，
> 没有任何插件能力——pi 的 bash 工具可执行任意命令（无护栏），工具调用对星环审计不可见，
> 也拿不到 xh-* 领域工具（只能靠 bash 猜脚本）。
> pi 1.9.1 原生支持 extension（TS 模块）。文档：
>   /Users/mac/.pi/agent/install/releases/1.9.1/node_modules/@earendil-works/pi-coding-agent/docs/extensions.md
>   examples: .../examples/extensions/（permission-gate.ts / todo.ts 等）
> CLI 文档（docs/cli.md）：`--no-extensions` 下**显式 `-e <path>` 仍会加载** → 只加载仓库内受审
> 扩展，不做自动发现（安全）。

## 运行环境约束（重要，先读）

- 本地 runtime：pi 在宿主机进程，cwd = `webchat/data/runs/pi/<user>/<conv>`，
  agent_dir = `webchat/data/runs/pi/agent-dir`；环境继承服务进程（`inherit_env=True`）。
- **生产当前是 docker container runtime**（plist `WEBCHAT_PI_CONTAINER_RUNTIME=docker`）：
  pi 在容器 `xh-pi-*` 内，cwd=/workspace/sessions/...，session_dir=/workspace/pi-sessions，
  agent_dir=/workspace/pi-agent；容器里 `/workspace` 是 docker volume。
  宿主机仓库不在容器内（容器只有 python3 无项目依赖）→ xh-* 工具在容器内不可用。
- `PiAgentConfig.build_argv`（webchat/pi_agent.py）传 `--tools read,edit,write,bash` 白名单；
  扩展注册的自定义工具必须列进 `--tools` 才能对模型可用（工具名/通配符）。
- `webchat/pi_agent.py` `_default_client_factory` 构造本地/容器两种 config；
  `webchat/selfiter.py` 也构造 PiAgentConfig（必须保持兼容，默认无扩展）。

## 交付

1. **扩展源码** `webchat/pi_extensions/`（TS，pi 直接加载）：
   - `permission_gate.ts`：
     - `pi.on("tool_call", ...)` 拦截：
       - bash 危险命令：`rm -rf /`、`rm -rf ~`、`sudo`、`mkfs`、fork bomb、`curl|sh`/`wget|sh`、
         写 `/etc/`、`chmod 777 /` 等 → `{block:true, reason}`（写法参考 examples/extensions/permission-gate.ts）
       - write/edit 路径保护：拒绝写 `.env`、`*.pem`、`id_rsa*`、疑似密钥文件；
         解析绝对路径后必须位于当前 cwd（workspace）内，否则 block
     - env `XH_PI_PERMISSION_GATE=off` 可关闭（默认 on）
   - `audit_bridge.ts`：
     - 订阅 `tool_call`（记录是否将被 block 之前? 至少在 tool_result 与 block 时记）、
       `tool_result`、`agent_end` → 追加 JSONL 到 `process.env.XH_PI_EVENT_LOG`
       （每行 {ts, type, tool, input_summary(≤200字), blocked?, reason?}；绝不写完整
       密钥/大输出；写失败静默不阻断）
   - `xinghuan_tools.ts`（本地 runtime 用；容器内不可用见上）：
     - `pi.registerTool` 注册（用 typebox schema）：
       - `xh_vault_search(query, limit?)` → `scripts/xh-vault search <q> --limit N`
       - `xh_vault_read(path, heading?)` → `scripts/xh-vault read ...`
       - `xh_kb_search(query, kb?, k?)` → `scripts/xh-kb search ...`
       - `xh_kb_doc(title)` → `scripts/xh-kb doc ...`
       - `xh_time(op, arg?)` → `scripts/xh-time ...`
     - 用 node child_process 调脚本（repo root 来自 env `XH_REPO_ROOT`，缺省按扩展路径推导）；
       输出截断 ≤8KB；错误文本返回；不抛异常
2. **Python 接线**（webchat/pi_agent.py + webchat/pi_extensions.py 新模块）：
   - `PiAgentConfig` 增加 `extensions: tuple[str, ...] = ()` 与 `extra_env: tuple[tuple[str,str], ...] = ()`；
     `build_argv` 在 `--no-extensions` 后逐个 `-e <path>`（路径不存在则跳过）
   - `PiAgentConfig.start()`：`env.update(dict(self.config.extra_env))`（本地与容器 `-e` 都生效）
   - `_default_client_factory`：
     - 本地：extensions = repo `webchat/pi_extensions/*.ts` 全部；extra_env 设
       `XH_REPO_ROOT=<repo>`、`XH_PI_EVENT_LOG=<session_dir>/pi_events.jsonl`、`XH_PI_PERMISSION_GATE=on`
     - 容器：把 `permission_gate.ts` + `audit_bridge.ts` 同步进容器
       `/workspace/pi-agent/extensions/`（用 runtime.exec + base64 写文件，幂等），
       extensions 指向容器内路径；`XH_PI_EVENT_LOG=/workspace/pi-agent/pi_events.jsonl`；
       **不含 xinghuan_tools.ts**（repo 不在容器内）
   - 工具白名单：`webchat/config.py` `pi_agent_tools` 默认值追加扩展工具名
     （如 `xh_vault_search,xh_vault_read,xh_kb_search,xh_kb_doc,xh_time`），
     并提供 env `WEBCHAT_PI_AGENT_TOOLS` 覆盖（已存在）
   - `webchat/config.py` 新增 `pi_agent_extensions` 设置（默认 "1" 开；env
     `WEBCHAT_PI_EXTENSIONS`）→ 关掉时 factory 不传 -e（回退现状）
   - **审计入库**：pi 运行结束后读取 event log（本地直接读文件；容器用 runtime.exec cat），
     按 offset 增量解析（记录上次读完位置，防重复），把每条写成 `audit_events`
     （event_type="pi_tool"，action=tool，metadata 含 blocked/reason/input_summary），
     失败静默不影响回答
3. **测试**（不依赖真实 pi/LLM）：
   - `build_argv`：有 extensions 时含 `-e <path>` 且保留 `--no-extensions`；无扩展时行为不变
   - 容器同步：用 fake runtime 断言调用与落地内容
   - event log 解析 + audit 写入（SQLite 临时库）：offset 去重、blocked 记录
   - 权限规则可测性：把规则抽成可导出的数据/函数，或对 TS 用 node 跑最小断言
     （环境有 node v22；若不可行，用 Python 断言文件包含关键规则即可，但须在交付说明里说明验证方式）
   - 既有 pi 相关测试全部不回退（test_pi_agent / test_pi_agent_routing / ...）
4. **交付说明**：live 验证步骤与结果（真实 pi 会话里发一个危险 bash 被 block、
   xh_kb_search 命中、audit_events 出现 pi_tool 行）、容器内落地路径、已知限制

## 边界

- 不动 kb 检索/流式/路由/auto-compact；不动 selfiter 逻辑（只保证兼容）
- 不做自动发现（保持 `--no-extensions` 仅显式 -e）；不引入 npm 依赖（只用 pi 注入包）
- 不把密钥写进 event log / audit metadata
- 修改 webchat/pi_agent.py、webchat/config.py、新 webchat/pi_extensions.py、新 webchat/pi_extensions/*.ts、
  你的测试；不改 kb/*、webchat/knowledge.py、memory*、agent.py 路由逻辑（如必须动 agent.py 仅限 pi run 后读 event log 的接线）

## 验收

1. 本地 runtime 实测：pi 收到 `-e .../permission_gate.ts -e .../audit_bridge.ts -e .../xinghuan_tools.ts`；
   发起 `rm -rf /` 类命令被拦截并返回 reason；`xh_kb_search` 工具可被调用并返回结果
2. 容器 runtime 实测：扩展文件出现在 `/workspace/pi-agent/extensions/`；permission_gate 生效；
   audit event log 被读回并写入 audit_events
3. audit 去重：重复读取不重复写；event log 含 blocked 事件
4. 既有 pi 测试 + 全套测试绿（WEBCHAT_KB_CONFIG+KB_CONFIG 指向 webchat/kb.config.test.json）+ secret scan 0
5. 交付说明完整

## 环境提示

- 生产 PG DSN：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）；容器名可 `docker ps` 查（xh-pi-*）
- 生产服务经 launchctl plist 重启；本地测试不要把 DSN export 进测试进程（会污染 sqlite 测试）
- 全套测试 ~20-30 分钟（嵌套 selfiter 门控 2400s）
