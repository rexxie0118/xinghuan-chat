# 任务：检索延迟优化——12s→<2s（三处热点，无需重构）

> 实测画像（生产，personal 库 34,747 块，mock 向量）：
> 单库 retrieve 5.7-6.1s；跨库 all 模式 12-14s（classify→assemble 审计间隔）。
> 三个已确认热点，全部有实证，全部是外科手术级修改。

## 热点 1（最大头）：`Retriever` 每次调用重建 → vocab 全表扫描每次都跑

`webchat/knowledge.py` `KnowledgeService.retrieve()`（约 L206）：
```python
retriever = Retriever(conn, self.cfg, self.provider)  # 每次查询新建！
```
`kb/retrieval.py` `Retriever._vocabulary()`（L616-627）：`SELECT text FROM chunks`
**全表 34,747 行载入 + 逐行分词**（首调 ~5s），`self._vocab` 进程缓存因实例重建而永不生效。
跨库路径每 KB 一个实例 → 5 KB × 5s ≈ 12s+。

**修法**：
- 首选：**直接删掉 `_vocabulary`/`_unknown_terms` 机制**——代码注释自己承认
  "语料上到十万分块时应该换成持久化词典或向量相似度阈值"。知识边界判定改用
  现成的信号：检索 top 分数阈值（vector/fts top score 低于阈值 → unknown_terms 返回
  查询关键词），零全表扫描。`result.unknown_terms` 语义保持（下游只用它做边界提示）。
- 若保守：改为 service 实例级缓存 Retriever（`self._retriever` 惰性单例）。
  **两修都做**（删扫描 + 缓存实例），前者治本后者防将来。

## 热点 2：FTS 逐词 ILIKE 最多 8 次全扫

`kb/retrieval.py` `_fts_search`（PG 分支，约 L251-270）：对每个 term
`SELECT id FROM chunks WHERE text ILIKE '%term%' LIMIT ?` 串行 ≤8 次。
GIN trgm 索引在（idx_chunks_text_trgm），但 8 次独立索引扫描+recheck 仍慢。

**修法**：合并为单次 `ILIKE ANY(%(arr)s)`（或 OR 链）一次索引扫描取并集，
再按与查询的词命中率排序截 top-k；语义不变（仍是字面包含匹配）。

## 热点 3：跨库逐 KB 串行（可选，前两项后视余量）

`webchat/knowledge.py` `MultiKnowledgeService`：5 库顺序 retrieve。
前两项修完后若 P95 仍 >2s，用 `ThreadPoolExecutor`（max 4）并行各库检索后融合
（RRF 融合逻辑不变，只是并行取数）；线程安全注意：每 KB 已有独立连接则天然安全，
共享连接则不并行、只做前两项。

## 边界

- 不动召回/融合/重排/纠错的算法逻辑与评分公式；不动 pi/selfiter/curator/profile。
- `unknown_terms` 对外契约保持（空列表合法）。
- mock 与 fastembed 两条向量路径都不回归（local-embedding worker 在另一分支，
  你只动检索层不碰 providers/embedder）。

## 验收

1. 进程内基准（脚本进交付说明）：personal 单库 retrieve P50/P95——目标 ≤800ms/1.5s
   （mock 向量、34,747 块、冷启动含首次连接）；跨库 all 5 库 ≤2.5s。
2. 检索质量不回退：跑 webchat.evals_v2（或至少 personal 抽样 20 例）hit_rate 持平 ±2%。
3. 全套测试绿 + secret scan 0。
4. 交付说明写明：改了哪几处、前后耗时数字、unknown_terms 新判定逻辑说明。
