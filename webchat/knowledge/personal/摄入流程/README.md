# 📥 LLM WIKI 摄入流程

把「新内容」系统化进入 LLM WIKI 的管道。核心规范在 **schema.yaml**（机器可读），任何 AI Agent 按 **agent-workflow.md** 执行即可，本地校验用 **ingest_validator.py**。

## 七步管道

```
原始内容 → ①路由分类 → ②知识提取 → ③生成frontmatter → ④校验 → ⑤命名写入 → ⑥登记index → ⑦归档日志
```

| 步骤 | 做什么 | 谁做 |
| --- | --- | --- |
| ① 路由分类 | 判断进哪个模块（01 基础知识 / 02 模型中心 / …） | Agent 按 keywords 匹配 |
| ② 知识提取 | 从原始内容提炼定义、要点、概念、案例、关联 | Agent |
| ③ 生成 frontmatter | 按 tag_system 枚举打标签 | Agent |
| ④ 校验 | 必填字段 / 标签枚举 / 命名合规 | `ingest_validator.py` |
| ⑤ 命名写入 | `{序号}-{主题}.md` 写入模块目录 | Agent |
| ⑥ 登记 index | 模块 index.md 追加条目 | Agent |
| ⑦ 归档日志 | 归档日志.md 追加一行 | Agent |

## 使用方式

直接对任何 AI Agent 说「把这篇内容收进 LLM WIKI」，Agent 读取 `schema.yaml` + `agent-workflow.md` 后自动执行全部步骤。

日常问答命中知识性问题时同样触发：Agent 按 schema 判断模块、提取知识、校验、写入、登记、归档。

各 Agent 平台接入方式见 `agent-workflow.md` 的「Agent 接入示例」。

## schema.yaml 关键设计
- **modules**：9 个模块的路由表，`keywords` 命中即路由，无命中默认 07-个人笔记
- **frontmatter.fields**：字段定义（必填 title/date/tags，可选 来源/复杂度/aliases）
- **tag_system**：标签枚举（类型/领域/场景），Agent 打标只能从这里取值，保证 Dataview 聚合干净
- **knowledge_extraction**：知识提取规则（定义 → 要点 → 概念 → 案例 → 关联 → 待深入）
- **validation**：校验规则（不合规不写入，提示修正）
- **naming**：`{seq:02d}-{title}.md`，模块内序号递增

## 文件
- `schema.yaml` — 摄入规范（唯一事实来源）
- `agent-workflow.md` — 通用 Agent 摄入协议（任何 AI Agent 均可执行）
- `ingest_validator.py` — 本地校验脚本
