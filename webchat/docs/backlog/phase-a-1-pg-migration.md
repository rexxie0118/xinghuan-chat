# Phase A-1 任务：主库与 KB 迁 Postgres（scale-to-100k 第一刀）

> 父文档：`scale-to-100k.md` Phase A · 预估 1–2 天
> 关键事实：**双方言已内建**——`db.py` 有 psycopg 连接类（`WEBCHAT_DB_URL=postgresql://` 即切换），
> `pg_migrate.py` 支持 SQLite→PG 全量拷贝 + `--verify` 对账。本任务是"上线运维化"，不是"新建能力"。

## 目标

1. 本机（colima）起 Postgres 16：`docker run -d --name xh-pg -e POSTGRES_PASSWORD=… -v xh-pgdata:/var/lib/postgresql/data -p 127.0.0.1:5432:5432 postgres:16-bookworm`（镜像走 daocloud 源，参见 v61 验证轮的网络约束）。
2. 迁移主库：`WEBCHAT_DB_URL=postgresql://… python -m webchat.pg_migrate --sqlite webchat/data/webchat.sqlite3 --verify`，对账通过（行数/抽样一致）。
3. 迁移 KB：`kb_pg_migrate.py` + `kb_pgvector_migrate.py` 覆盖 4 个 KB（product/engineering/hr/common），设置 `WEBCHAT_KB_DB_URL`；pgvector 扩展在 PG 16 容器内 `CREATE EXTENSION vector`。
4. 切换并回归：plist 设 `WEBCHAT_DB_URL` + `WEBCHAT_KB_DB_URL`，重启服务，验证：
   登录、RAG（hr 库问年假带引用）、agent（pi 容器模式一次真实执行）、pi_usage_events/audit_events/pi_escalations 在 PG 可写、报表 CLI（pi_report --db 需支持 PG 连接串或增加 PG 支派生）。
5. 备份：`pg_dump` 每日任务脚本（`scripts/backup_pg.sh` + launchd 或文档化 cron），保留 7 天。
6. 测试与回退：现有测试套件仍走 SQLite fixture 不受影响；新增一个 PG 冒烟测试（skipped unless `WEBCHAT_TEST_PG_URL` 设置）；文档写明回退步骤（切回 sqlite URL 重启即可，数据以 sqlite 为准期间的增量会丢，需注明）。

## 边界

- 不动 schema 语义（迁移脚本已定）；发现脚本缺口（表缺失/类型不匹配）先修脚本并记录。
- 不做 PG 高可用/调优（Phase B）。
- 真实容器验证过的 pi 链路不得回归：切换后重跑一次容器内 echo 冒烟。

## 验收

- 服务跑在 PG 上：登录/RAG/agent/计量/审计/升级 全功能正常
- `--verify` 对账零差异；4 个 KB 检索结果与迁移前一致（用 `evals_kb_cn.py` 跑 hr 库基线对比）
- 备份脚本可执行且恢复演练一次（restore 到临时库并 count 对账）
- 全套测试绿 + secret scan 0
