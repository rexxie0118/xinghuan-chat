# 任务：偏好维度键化（用户画像前置 + 修复互相覆盖坑）

> 背景：user_memories 的偏好目前全是泛化 predicate="偏好" 桶——不同维度的偏好
> （"简洁回答" vs "中文回答"）因 subject+predicate 相同而互相 supersede，被系统
> 误判为"用户改主意"。同时画像（user profile）需要结构化偏好维度作为前置。

## 目标

1. **维度白名单**（module 级常量 `PREFERENCE_DIMENSIONS`）：
   `output_style`（简洁/详细）、`language`（回答语言）、`address`（称呼，兼容现有"称呼"）、
   `detail_level`（技术深度）、`format`（列表/表格/段落）、`tools_pref`、`general`（无法归类的泛化桶）。
2. **extract_candidates 映射**：偏好类提取尝试把内容归类到维度键作为 predicate；
   无法归类 → predicate="general" 且 importance 上限 0.4（低权威）。
3. **supersession 语义**：同维度覆盖、跨维度共存（现有 subject+predicate 匹配自动获得此行为，
   因为 predicate 现在是维度键）。
4. **结构化读取 API**：`UserMemoryService.get_preference(user_id, dimension) -> str | None`——
   走超弛链取 active 最新的 object_text；供后续画像/行为消费。
5. **recall 注入增强**：偏好类记忆注入时标注维度（"[偏好·output_style] 简洁"），便于模型消费。
6. **旧数据兼容**：已存在的泛化"偏好"行保持不动（不强迁）；新写入用新维度。

## 边界

- 不加新表/新列（predicate 列复用）。
- 不做画像聚合（那是下一个任务）。
- LLMSemanticJudge 的去重逻辑不动。

## 验收

- ≥6 个新测试：维度归类、同维度覆盖/跨维度共存、general 低权威、get_preference、recall 维度标注、旧数据兼容
- 全套测试绿；secret scan 0
- 手动验证：同用户先"简洁回答"再"中文回答"→ 两条记忆共存（不再互相覆盖）
