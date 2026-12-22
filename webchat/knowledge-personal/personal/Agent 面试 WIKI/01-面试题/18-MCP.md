---
title: "18 MCP"
date: 2026-11-09
tags:
  - 类型/技术
  - 领域/应用
  - 场景/问答
来源: "@cxjwin Agent 高频面试题单 + 逐题详解"
复杂度: 进阶
aliases:
  - 第 18 题
作者数: 25
场次: 26
---

# 18 MCP 是什么、底层走什么协议

> [!info] 频次
> 25 位作者 / 26 场（题单口径）｜一面 21 场


## 这道题真正在考什么
考的是**分层**：MCP 解决「接入与发现」，不解决「模型怎么调用」。答成名词解释（「MCP 是个协议」）就废了。

## 一句话看懂

MCP 就是 **USB-C 标准**：以前每个外设一种接口（每家自己写适配），现在统一成一个口。它管的是「怎么接上、怎么发现有哪些设备」，不管「按哪个键」，后者是 Function Calling。

## 术语速查

| 词 | 大白话 |
|---|---|
| JSON-RPC 2.0 | 一种简单的远程调用格式：发 `{方法名, 参数}`，回 `{结果}` 或 `{错误}` |
| stdio | 本地模式：客户端把你的程序当子进程拉起来，用标准输入输出对话 |
| Streamable HTTP | 远程模式：走网络，一个端点也能流式传 |
| Host / Client / Server | 宿主应用 / 每条连接一个的协议代理 / 提供能力的那一端 |
| tools / resources / prompts | 能干的事 / 能读的数据 / 能复用的模板 |
| sampling | 反向请求：server 让客户端那边帮忙调一次模型 |

```mermaid
flowchart LR
  H[Host 宿主应用<br/>IDE/客户端] --> C1[Client 连接1]
  H --> C2[Client 连接2]
  C1 -- stdio --> S1[Server 本地工具]
  C2 -- Streamable HTTP --> S2[Server 远程服务]
  S1 --> T[(数据库/文件)]
  S2 --> T2[(SaaS API)]
  H --> L[LLM]
  L -.tools/call.-> H
```

## 核心机制

- **要解决的问题**：M 个客户端 × N 个工具源的适配爆炸，标准化后变成 M+N；同时把「能力怎么描述、怎么发现、怎么鉴权、怎么传结果」从各家私有实现里抽出来。
- **协议层**：JSON-RPC 2.0。请求有 `id`、`method`、`params`，响应要么 `result` 要么 `error`；通知没有 `id`、不需要响应。
- **两种传输**：`stdio`（客户端拉起子进程，走标准输入输出，本地、低延迟、天然隔离）与 `Streamable HTTP`（远程，单端点支持流式，2025-03 版规范取代了早期的 HTTP+SSE 双端点方案）。
- **三层角色**：Host（宿主应用，如 IDE、桌面客户端）— Client（每个 server 一条会话连接，负责协议细节）— Server（提供能力的一端）。
- **握手**：`initialize` 协商 `protocolVersion`、`capabilities`、`clientInfo`，随后发 `initialized` 通知；能力双向声明，server 可声明是否支持 `sampling`。
- **四类原语**：tools（可执行动作，有副作用）、resources（可读取的数据，按 URI 定位）、prompts（可复用模板）、sampling（server 反向请求模型生成）。
- **调用返回**：`tools/call` 的结果是 content blocks 数组（文本、图片、资源引用等）加 `isError` 标记；失败要显式标错，而不是塞一段「出错了」的文本让模型猜。
- **完整链路**：建连 → `tools/list` → 转成模型的 tools schema → 模型输出调用 → Client 代理执行 → 结果按 call_id 回填 → 模型继续。

## 关键取舍与数字

- 收益在**复用**：一个 server 写一次，多客户端可用；代价是多一层协议与进程
- 工具定义占上下文：一个中等 server 有 10–30 个工具，接十几个 server 就会显著挤压窗口（见第 07、24 题）
- 远程 server 要处理鉴权（OAuth 2.1 + PKCE）、超时、重连、限流，这些在 stdio 下几乎不用管

## 面试官会怎么追问

- 问：MCP 和 Function Calling 什么关系？→ MCP 是接入/发现层，最终仍以 function calling 的形式触发，不是替代
- 问：MCP 和直接调 API 有什么区别？→ 直接调是硬编码集成；MCP 把「能力描述 + 调用协议 + 发现机制」标准化，任意兼容客户端可复用
- 问：stdio 和 Streamable HTTP 怎么选？→ 本地工具、要低延迟与隔离用 stdio；跨机器、多客户端共享用 HTTP
- 问：怎么保证安全？→ 不可信 server 等同外部代码；[[最小权限|最小权限（least privilege）]]、结果当数据不当指令、凭证隔离（见第 20 题）
- 问：一个 server 挂了一堆工具怎么办？→ 按域拆 server，或延迟加载 + 工具搜索（见第 24 题）

## 两分钟答法

1. 定位：M 个客户端 × N 个工具源的标准化接入层
2. 协议与传输：JSON-RPC 2.0，stdio / Streamable HTTP
3. 三层角色与握手：Host-Client-Server，能力协商
4. 原语：tools / resources / prompts / sampling
5. 全链路走一遍
6. 边界：与 FC、与直接调 API 的区别，以及它的代价

## 高频失分

- 只答「JSON-RPC 协议」，讲不出解决什么问题
- 把 MCP 当成 function calling 的替代品
- 不知道 stdio 与 HTTP 的适用差异
- 讲不出 Host / Client / Server 的分工
- 只讲好处，不讲工具膨胀与安全风险
- 不知道 `tools/call` 要显式标错

## 出处

- 题单：[Agent 高频面试题单（8.18–10.18）](https://x.com/cxjwin/status/2111644503341953409)

## 关联

### 概念

- [[MCP]]
- [[工具调用]]

### 相邻

- 上一题：[[17-意图识别与路由]]
- 下一题：[[19-幻觉]]
- 题库索引：[[Agent 面试 WIKI/01-面试题/index|面试题索引]]
- 概念地图：[[Agent 面试 WIKI/00-导航/导航首页|导航首页]]
