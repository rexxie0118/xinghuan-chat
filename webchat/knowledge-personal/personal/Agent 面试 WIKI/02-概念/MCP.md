---
title: "MCP"
date: 2026-11-09
tags:
  - 类型/技术
  - 领域/工具
  - 场景/构建
来源: "汇总自 Agent 高频面试题解"
复杂度: 入门
aliases:
  - Model Context Protocol
粒度: 概念
---

# MCP

> [!info] 一句话
> 把工具与数据源统一接进模型的协议，解决 M×N 的适配爆炸——像 USB-C。

## 核心要点

- JSON-RPC 2.0；传输两种：stdio（本地）与 Streamable HTTP（远程）
- 三层角色：Host、Client、Server；initialize 协商能力
- 四类原语：tools、resources、prompts、sampling
- 它管接入与发现，最终仍以 function calling 形式触发
- 代价：工具定义占上下文，接多了会挤爆窗口

## 常见误区

- 把 MCP 当成 function calling 的替代品
- 只讲好处不讲工具膨胀

## 出现于

- [[07-Skill、MCP 与 Function Calling 的边界]]
- [[18-MCP]]
- [[27-Function Calling]]

## 相关概念

- [[工具调用]]
- [[Skill]]
