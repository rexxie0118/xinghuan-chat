---
title: "课程 10 · 评测工程：Terminal-Bench 与 Harbor"
date: 2026-11-10
tags:
  - 类型/技术
  - 领域/工程
  - 场景/学习
来源: "Stanford CS329Z 中文教程"
复杂度: 进阶
aliases:
  - 10 · 评测工程：Terminal-Bench 与 Harbor
---

# 课程 10 · 评测工程：Terminal-Bench 与 Harbor

> [!info] 一句话
> 规格即评测：把「做完了」写成可执行的断言，评测才不是感觉。

## 核心要点

- 范式转移：从「演绎式编程」到「归纳式开发」——先写规格与验证器，再让 agent 去满足它
- 终端是通用接口：任何能用命令完成的任务都能被统一评测，不必为每个 GUI 写脆弱的点击脚本
- Terminal-Bench 是任务集，Harbor 是驱动它的评测基础设施；两者分工类似「题库」与「考场」
- 任务五元组：环境镜像、指令、初始状态、验证器、参考解；缺一项就会出现不可复现的评测
- 铁律：指令与验证器断言必须一一对齐。验证器查了指令没说的隐含条件，就是假阴性；指令要求了验证器没查的，就是放水
- 隔离：测试脚本与答案不能出现在 agent 的容器里，否则它会 find/cat 出答案，甚至改测试
- 基准要像软件一样做 CI：持续收集抖动样本、发现被新模型「意外合法解」暴露的假阴性、防奖励黑客

## 与题库的关系

- [[04-Agent 评测]]：评测集与指标
- [[13-bad case 定位]]：失败归因
- [[Loop 与 Graph|补充 · Loop 与 Graph]]：门禁按影响半径开

## 关键术语

- [[评测]]
- [[检测下限]]
- [[消融]]

## 出处

- 原文：[10-Terminal-Bench与评测工程.md](https://github.com/wanghao-SunSky/cs329z-chinese/blob/main/10-Terminal-Bench与评测工程.md)
- 在线教程：[CS329Z 中文教程](https://cs329z-course-review-20261029.wanghao162263.chatgpt.site)
- 仓库：[wanghao-SunSky/cs329z-chinese](https://github.com/wanghao-SunSky/cs329z-chinese)
