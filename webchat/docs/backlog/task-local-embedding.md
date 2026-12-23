# 任务：本地化 embedding——fastembed 替换 mock 向量（摆脱配额依赖）

> 背景：DeepSeek 无 embedding API（404 实测）、智谱 embedding 需资源包（1113）——云配额是
> 个人知识库检索质量（0.55）的唯一阻塞。方案：本地 fastembed（ONNX CPU）+ BAAI/bge-small-zh-v1.5
> （512 维中文优化），零成本零配额永久解决，与本地优先架构一致。
> 度量：evals v2 前后对比（personal hit_rate 基线 0.55）。

## 目标

1. **依赖**：requirements.txt 加 `fastembed`（ONNX runtime 随装；模型 BAAI/bge-small-zh-v1.5
   首次运行自动下载 ~100MB；若 HF 下载失败设 `HF_ENDPOINT=https://hf-mirror.com` 重试——国内镜像）。
2. **Embedder 适配**：kb/providers 新增 `LocalFastembedEmbedder`（实现现有 Embedder 接口：
   embed(texts) → L2 归一化 float32 矩阵，512 维）；单例懒加载（模型只加载一次）。
3. **Provider kind**：`embedding_kind: "local-fastembed"` 成为合法配置（kb/config 默认值与
   kb.config.local.json 部署切换）；mock 保留为回退。
4. **入库增量嵌入**：ingest 管线对新 chunk 自动本地嵌入（无 API 调用）。
5. **回填**：`python -m kb.backfill_embeddings --all`——全库 34,747+ 块批量重嵌
   （批量 32/批、幂等可续跑、进度日志）；mock 向量直接覆盖（无语义价值，不迁移）。
6. **评测对比**：回填后跑 evals v2，输出 before/after（重点 personal 与 paraphrase 类型）。

## 维度迁移注意

- mock=256 维 → bge-small-zh=512 维：vectors 表列类型需 owner 迁移
  （`ALTER TABLE ... ALTER COLUMN embedding TYPE vector(512)` 或重建——旧 mock 向量直接清空重嵌）。
- owner DDL 写进交付说明（app 角色不执行 DDL，同既有惯例）。

## 边界

- 不动 pi_agent/selfiter/user_memory/memory_curator/user_profile/grounding。
- kb/providers/base.py 接口如需微调（dim 属性），保持 mock 与其他 provider 兼容。
- chat 模型与 provider 不变。

## 验收

1. `Embedder.embed(["测试"])` 返回 512 维归一化向量；模型单例（二次调用不重载）。
2. 回填脚本幂等可续跑；全库 chunk 数 = 向量数。
3. evals v2 对比：personal hit_rate 显著提升（基线 0.55，目标 ≥0.70）、paraphrase 类型提升、
   其他库不回退；报告存 docs/evals/embedding-report.json。
4. 全套测试绿 + secret scan 0；增量嵌入钩子用例（新文档 → 自动向量）。
