# 任务：记忆写入完整性——幂等键 + 因果序防旧盖新

> 前置：task-pref-dimensions 合并后启动（同文件 user_memory.py，避免冲突）。
> 现状缺口：remember() 无幂等（source_message_id 只存不查，重试插重行）；
> 超弛 UPDATE 无条件执行（乱序/并发时旧数据可覆盖新数据）。
> 对照：文档 ingest 有 ingest_log 幂等、pg_migrate 有 upsert——记忆写入路径需要对齐。

## 机制

1. **幂等键**：`(user_id, source_message_id, predicate)` 部分唯一索引（`WHERE valid_to IS NULL`）；
   remember() 对同键冲突静默 no-op（返回已存在行，不报错）。
   PG：`CREATE UNIQUE INDEX ... WHERE valid_to IS NULL`；SQLite 兼容：写入前显式查重。
2. **因果序防旧盖新**：
   - 记忆行新增 `source_ts`（= source_message.created_at）；
   - supersede 前置检查：`incoming.source_ts >= existing.source_ts` 才置 valid_to；
     否则新行落库但立即 `valid_to=now`（迟到的旧信息留痕不生效，audit 记 `stale_write`）。
3. **乐观锁**：更新路径 `UPDATE ... WHERE updated_at = :expected`，PG 并发写者兜底。
4. **会话状态 → Curator 路径**：message_id 单调天然有序，幂等账本（Curator 规格已有）覆盖。

## 验收

- 幂等：同 message_id 重试 ×2 → 仅 1 行（≥2 用例）
- 乱序：旧 ts 的写入晚到 → 不生效但留痕 + audit 标记（≥2 用例）
- 并发：PG 双连接同 key 写入 → 无双行（≥1 用例）
- 迁移：owner 角色幂等加索引；全套测试绿 + secret scan 0

## 补充：Tombstone 删除与派生数据覆盖

- 删除 = 同步 tombstone（status=deleted）**立即阻断**：recall/context 注入/搜索/画像全部过滤；
- 异步清理派生数据：conversation_summaries、tsvector 索引条目、画像缓存、pi 快照中的引用；
- 删除约束覆盖被引用的 evidence_snippet（含片段的排除清单）与派生关系链；
- **删除最终校验与写入同事务**：防止删除前启动的后台任务（Curator/写穿回填）在删除后
  把同一条记忆以新 ID 重新写回（写前校验 tombstone + 授权，与写入同事务提交）。

## 补充：准入增强——来源类别三分 + 争议状态

- 每条记忆新增 `source_category`：`user_stated`（用户明确陈述）/ `observed`（行为观察）/
  `inferred`（模型推断）。
- **inferred 仅作候选**：status=pending（不进 recall 常规注入），需人工确认或二次证据
  才转 active；未确认推断不得当作已确认事实。
- **争议状态**：同 subject+predicate 的新旧记忆来源权威相持（如同维度两条 user_stated
  冲突且时间戳因果不可判定）→ 置 `status=disputed`，注入时**两条并列展示并标注争议**，
  不静默裁决；用户下一次陈述即裁决。
- 留存授权与用途授权分离：数据采集阶段的留存授权 ≠ 跨会话记忆的用途授权（画像等用途
  需独立 opt-in），字段预留 `use_authorized INTEGER`。
