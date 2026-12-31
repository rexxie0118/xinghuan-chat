# Research: 本地 fastembed 向量替换 mock 向量

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** personal 库语义召回质量差 + 云 embedding 配额不可用

## Claim

将 embedding 从 mock-hash-256 换成本地 BAAI/bge-small-zh-v1.5（512 维，fastembed/ONNX）后，
evals v2 personal hit_rate 从 0.55 提升到 ≥0.70，且其他库 hit_rate 不回退。

## Principles check

- P4（先修检索层）：根因在检索层语义召回缺失，修检索而不是改提示词。
- P5（本地优先）：DeepSeek 无 /embeddings 接口、智谱 embedding 余额不可用；本地 ONNX 永久脱钩配额。

## Goals check

- G1（答案可信）：personal hit_rate 基线 0.55（2026-12-23，webchat/docs/evals/rag-evolution-report.json）。
- 护栏风险：其他库 hit_rate 不回退（common/product/hr 1.0、engineering 0.9），abstention_accuracy 不下降。

## Cheapest falsifying check

在 126 用例 evals v2 上，回填 40,289 个分块的 512 维向量后复测：
personal hit_rate ≥0.70 则 adopt；低于 0.70 则 reject。阈值先于测量设定。

## Evidence

- 回填：40,289 chunks → 40,289 个 512 维向量（1,263 批，986.1 秒，2026-12-24）。
- evals v2（126 用例）：hit_rate 0.6917 → 0.9167；MRR 0.6250 → 0.9111；personal 0.5500 → 0.8875；
  engineering 0.90 持平；common/hr/product 1.0 持平；abstention_accuracy 0.8333 → 1.0000。
  报告：webchat/docs/evals/embedding-report.json。后续复跑 personal 0.9125（answer-composition-v2.json）与 0.925（baseline-v2.json）。

## Verdict and next step

Adopt：达到预设阈值且护栏未破。后续：真向量下关闭 corrective/rerank 补偿层（已做），
把 evals v2 作为后续改动门禁（G1）。
