# 任务：用户画像三层（偏好键化之后）

> 前置：task-pref-dimensions 已合并（结构化偏好维度是画像的地基）。
> 合规红线（必须写进实现与文案）：画像仅用于改善服务，禁止绩效/考核/监控用途；
> 用户对自己的画像有完全可见权与删除权；行为推断维度默认 opt-in。

## L1 结构化维度（SQL 可算）

- `user_profile_view`（视图）：per-user 聚合——
  偏好维度（get_preference 各键）、top KB 主题（audit/会话里查询分词聚合）、
  rag vs agent 比例、月 token/费用（pi_usage_events）、活跃时段、记忆条数与平均 confidence。
- 只读视图，无新表。

## L2 画像摘要（LLM 生成，可解释）

- `UserProfiler.refresh(user_id)`：输入 L1 聚合 + 最近 active 记忆（含 evidence 链），
  LLM 生成 3–5 句可解释画像 + 每句引用的记忆条目 id 列表。
- 存储：`user_profile` 新表（user_id PK, summary TEXT, sources JSON, refreshed_at, model）。
- 触发：手动 API + 记忆变更数 ≥5 时惰性刷新；不引入后台任务。
- 失败 soft（画像缺失不影响任何主流程）。

## L3 透明面板（合规必备）

- API：GET /api/profile（自己的画像：结构化维度 + 摘要 + 引用的记忆条目）；
  DELETE /api/profile/memory/{id}（复用现有软删除/超弛）。
- 前端：设置页"我的画像"卡片（只展示给本人；admin 也无权看他人画像——隐私边界）。

## 验收

- L1 视图可查询；L2 摘要生成且每句带记忆引用；L3 面板仅本人可见
- 合规：删除某条记忆后画像刷新不再包含其内容
- 全套测试绿 + secret scan 0

## 自主跑切片建议（--backend pi）

第一刀只做 L1 + get_preference 消费（视图 + 测试）；L2/L3 视第一刀质量分批。
