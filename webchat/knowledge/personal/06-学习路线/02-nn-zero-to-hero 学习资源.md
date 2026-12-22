---
title: nn-zero-to-hero 学习资源
date: 2026-09-23
tags:
  - 类型/路线
  - 领域/资源
  - 场景/学习
来源: Karpathy
---

# nn-zero-to-hero 学习资源

[karpathy/nn-zero-to-hero](https://github.com/karpathy/nn-zero-to-hero) 是 Karpathy 的「神经网络从零到精通」视频课程仓库——每个视频配套一个 Jupyter notebook，**从零代码实现深度学习的每一层理解**。被认为是全网最好的 LLM 底层入门课。

## 课程清单与顺序

| # | 视频 | 配套代码 | 你将学会 |
| --- | --- | --- | --- |
| 1 | The spelled-out intro to neural networks (micrograd) | micrograd notebook | 反向传播、计算图、标量级自动微分 |
| 2-6 | makemore 系列（part 1~5） | makemore notebooks | bigram → MLP → BatchNorm → WaveNet 风格 → 循环网络 |
| 7 | Let's build GPT: from scratch | gpt-dev notebook | 完整 Transformer，单文件复现 GPT |
| 8 | Let's build the GPT Tokenizer | minbpe repo | BPE 分词器，理解 tiktoken 内核 |

## 学习方法建议

1. **跟着敲，不要只看**。每个 notebook 的价值在于"暂停视频 → 自己写 → 对答案"
2. **改坏它**：故意调错学习率、去掉 BatchNorm，观察训练曲线怎么崩——比看十篇博客更直观
3. **阶段验收**：能向别人讲清「为什么反向传播是对的」「为什么要除以 √d_k」才算过关
4. **毕业项目**：不看代码，自己写出 GPT 的训练循环

## 与其他资源的关系

- 向下：比 PyTorch 教程更底层（连 autograd 都自己写）
- 向上：完成后正好接上 [[01-Karpathy 工具链全景]] 的 nanoGPT / nanochat
- 数学补充：3Blue1Brown 的神经网络系列（可视化）可作前菜

## 延伸阅读

- [[01-Karpathy 学习路线图]]
- [[02-Transformer 架构]] / [[03-Token 与分词]]

## 参考来源

- [karpathy/nn-zero-to-hero](https://github.com/karpathy/nn-zero-to-hero)
