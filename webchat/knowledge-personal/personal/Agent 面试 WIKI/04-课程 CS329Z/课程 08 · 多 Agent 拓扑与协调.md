---
title: "课程 08 · 多 Agent 拓扑与协调"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/学习
来源: "Stanford CS329Z 中文教程"
复杂度: 进阶
aliases:
  - 08 · 多 Agent 拓扑与协调
---

# 课程 08 · 多 Agent 拓扑与协调

> [!info] 一句话
> 先有强单 Agent 基线，再按需引入多 Agent；通信不等于协调，这两件事分开设计。

## 核心要点

- 复杂度光谱：单模型 → 固定 workflow → 单 Agent → 多 Agent，每上一档都要有对照数据
- 四种拓扑：独立聚合（并行）、中心化编排（主管）、去中心化蜂群、混合；DyLAN 用动态团队选择决定谁来干
- 通信 vs 协调：通信管「信息怎么交换」，协调管「依赖怎么排」——多数多 Agent 翻车是协调没设计，而不是通信不够快
- Handoff（把控制权交出去）与 Agent-as-Tool（把对方当工具调用）是两种不同的权力结构，选错会导致循环推诿
- Task Ledger（Magentic-One）：显式账本记目标、计划、谁在做什么，避免重复劳动
- MAST 把失败归成三类：规格与设计、任务协调、验证与终止——正好对应「拆得对不对、排得好不好、停得准不准」

## 与题库的关系

- [[03-多 Agent]]：拆分理由与汇总
- [[10-LangGraph]]：图式协调
- [[Loop 与 Graph]]：协调与回边

## 关键术语

- [[多 Agent]]
- [[Graph]]
- [[路由]]

## 出处

- 原文：[08-多Agent系统.md](https://github.com/wanghao-SunSky/cs329z-chinese/blob/main/08-多Agent系统.md)
- 在线教程：[CS329Z 中文教程](https://cs329z-course-review-20261029.wanghao162263.chatgpt.site)
- 仓库：[wanghao-SunSky/cs329z-chinese](https://github.com/wanghao-SunSky/cs329z-chinese)
