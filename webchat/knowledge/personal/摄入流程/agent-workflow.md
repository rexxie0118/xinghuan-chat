# 🤖 通用 Agent 摄入协议

任何 AI Agent（Qoder、ChatGPT、Claude、Gemini、Coze 等）读取 `schema.yaml` 后，按本协议执行即可将新内容标准化摄入知识库。

**`schema.yaml` 是唯一事实来源**——模块路由、标签枚举、命名规则、校验逻辑全部定义在其中。

## 前置条件

Agent 需要能够：
1. 读取 `schema.yaml`（获取路由表、标签枚举、命名规则）
2. 读写知识库目录下的文件
3. （可选）运行 `python3 ingest_validator.py` 做本地校验

## 六步摄入管道

### Step 1：路由分类

读取原始内容，对照 `schema.yaml → modules[]` 的 `keywords` 判断归属模块。

- 命中多个模块 → 取第一个
- 无命中 → 默认 `07-个人笔记`
- 不确定 → 询问用户

输出：`module_id`（如 `"03"`）

### Step 2：知识提取 + 生成 frontmatter

**知识提取**（按 `schema.yaml → knowledge_extraction` 执行）：

从原始内容中提炼：
- 一句话定义（1-2 句说清「这是什么」）
- 核心要点（3-8 条，每条独立成句）
- 关键概念（术语: 一句话解释）
- 案例（1-3 个，无则省略）
- 关联页面（预测双链 `[[]]`，未知留空）
- 待深入方向（1-3 条，可选）

**Frontmatter 生成**：

```yaml
---
title: "简短标题（≤40字）"
date: YYYY-MM-DD
tags:
  - 类型/概念      # 从 tag_system 枚举取值
  - 领域/基础
来源: "文章"       # 可选：文章/书籍/课程/官方文档/自研/问答/论文
复杂度: "入门"     # 可选：入门/进阶/高级
aliases:           # 可选：别名列表
  - "别名1"
---
```

**标签必须严格使用 `schema.yaml → tag_system` 中的枚举值**，不得自创。

### Step 3：校验

（可选）运行本地校验：

```bash
python3 摄入流程/ingest_validator.py 摄入流程/schema.yaml <目标文件.md> --check-naming
```

校验通过才继续。失败则根据错误修正后重试。

### Step 4：命名写入

按 `schema.yaml → naming` 规则生成文件名：

- 格式：`{模块内序号:02d}-{title}.md`
- 序号 = 该模块目录下已有文件的最大序号 + 1
- 标题部分 ≤ 40 字，去除非法字符 `\/:*?"<>|`

将 frontmatter + 知识提取组装的正文写入文件。正文模板：

```markdown
# {title}

> [!info] 一句话定义
> {定义}

## 核心要点
- {要点1}
- {要点2}

## 关键概念
- **{术语1}**：{解释}
- **{术语2}**：{解释}

## 案例
- {案例1}

## 关联
- [[{页面1}]]

## 待深入
- [ ] {方向1}
```

### Step 5：登记 index

在对应模块的 `index.md` 追加一行：

```markdown
- [x] [[{filename}|{title}]] — {一句话说明}
```

### Step 6：归档日志

在知识库根目录的 `归档日志.md` 表格追加一行：

```
| {date} | {来源内容摘要} | {module}/{filename} | {一句话说明} |
```

## Agent 接入示例

### Qoder（本工具）

直接在对话中给出内容，Qoder 读取 schema.yaml 后自动执行六步。示例提示词：

```
请阅读 摄入流程/schema.yaml 和 摄入流程/agent-workflow.md，
按摄入协议处理以下内容：
<粘贴链接或文本>
```

### ChatGPT / Claude

将 `schema.yaml` 和 `agent-workflow.md` 的内容粘贴到对话开头作为系统指令，然后给出待摄入内容。

### Coze / Dify / 其他 Agent 平台

将 `schema.yaml` 内容注入 Agent 的系统提示词，让 Agent 按六步管道执行。文件写入步骤通过平台的文件系统插件完成。

## 与手动路径的关系

- 全自动：Step 1-4（分类 → 提取 → 校验 → 写入）
- 需读模块 index：Step 5-6（登记 + 归档日志）
- 两端共享 `schema.yaml` 作为唯一事实来源
