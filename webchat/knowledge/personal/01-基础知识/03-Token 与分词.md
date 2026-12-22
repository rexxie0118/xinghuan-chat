---
title: Token 与分词
date: 2026-09-23
tags:
  - 类型/概念
  - 领域/基础
来源: Karpathy
---

# Token 与分词

模型不认识"字"或"词"，只认识 **token**——把文本切成的小片段。分词器（Tokenizer）负责文本 ↔ token 序列的双向转换，是 LLM 流水线的第一站，也是 nanochat 等训练框架的正式起点。

## 为什么不直接按字符或按词切

- **按字符**：序列太长，注意力开销大，模型很难学到词级规律。
- **按词**：词表爆炸（英语几十万词、中文组合近乎无限），未登录词没法处理。
- **按子词（BPE）**：折中方案——高频词整体保留，低频词拆成更小的片段。这是当前主流。

## BPE（Byte Pair Encoding）直觉

从字节级开始，反复**把语料中最常出现的相邻片段对合并**成一个新 token，直到达到目标词表大小。所以：

- "the" 之类高频词 → 1 个 token
- 生僻英文单词 → 拆成 2~4 个 token
- 中文常用字 → 通常 1 个 token；不常用字 → 按字节拆开

## 为什么要关注它

1. **上下文窗口按 token 计**：同一个窗口，token 利用率不同，能塞的实质内容差很多。
2. **成本按 token 计**：API 计费、训练成本估算都依赖 token 数。
3. **很多"模型很蠢"的案例其实是分词问题**：数字运算、倒序拼写、绳子上挂珠子这类任务，模型看到的 token 表示天生就别扭。
4. **训练流程的第一步**：nanochat 中 tokenizer 训练与评估是独立阶段，词表大小直接影响后续一切开销。

## 动手实验

Karpathy 推荐过在线工具 [tiktokenizer](https://tiktokenizer.verifier.qoder.ai/)——输入任意文本，直观看到它如何被切碎。`micrograd → makemore → minGPT → nanoGPT` 这条实践路线里，分词是较早被攻克的环节。

## 延伸阅读

- [[01-什么是大语言模型]]
- [[04-注意力机制]]（序列长度如何影响计算量）
- [[01-复现 GPT-2 实战]]（训练自己的 tokenizer）

## 参考来源

- Sennrich et al., *Neural Machine Translation of Rare Words with Subword Units*（2016, BPE）
- Karpathy, *Let's build the GPT Tokenizer*（YouTube, 2024）
