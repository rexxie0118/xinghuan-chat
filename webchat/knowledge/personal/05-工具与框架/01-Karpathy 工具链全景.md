---
title: Karpathy 工具链全景
date: 2026-09-23
tags:
  - 类型/工具
  - 领域/资源
来源: Karpathy
---

# Karpathy 工具链全景

Andrej Karpathy（前 OpenAI 创始成员、前 Tesla AI 总监）在 GitHub 上的系列仓库，构成了一条**从零理解到亲手复现 LLM** 的完整工具链。全部极简、可读、MIT 协议。

## 工具链地图（由浅入深）

| 仓库 | 干什么 | 一句话定位 |
| --- | --- | --- |
| [micrograd](https://github.com/karpathy/micrograd) | ~100 行的自动微分引擎 | 理解反向传播的最小内核 |
| [makemore](https://github.com/karpathy/makemore) | 生成更多同类名字的语言模型 | 从 bigram 到 MLP 到 Transformer 的渐进实现 |
| [minGPT](https://github.com/karpathy/minGPT) | ~300 行的 GPT 训练库 | 「读得懂的 GPT」开山之作 |
| [nanoGPT](https://github.com/karpathy/nanoGPT) | 最简 GPT 训练/微调框架 | 单卡复现 GPT-2 124M 的经典 |
| [llm.c](https://github.com/karpathy/llm.c) | 纯 C/CUDA 的 GPT-2 训练 | 不依赖 PyTorch，直面底层 |
| [nanochat](https://github.com/karpathy/nanochat) | 全流程 ChatGPT 级流水线 | ⭐ 55k+，当前旗舰 |
| autoresearch | nanochat 核心蒸馏成单文件 | 单 GPU、630 行、人在回路的研究迭代 |

## nanochat：$100 能买到的最好 ChatGPT

2025 年 10 月发布、2026 年 7 月发布 v1.0.0，覆盖 LLM 全生命周期：

```
分词器训练 → 预训练 → SFT → (RL) → 评估 → 推理 → 聊天 Web UI
```

- **一个旋钮**：`--depth`（层数）决定一切，其余超参自动计算为计算最优
- **性价比**：8×H100 约 2 小时、约 $48 即达 GPT-2 能力（竞价实例可低至 $15）；2026-03 排行榜最快 **1.65 小时**
- **现代配方**：RoPE + QK-Norm + relu² + MQA + Muon 优化器 + FP8
- **纯手工**：约 8000 行 Python+Rust，Karpathy 自述试过 AI 辅助但效果差，几乎全部手写

## 学习者的最佳切入点

- 有 Python 基础 → micrograd → makemore → nanoGPT → nanochat
- 想做研究实验 → nanochat 的 scaling_laws.sh / miniseries.sh
- 只有笔记本 → autoresearch 单文件版，或 nanoGPT 的字符级莎士比亚 demo

## 延伸阅读

- [[01-复现 GPT-2 实战]]
- [[01-Karpathy 学习路线图]]
- [[02-Transformer 架构]]

## 参考来源

- 上述各仓库 README；nanochat v1.0.0 Release Notes（2026-07-02）
