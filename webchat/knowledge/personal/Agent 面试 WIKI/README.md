# Agent 面试 WIKI · 结构说明

由单文件长文档（6 万字）拆分而成的双向链接知识库，遵循 LLM WIKI 的摄入规范：模块化目录、index 作 MOC、frontmatter 标签枚举、原子笔记。

```
Agent 面试 WIKI/
├── 欢迎.md                  # 入口
├── README.md                # 本文件
├── 00-导航/
│   ├── 导航首页.md           # 三层地图 + 四个入口
│   └── 速查表.md             # 症状对照 + Top 15
├── 01-面试题/                # 29 题 + index
├── 02-概念/                  # 18 个概念 + index
├── 03-专题/                  # 3 个长专题 + index
├── 04-课程 CS329Z/           # 课程增量 11 篇 + 19 讲地图
└── 10-维度索引/              # dataview 聚合
```

## 拆分原则

1. **一题一页**：29 题各自成篇，标题带题号，便于按频次顺序阅读
2. **概念独立**：术语定义抽到 `02-概念/`，题目页只留链接，避免同一解释抄十遍
3. **双向链接**：题目页有「关联 · 概念」，概念页有「出现于」；Obsidian Backlinks 补另一半
4. **专题不拆**：三个补充专题本身是一篇完整论述，拆开就散了
5. **MOC 在上**：每个模块一个 index，导航页只放地图与入口
6. **概念与术语同库**：`02-概念/` 里放两种粒度——概念（一整块能力）与术语（一个具体的词），术语页带英文别名，正文首次出现时自动挂链

## 标签体系

沿用 vault 的 `schema.yaml` 枚举：

- `类型/`：概念、技术、工具、案例、路线
- `领域/`：基础、模型、应用、工程、评测、资源
- `场景/`：学习、问答、构建

题目笔记额外带 `作者数`、`场次` 两个字段，供 dataview 聚合排序。

## 课程

`04-课程 CS329Z/` 收的是斯坦福 CS329Z 中文教程里题库没覆盖的部分（评测工程、数据、系统优化、主动式 Agent 等），不是课程全文搬运。

## 来源

- 码良（@cxjwin）《Agent 高频面试题单》与 15 篇逐题详解
- [cs329z-chinese](https://github.com/wanghao-SunSky/cs329z-chinese)：Stanford CS329Z 中文教程（19 讲）
- @0xWhitemon《Harness, Loop, Graph》《The Three-Agent Harness》
- astaxie《Agent 下半场：为什么 Harness 比模型更值钱》
- Hanako（@hanakoxbt）《Loops and Graphs》
- Ethan 恩宇（@UPing123zzz）《Production-Ready RAG Architecture》
