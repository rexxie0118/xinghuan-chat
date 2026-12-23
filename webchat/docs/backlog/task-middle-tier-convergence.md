# 任务：中层引擎收敛——xh-web CLI 化 + 工具循环退役

> 背景：审计确认工具循环（MCP function calling）的独占价值为零（生产连接器仅 1 个 demo 品，
> 且功能与原生 web.weather 重复）。escalation 模式下中层全走 mini，工具循环出场率趋近零。
> 本任务收敛中层：**mini 成为唯一的中层引擎**，AgentRunner 保留 RAG 直答 + mini 分派 + pi 升级。

## ① xh-web CLI 化

1. 新文件 `webchat/webcli.py`：`python -m webchat.webcli <cmd> [args]`——
   - `weather <城市>`：复用 websearch/weather 的 Open-Meteo 两跳逻辑，输出中文摘要文本
   - `search <query> [--limit N]`：搜索（provider 缺 key → 明确输出"未配置搜索源"并退出码 2）
   - `fetch <url>`：抓取正文（复用 fetch_page，私网地址拒绝逻辑保留）
   - 输出纯文本（mini 直接读 stdout）；退出码语义：0 成功 / 2 用法或配额错误
2. 可执行包装：`scripts/xh-web`（bash，exec 绝对路径 venv python -m webchat.webcli）。
3. 复用现有服务实现（websearch.py 的函数），不重写逻辑。

## ② mini 白名单 + 纪律提示词

- mini 系统提示词的工具白名单更新：
  `bash / 文件操作 / scripts/xh-web weather|search|fetch / curl(公开 API)`
- 提示词注明：xh-web 输出为纯文本可直接引用；search 未配置源时不要重试。

## ③ 工具循环退役

1. agent.py 分派链移除 `_run_tool_loop` 分支：mini 失败/不可用 → 升级 pi → RAG 直答兜底
   （不再有 MCP 中间层）。
2. `_run_tool_loop` 方法本体与工具循环专属测试**归档**：移入
   `webchat/_archived/tool_loop.py` + 测试标记 skip（保留 git 历史可考，不删除）。
3. tools 注册表保留（未来 pi MCP 启用可复用；仅分派链不再调用）。

## ④ demo_weather 连接器清理

- 删除生产 PG connectors 表的 demo_weather 行（app 角色有 DELETE 权限；
  在交付说明中给出 owner 侧的清理 SQL 以便幂等重放）。
- connectors 模块与 API 保留（未来企业连接器入口）。

## 边界

- 不动 pi_agent.py / user_memory.py / memory_curator.py / user_profile.py / 三层记忆。
- websearch.py 仅允许"导出可复用函数"级别的最小改动（逻辑不变）。
- 前端/接口不变（用户无感知；Chat/Agent 按钮语义不变）。

## 验收

1. xh-web 三命令手工可跑（weather 真实数据 / search 未配 key 明确报错 / fetch 正常）
2. mini 白名单纪律更新（提示词含 xh-web）；工具循环分派移除后：
   mini 失败 → 升级 pi（或 pi 不可用 → RAG 兜底）链路测试全绿
3. 全套测试绿（工具循环测试已迁移/跳过）+ secret scan 0
4. demo_weather 行已删（SQL 在交付说明中）
