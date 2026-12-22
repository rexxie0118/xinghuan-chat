---
title: Karpathy 学习路线图
date: 2026-09-23
tags:
  - 类型/路线
  - 领域/资源
  - 场景/学习
来源: Karpathy
---

# Karpathy 学习路线图

以 Karpathy 的公开课程、视频与仓库为骨架的 LLM 学习路径，从零基础到能亲手训练模型。

## 第一阶段：建立直觉（1~2 周）

1. **《Intro to Large Language Models》**（YouTube, 1h）
   - LLM 全景导览：两阶段训练、模型即操作系统、安全与能力边界
2. **《[1hr Talk] Intro to Large Language Models》+ 《Deep Dive into LLMs like ChatGPT》**（YouTube, 3.5h）
   - 预训练/SFT/RLHF/幻觉/评估的完整深潜
3. 配合阅读 [[01-什么是大语言模型]]、[[05-预训练与微调]]

## 第二阶段：亲手实现（2~3 个月）

Karpathy 的教学哲学：**先写代码，再看理论**。

1. **nn-zero-to-hero 系列**（YouTube 课程 + [配套仓库](https://github.com/karpathy/nn-zero-to-hero)）
   - micrograd：手写反向传播
   - makemore：从 bigram 一路升级到 Transformer
   - "Let's build GPT from scratch"：单文件写出 GPT
   - "Let's build the GPT Tokenizer"：手写 BPE
2. **动手路线**：micrograd → makemore → minGPT/nanoGPT → nanochat

## 第三阶段：全流程实战（1 个月+）

1. 跑通 [[01-复现 GPT-2 实战]]（nanochat speedrun）
2. 参与速度排行榜社区：读 dev/LEADERBOARD.md，理解每一条优化来自哪里
3. 做缩放定律实验（scaling_laws.sh），理解计算最优的取舍

## 第四阶段：跟进前沿（持续）

- Eureka Labs（Karpathy 创办的教育公司）的课程：LLM101n《Storytelling AI Language Model》正在建设中——目标就是把上述路线正式课程化
- 关注 nanochat 与 modded-nanoGPT 的排行榜动态、Karpathy 的 X/Twitter

## 核心心法

> "The best way to learn is to build." —— 每个阶段都以"你能改出什么"为完成标志，而不是"你看完了什么"。

## 延伸阅读

- [[01-nn-zero-to-hero 学习资源]]
- [[01-Karpathy 工具链全景]]
- [[01-复现 GPT-2 实战]]

## 参考来源

- karpathy/nn-zero-to-hero、Eureka Labs 官网、各 YouTube 课程
