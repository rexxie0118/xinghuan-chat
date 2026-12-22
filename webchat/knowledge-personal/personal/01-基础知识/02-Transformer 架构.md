---
title: Transformer 架构
date: 2026-09-23
tags:
  - 类型/概念
  - 领域/基础
来源: Karpathy
---

# Transformer 架构

2017 年论文《Attention Is All You Need》提出的架构，是今天几乎所有大语言模型的骨架。核心思想：**抛弃循环结构，用注意力机制并行处理整个序列**。

## 通俗拆解

一个 Decoder-only Transformer（GPT 系架构）由这些部件堆叠而成：

1. **Token 嵌入层**：把 token ID 映射成向量
2. **N 层 Transformer Block**，每层包含：
   - **多头自注意力（Multi-Head Attention）**：让每个 token 环顾上下文、交换信息
   - **MLP 前馈网络**：对每个 token 独立做非线性变换（模型的"知识存储区"）
3. **输出层（unembedding）**：把最终向量映射回词表，得到下一个 token 的概率分布

## 现代化演进（Karpathy nanochat 的配方）

Karpathy 在 nanochat 中采用的架构是社区多年打磨的「现代标准配方」，相对 Llama 更简单：

| 设计点 | 选择 |
| --- | --- |
| 位置编码 | RoPE 旋转位置编码（不另用其他位置编码） |
| 归一化 | RMSNorm，且**不含可学习参数**；QK-Norm 稳定注意力 |
| 激活函数 | relu²（ReLU 平方），替代传统的 GELU |
| 注意力 | 多查询注意力 MQA（少几组 KV 头，省显存、加速推理） |
| 其他 | 无 bias 项；embedding 与 unembedding 权重不共享 |

优化器用 **Muon + AdamW** 组合（借鉴 modded-nanoGPT 的提速经验）。

## 为什么值得读源码

Karpathy 的观点：这些仓库（nanoGPT 约 300 行模型定义、nanochat 全库约 8000 行）的代码是"训练数据里没有的、非常规风格"，因此读起来比工业框架清晰一个数量级。**改一行、跑一遍、看曲线**是掌握 Transformer 最快的路径。

## 延伸阅读

- 注意力机制细节 → [[04-注意力机制]]
- 亲手从头实现一遍 → [[02-nn-zero-to-hero 学习资源]]
- nanochat 模型定义在 `nanochat/gpt.py` → [[05-Karpathy 工具链全景]]

## 参考来源

- Vaswani et al., *Attention Is All You Need*（2017）
- [karpathy/nanochat](https://github.com/karpathy/nanochat)
- [karpathy/nanoGPT](https://github.com/karpathy/nanoGPT)
