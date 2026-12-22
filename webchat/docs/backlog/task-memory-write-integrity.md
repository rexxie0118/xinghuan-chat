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
