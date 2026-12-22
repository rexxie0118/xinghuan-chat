---
title: "课程 02 · LLM 构建者视角"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/学习
来源: "Stanford CS329Z 中文教程"
复杂度: 进阶
aliases:
  - 02 · LLM 构建者视角
---

# 课程 02 · LLM 构建者视角

> [!info] 一句话
> 把模型当被调用的组件而不是黑盒：解码参数、注意力结构、推理瓶颈，决定了 Agent 的稳定性与成本。

## 核心要点

- 三层视角：模型工程（架构/算子/预训练）、推理工程（显存/批处理/缓存）、应用工程（提示/工具/编排）——面试问「为什么慢」，答案常在第二层
- 解码：greedy 稳定但呆板，top-k / top-p / temperature 引入多样性，同时引入 Agent 的不确定性；同一任务跑两次结果不同，根因常在这里
- 注意力：标准全注意力是 O(n²)；线性注意力把它压成可累积的状态，混合注意力在两者间取舍——这就是「长上下文为什么贵」的底层原因
- 训练四段：预训练 → 中期训练 → 指令微调 → 偏好对齐（RLHF/RLVR），Agent 训练是在轨迹上再做 SFT/RL
- 推理受 Roofline 约束：prefill 偏算力、decode 偏显存带宽，所以前缀缓存省的是 prefill，生成的 token 一个都省不掉
- 结构化输出是「模型与宿主程序之间的共享契约」，不只是格式要求

## 与题库的关系

- [[12-Token 成本]]：缓存与单价的底层解释
- [[26-System Prompt]]：契约与约束的分层
- [[22-结构化输出]]：Schema 作为契约
- [[05-上下文压缩]]：窗口里到底放了什么

## 关键术语

- [[前缀缓存]]
- [[结构化输出]]
- [[上下文工程]]

## 出处

- 原文：[02-面向构建者的大语言模型.md](https://github.com/wanghao-SunSky/cs329z-chinese/blob/main/02-面向构建者的大语言模型.md)
- 在线教程：[CS329Z 中文教程](https://cs329z-course-review-20261029.wanghao162263.chatgpt.site)
- 仓库：[wanghao-SunSky/cs329z-chinese](https://github.com/wanghao-SunSky/cs329z-chinese)
