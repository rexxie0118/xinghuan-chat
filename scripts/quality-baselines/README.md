# 静态扫描三件套基线（Item 40，2027-01-02）

owner 拍板：ruff + bandit + pip-audit 三件接入（mypy 不在本批；DAST 明确不做）。
**原则：存量违规不修**（在飞并行分支多，避免冲突），由本目录基线文件锁定；
night-runner.sh 门禁只拦「新增违规」，存量留给后续清理小件另行立项。

## 基线文件与门禁算法

| 文件 | 工具 | 基线键 | 生成命令（在仓库根执行） |
|---|---|---|---|
| `ruff-baseline.txt` | ruff 0.17.8 | `<count>\t<file>\t<rule>` | `.venv/bin/ruff check --output-format=concise .` |
| `bandit-baseline.txt` | bandit 1.9.4 | `<count>\t<file>\t<test_id>` | `.venv/bin/bandit -c pyproject.toml -r webchat kb scripts -f json -q` |
| `pip-audit-baseline.txt` | pip-audit 2.10.1 | `<count>\t<package>\t<advisory_id>` | `.venv/bin/pip-audit -r requirements.txt -r requirements-infra.txt -f json` |

门禁比较（三者一致）：当前键计数 **>** 基线键计数，或出现基线没有的新键 → **判失败**；
计数减少（存量被顺手修掉）→ 放行。工具版本钉死在 `requirements-dev.txt`（升级工具后需重新生成基线并经 owner/评审确认）。

## ① ruff 基线（select = E,F,I,UP；line-length=120）

- 总量：**363 条违规 / 139 个文件**（工具版本 ruff 0.17.8；target py310；排除 venv/backups/data 目录；
  Item 41 修掉 6 条 F821 后由 369 递减）
- 按规则分布：

| 规则 | 数量 | 说明 |
|---|---|---|
| I001 | 63 | import 未排序（isort） |
| E501 | 61 | 行超 120（按仓库现状选定：>120 行约 147 行 / 6.7 万行） |
| F401 | 59 | 未使用 import |
| UP035 | 53 | 废弃 import（typing.List 等，py3.10+ 有替代） |
| UP037 | 28 | 注解内多余引号 |
| UP031 | 26 | printf 式 % 格式化 → f-string |
| E702 | 16 | 一行多语句分号 |
| UP009 | 13 | UTF-8 编码声明（py3 已默认） |
| E701 | 13 | 一行多语句冒号 |
| F841 | 8 | 赋值未使用变量 |
| F405 | 8 | `import *` 带来的未定义名 |
| **F821** | **1** | **未定义名（潜在真 bug；生产代码 6 条已由 Item 41 修掉，余 1 条在测试）** |
| E402 | 5 | import 不在文件头 |
| 其余（UP012/F811/UP033/E401/F403/F541/F722） | 10 | 见基线文件 |

- **F821（清理后余量）**：生产代码 5 处（6 条）已由 Item 41 行为等价修复
  （main.py:453 workspace_service 上移赋值 / main.py:2874/2881 `except RunCancelled as exc`
  补绑定 / pi_agent.py:933 按文件惯例内联 getLogger / user_memory.py:349 补
  contracts import / openai_compat.py:169 补 collections.abc.Callable）。
  余 1 条：`webchat/tests/test_workflow_wiring.py:73` ROOT 未定义（测试，待后续小件）；
  素材中心生成脚本 `mapdata5` 另计。
- 按文件分布（Top 10，全量见基线文件）：
  - `webchat/knowledge-personal/personal/素材中心/.../生成脚本_genmap5.py`：69（素材生成脚本，多为 E501/行内风格）
  - `kb/cli.py`：10；`webchat/pi_agent.py`：9；`kb/retrieval.py`：8；`webchat/main.py`：8；`webchat/agent.py`：7；`kb/extraction.py`：6；`webchat/runtime/plugins.py`：6；`scripts/benchmark_retrieval_latency.py`：5；`webchat/context_tree.py`：5
- 行长依据：全仓 Python 约 6.7 万行（bandit loc 口径），>120 行仅约 158 行（0.3%）→ line-length=120 兼容现状，尾部进基线。
- **注记（Item 41 复核发现，待 owner/评审裁决，不在本批修）**：实测 ruff 0.17.8 全量扫描 vs 本基线，
  有 13 条存量违规未被本基线锁定（landlock Item 35 与 R1 a4ec7d4 合入 main 晚于基线生成的工作树快照：
  `sandbox/landlock.py` UP035×1/UP037×3、`sandbox/local.py` UP035×1/UP037×1、`sandbox/hardened.py` UP037×2、
  `tests/test_sandbox_landlock.py` E501/I001/UP037×2、`tests/test_audit_write_face.py` F401×1），
  均为 fc8cae4 上真实存在、非任何在飞分支引入；基线键维持不吸收（存量违规不修原则），
  是否重新生成基线由 owner/评审决定。

## ② bandit 基线（-c pyproject.toml；排除 tests/tests_slow）

- 总量：**229 条 / 56 个文件**（LOW 151 / MEDIUM 75 / HIGH 3；测试目录已全排除，探针脚本实扫零命中无需排除）
- 按严重度分布：HIGH 3（全部 B324 非加密摘要误用面：`kb/util.py:45` sha1 / `context_tree.py:585` / `conversation_compact.py:66`，
  均为完整性搮要非密码学用途）；MEDIUM 75（B608 SQL 拼接 ×68、B108 /tmp 固定路径 ×4、B310 urllib 审计 ×3）；
  LOW 151（B101 assert ×58、B110 try-except-pass ×43 等）
- 按文件分布（Top 6）：`webchat/memory_evals.py` 45、`webchat/user_memory.py` 15、`webchat/evals.py` 13、
  `webchat/tools.py` 13、`webchat/selfiter.py` 9、`webchat/pi_agent.py` 8
- 配置注记：bandit 不会自动读 pyproject，门禁显式传 `-c pyproject.toml`；
  `exclude_dirs=["tests","tests_slow"]` 生效后 B101 127→58、B108 41→4

## ③ pip-audit 基线（runtime 依赖全传递闭包）

- 审计范围：`requirements.txt` + `requirements-infra.txt`（解析后 **65 个依赖，含传递闭包**）；
  dev 工具（ruff/bandit/pip-audit 自身）按设计不纳入（不部署到生产）
- 结果（2027-01-02）：**零已知 CVE** → 基线文件无数据行；任何 CVE 出现即新增，门禁判失败
- 口径注记：未用 `--no-deps`——传递依赖同样是攻击面，与生产真实解析面一致；
  `>=` 范围版本意味着上游发新版可能引入新 CVE → 门禁失败属真实信号，按「升级另行立项」处理，
  **不做自动升版**（owner 拍板：升级另行立项）
- 单次审计需联网解析 PyPI，实测约 86s

## 门禁口径

- night-runner.sh `static_scan_ruff()`（后续 bandit/pip-audit 同段接入）：
  跑结果 vs 基线 diff，**新增违规 → ✗ 记日志**；口径与 full_suite 相同（不阻塞队列，早晨人工处理）。
- 何时允许更新基线：① 新增违规确属无法避免（评审说明）经批准后按**新增后**总量重生成；
  ② 工具升级 → 重跑全量并重生成，评审确认 diff 只含工具版本语义变化。

## 生成环境

- macOS / Python 3.13.3 / 工具版本见 requirements-dev.txt（钉死）
- 生成脚本：见各工具小节命令；基线含 3 行注释头（`#` 开头，门禁跳过）
