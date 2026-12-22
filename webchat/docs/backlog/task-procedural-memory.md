# 任务：程序性记忆（Procedural Memory）——执行经验沉淀为可复用技能

> 灵感：Codex/Claude Code/Hermes 的技能机制 + Sleep-time Reflection。
> 旗舰价值：selfiter 自主跑学到的操作经验（门禁怎么跑、PG 迁移的坑、容器验证清单）
> 目前散落在轨迹里、每次从零开始；沉淀为受审查的技能后，自主迭代变成复利积累。
> 依赖：无硬依赖（可与记忆三层并行）；建议星环 `--backend pi` 自主跑。

## 目标

1. **Reflection 提炼**：自主跑（selfiter run）成功结束后，Curator 式异步反思：
   从轨迹提炼"经过实际验证、可稳定复用"的操作经验 → 候选技能草稿（status=draft）。
   提炼提示词要求：适用环境、前置条件、操作步骤、验证方式、成功判据（五要素齐全）。
2. **SKILL.md 规范**：草稿按 Agent Skills 规范组织（SKILL.md + 可选脚本/参考资源），
   存 `webchat/skills/generated/<skill-name>/`。
3. **双轨管理**：
   - **Git**：审查后的技能文件与版本历史（人工审 diff 后合入——与代码同级治理）；
   - **SQLite**：`skills_registry` 表（name, git_version, enabled, scope, authorized_by）——
     **生效版本以 SQLite 为准，Git 文件变更不直接改变运行时使用的版本**。
4. **渐进披露加载**：pi 启动时按 skills_registry 注入已启用技能的名称与摘要
   （SKILL.md 正文按需加载——与 pi 的 skills 机制对齐；容器模式经挂载只读注入）。
5. **安全**：技能文件入库前 secret 扫描；私人记忆/敏感信息不得进入技能；
   未审查（draft）技能不加载；容器模式技能目录只读。

## 边界

- 第一版只服务 selfiter 自主跑（chat 对话不加载生成技能）。
- 不做技能市场/跨租户共享（Phase B+）。

## 验收

- 提炼：给定一段成功的自主跑轨迹，Reflection 产出五要素齐全的 SKILL.md 草稿（≥1 端到端）
- 版本：Git 文件被改动后，运行时仍用 SQLite 登记版本（≥2 用例）
- 加载：pi 会话能看到已启用技能摘要，draft/未授权不加载（≥2 用例）
- 安全：含密钥的草稿被扫描拦截（≥1 用例）；全套测试绿 + secret scan 0
