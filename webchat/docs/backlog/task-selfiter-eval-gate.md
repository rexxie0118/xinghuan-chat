# 任务：selfiter 验收门禁——新工具必须自带 eval 场景（04 缺口封堵）

> 状态：已实现（闸门 4.5 + 提示词第 7 条 + 全局验收清单同步）。

> 背景：Agent 自进化的技术壁垒在验证。当前 selfiter 闭环
> Generate→Execute→Evaluate→Select(人工)→Deploy 缺一环：实现者交付新工具/
> 技能时没有强制要求自带可执行的验收场景，验证靠自觉。
> 原则：P7 先度量后合并、P3 零回归；改动要机械化，不靠提示词自觉。

## 现状

- `webchat/selfiter.py` `_build_prompt` 的硬性要求区（约 828 行）：
  现有 6 条，无「新工具自带 eval」要求。
- 实现完成后由 selfiter 统一跑全量门禁（`XINGHUAN_SELFITER_GATE=1`）。
- 产物形态：代码改动 + （可选）procedural_memory 提炼的 SKILL.md 草稿；
  工具类产物通常落在 `webchat/tools*.py`、`scripts/xh-*`、
  `webchat/skills/generated/<name>/`。

## 交付

1. **提示词要求**（`_build_prompt` 硬性要求区追加第 7 条）：
   「若本次改动新增或修改了工具（webchat/tools*.py、scripts/xh-*、
   技能 SKILL.md），必须同步交付至少一个可执行的验收场景：unittest 测试
   或 webchat/evals 场景，并在总结中写明场景名；否则门禁不通过。」
2. **机械化门禁**（在 selfiter 全量门禁处新增检查函数，轻量启发式即可）：
   - 对本次任务的 diff（git diff base..HEAD 文件清单）分类：
     触及 `webchat/tools*.py` / `scripts/xh-*` / `**/SKILL.md` 视为「工具类改动」；
   - 工具类改动时，diff 中必须同时出现至少一个
     `webchat/tests/test_*` 或 `webchat/evals*` / `webchat/memory_evals*`
     的新增/修改文件，且门禁实际执行了这些测试（沿用现有门禁执行路径）；
   - 不满足 → 门禁失败，失败信息明确指出「新工具缺验收场景」与命中文件清单；
   - 检查函数加单测：工具类改动无测试 → fail；有 → pass；非工具类改动 → pass。
3. **文档**：`webchat/docs/backlog/task-selfiter-eval-gate.md`（本规格入库）；
   `webchat/docs/README.md` 验收清单追加一条：
   「selfiter 实现的新工具/技能必须自带 eval 场景（门禁强制）」。
4. **测试**：新增 `webchat/tests/test_selfiter_eval_gate.py` 覆盖上面三种分支；
   回归 `webchat.tests.test_selfiter`、`test_selfiter_queue`、
   `test_selfiter_pi_backend`。

## 边界

- 不改 selfiter 的执行架构/预算；不做 eval 场景质量评分（有没有先管住，
  好不好后续再说）；不阻塞非工具类任务。

## 验收

- 相关 unittest 全绿 + secret scan 0；门禁启发式的三类分支有测试覆盖；
  worktree 内 commit，不 merge 不 push，报告改动文件与测试结果。
