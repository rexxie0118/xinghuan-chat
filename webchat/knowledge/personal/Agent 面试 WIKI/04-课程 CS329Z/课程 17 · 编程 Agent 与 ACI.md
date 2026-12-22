---
title: "课程 17 · 编程 Agent 与 ACI"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/学习
来源: "Stanford CS329Z 中文教程"
复杂度: 进阶
aliases:
  - 17 · 编程 Agent 与 ACI
---

# 课程 17 · 编程 Agent 与 ACI

> [!info] 一句话
> 编程 Agent 的胜负手不在模型，而在「Agent-计算机接口」的设计：工具粒度、编辑格式、状态持久性。

## 核心要点

- 端到端循环：读需求/Issue → 探索代码库定位 → 编辑修改 → 跑测试验证，四段都可能失败
- ACI（Agent-Computer Interface）：把「人和代码库的交互」翻译成 agent 能用的接口，包括工具粒度、文件编辑格式、终端状态、上下文压缩与跨会话交接
- 三种脚手架对比：SWE-agent（研究向、编辑格式讲究）、Claude Code（产品向、权限与压缩成熟）、OpenHands（平台向、可扩展）
- 每个脚手架决策都是架构决策：编辑用 diff 还是整文件重写、终端是否持久、失败后是否保留工作区
- SWE-bench 四元组：仓库快照、issue、测试补丁、判定——和评测四元组同构
- 能力上限由模型给，交付下限由脚手架决定：同一模型换脚手架，分数差可达十几分

## 与题库的关系

- [[02-AI Coding]]：工具与把关
- [[25-AI 代码质量]]：五层闸门
- [[Harness 实证]]：脚手架差 18 分
- [[09-Harness]]：六个部件

## 关键术语

- [[Harness]]
- [[工作树]]
- [[钩子]]

## 出处

- 原文：[17-编程与软件Agent.md](https://github.com/wanghao-SunSky/cs329z-chinese/blob/main/17-编程与软件Agent.md)
- 在线教程：[CS329Z 中文教程](https://cs329z-course-review-20261029.wanghao162263.chatgpt.site)
- 仓库：[wanghao-SunSky/cs329z-chinese](https://github.com/wanghao-SunSky/cs329z-chinese)
