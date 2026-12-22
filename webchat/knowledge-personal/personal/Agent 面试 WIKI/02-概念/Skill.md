---
title: "Skill"
date: 2026-11-09
tags:
  - 类型/技术
  - 领域/工程
  - 场景/构建
来源: "汇总自 Agent 高频面试题解"
复杂度: 进阶
aliases:
  - 技能
  - SOP
粒度: 概念
---

# Skill

> [!info] 一句话
> 按需加载的说明书：把一类任务的做法、规则、判断和脚本打包，用到才读。

## 核心要点

- 组成：SKILL.md + references/ + assets/ + scripts/
- 三级渐进加载：目录（50–100 token）→ 正文（≤500 行）→ 资源与脚本
- 正文追加在对话历史后部，绝不改写系统提示词；用完不中途卸载（会打碎[[前缀缓存|前缀缓存（prefix caching）]]）
- description 写功能、触发词与互斥边界，核心信息顶格
- 重型流程用 context: fork 派给子 Agent

## 常见误区

- 把 Skill 当换个地方存的长提示词
- 以为用完下一轮就删

## 出现于

- [[07-Skill、MCP 与 Function Calling 的边界]]
- [[08-Skill 设计]]
- [[24-工具选择]]

## 相关概念

- [[工具调用]]
- [[上下文工程]]
- [[MCP]]
