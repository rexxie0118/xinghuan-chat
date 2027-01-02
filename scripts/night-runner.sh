#!/bin/bash
# ============================================================
# 星环夜间迭代执行器（pi worker）
# 顺序跑任务队列；门禁全绿 + secret scan 0 → 自动合并 main 并推送；
# 配额/额度耗尽 → 每 15 分钟探活，恢复后继续。
# 日志：data/logs/night-<date>.log
# ============================================================
set -u
cd /Users/mac/code/xinghuan-chat
REPO=/Users/mac/code/xinghuan-chat
LOGDIR=$REPO/data/logs
LOG=$LOGDIR/night-$(date +%Y%m%d).log
mkdir -p "$LOGDIR"
K=$(python3 -c "import plistlib;d=plistlib.load(open('$HOME/Library/LaunchAgents/com.xinghuan.chat.plist','rb'));print(d['EnvironmentVariables']['DEEPSEEK_API_KEY'])")
export DEEPSEEK_API_KEY="$K"
export PATH="/Users/mac/.pi/agent/bin:/Users/mac/.nvm/versions/node/v22.24.0/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

log() { echo "[$(date '+%H:%M:%S')] $*" >> "$LOG"; }

# 配额探活：一次最小 LLM 调用，失败（额度类）返回 1
quota_ok() {
  local out
  out=$(curl -s --max-time 20 https://api.deepseek.com/chat/completions \
    -H "Authorization: Bearer $DEEPSEEK_API_KEY" -H "Content-Type: application/json" \
    -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"ping"}],"max_tokens":2}' 2>&1)
  if echo "$out" | grep -q '"content"'; then return 0; fi
  if echo "$out" | grep -qiE "insufficient|balance|quota|429|额度"; then return 1; fi
  return 0   # 其他错误（网络抖动）不视为配额问题
}

wait_quota() {
  local reason="$1"
  log "⏸ 配额耗尽（$reason）——进入等待循环，每 15 分钟探活"
  while ! quota_ok; do sleep 900; done
  log "▶ 配额恢复，继续任务队列"
}

run_task() {
  local task_id="$1" title="$2" spec="$3"
  log "════ 任务开始: $task_id ════"
  # 前置：工作树干净
  if [ -n "$(git status --porcelain)" ]; then
    log "✗ 主仓库有未提交改动，跳过 $task_id（早晨人工处理）"
    return 1
  fi
  # 配额预检
  if ! quota_ok; then wait_quota "任务开始前"; fi
  START=$(date +%s)
  .venv/bin/python -m webchat.selfiter run \
    --task-id "$task_id" --title "$title" --backend pi \
    --instructions-file "$spec" >> "$LOG" 2>&1
  local dur=$(( $(date +%s) - START ))
  local ok phase commit
  ok=$(grep -o '"ok": true' "$LOG" | tail -1)
  phase=$(grep -o '"phase": "[a-z_]*"' "$LOG" | tail -1 | cut -d'"' -f4)
  commit=$(grep -o '"commit": "[a-f0-9]*"' "$LOG" | tail -1 | cut -d'"' -f4)
  if [ "$phase" = "committed" ] && [ -n "$commit" ]; then
    log "✓ 门禁通过 commit=$commit (${dur}s)"
    # 自动合并条件：门禁绿 + secret scan 0
    local hits
    hits=$(git diff main.."$commit" | grep -c -E "sk-[a-f0-9]{20,}|PASSWORD=[^*'$]" || true)
    if [ "$hits" = "0" ]; then
      git merge "$commit" --no-edit -m "auto: $task_id (night pi worker, gate green)" >> "$LOG" 2>&1 \
        && log "✓ 已合并 main: $(git log --oneline -1 | head -c 60)" \
        || { log "✗ 合并冲突，分支保留待人工: $(git branch --list "selfiter/$task_id" | head -1)"; git merge --abort 2>/dev/null; return 1; }
    else
      log "✗ secret scan 命中 $hits，分支保留待人工"
      return 1
    fi
  else
    # 失败：判断是否配额类
    if tail -40 "$LOG" | grep -qiE "insufficient|balance|额度|429|quota"; then
      wait_quota "运行中"
      run_task "$task_id" "$title" "$spec"   # 重试一次（递归深度 1 由任务顺序保证）
    else
      log "✗ $task_id 门禁未过或环境失败（phase=$phase），分支/轨迹保留待人工审查"
      return 1
    fi
  fi
  # 推送（失败不阻塞：本地已有，恢复后补）
  git push >> "$LOG" 2>&1 || log "⚠ push 失败（网络），本地已保存，恢复后补推"
  return 0
}

# 夜间全量套件（快 + 慢目录）：每夜一次，结果只记日志不阻塞任务队列
full_suite() {
  log "──── 夜间全量套件开始（含 webchat/tests_slow）────"
  local fails=0
  .venv/bin/python -m unittest discover -s webchat/tests >> "$LOG" 2>&1 || fails=$((fails+1))
  .venv/bin/python -m unittest discover -s webchat/tests_slow >> "$LOG" 2>&1 || fails=$((fails+1))
  if [ "$fails" = "0" ]; then log "✓ 夜间全量套件全绿（快 + slow）"; else log "✗ 夜间全量套件 $fails 个目录未过，详见了 LOG"; fi
}

# ---------- 静态扫描三件套门禁（Item 40：ruff + bandit + pip-audit）----------
# 原则（owner 拍板 2027-01-02）：存量违规由 scripts/quality-baselines/ 基线锁定，
# 门禁只拦「新增」（同文件同规则计数上升或新键出现）；不做全仓自动改写、不修存量。
# 口径与 full_suite 相同：结果记日志、不阻塞任务队列；✗ 项需早晨人工处理。
# 工具版本钉死在 requirements-dev.txt，缺失时自动装入 $REPO/.venv。
# 基线格式：<count>\t<key1>\t<key2>；门禁比较式：cur[key] > base[key] 即失败。

SCAN_FAIL=0

ensure_scan_tools() {
  local need=0 t
  for t in "$@"; do
    [ -x "$REPO/.venv/bin/$t" ] || need=1
  done
  if [ "$need" = "1" ]; then
    log "  静态扫描工具缺失，安装 requirements-dev.txt ..."
    "$REPO/.venv/bin/pip" install -q -r "$REPO/requirements-dev.txt" >> "$LOG" 2>&1 \
      || log "  ⚠ 扫描工具安装失败，静态门禁本轮不可用（人工核查）"
  fi
}

static_scan_ruff() {
  log "──── 静态扫描门禁 1/3：ruff（基线 diff，新增即失败）────"
  if [ ! -x "$REPO/.venv/bin/ruff" ]; then
    log "✗ ruff 不可用，门禁判失败"; SCAN_FAIL=$((SCAN_FAIL+1)); return 1
  fi
  local baseline="$REPO/scripts/quality-baselines/ruff-baseline.txt"
  local cur="/tmp/xh-ruff-current.$$"
  (cd "$REPO" && "$REPO/.venv/bin/ruff" check --output-format=concise . >"$cur" 2>&1) || true
  if awk '
    NR==FNR { if ($0 !~ /^#/) { split($0, f, "\t"); base[f[2] " " f[3]] = f[1] + 0 } next }
    { split($0, f, ":"); if (length(f) >= 4) { split(f[4], a, " "); cur[f[1] " " a[1]]++ } }
    END {
      bad = 0
      for (k in cur) { b = (k in base) ? base[k] : 0
        if (cur[k] > b) { printf "  NEW %s: %d (基线 %d)\n", k, cur[k], b; bad++ } }
      exit bad
    }' "$baseline" "$cur"; then
    log "✓ ruff 无新增违规"
  else
    log "✗ ruff 门禁失败：新增违规（存量勿动，新增请修复）"
    SCAN_FAIL=$((SCAN_FAIL+1))
  fi
  rm -f "$cur"
}

static_scan_bandit() {
  log "──── 静态扫描门禁 2/3：bandit（基线 diff，新增即失败）────"
  if [ ! -x "$REPO/.venv/bin/bandit" ]; then
    log "✗ bandit 不可用，门禁判失败"; SCAN_FAIL=$((SCAN_FAIL+1)); return 1
  fi
  local baseline="$REPO/scripts/quality-baselines/bandit-baseline.txt"
  local cur="/tmp/xh-bandit-current.$$"
  (cd "$REPO" && "$REPO/.venv/bin/bandit" -c pyproject.toml -r webchat kb scripts -f json -q -o "$cur") >/dev/null 2>&1 || true
  if [ ! -s "$cur" ]; then
    log "✗ bandit 未产出结果（工具失败？），门禁判失败"; rm -f "$cur"; SCAN_FAIL=$((SCAN_FAIL+1)); return 1
  fi
  "$REPO/.venv/bin/python" - "$cur" <<'PY' > "$cur.counts"
import json, sys, collections
res = json.load(open(sys.argv[1]))["results"]
c = collections.Counter((r["filename"], r["test_id"]) for r in res)
for (f, t), n in sorted(c.items()):
    print(f"{n}\t{f}\t{t}")
PY
  if awk '
    NR==FNR { if ($0 !~ /^#/) { split($0, f, "\t"); base[f[2] " " f[3]] = f[1] + 0; next } }
    { split($0, f, "\t"); if (length(f) >= 3) cur[f[2] " " f[3]] = f[1] + 0 }
    END {
      bad = 0
      for (k in cur) { b = (k in base) ? base[k] : 0
        if (cur[k] > b) { printf "  NEW %s: %d (基线 %d)\n", k, cur[k], b; bad++ } }
      exit bad
    }' "$baseline" "$cur.counts"; then
    log "✓ bandit 无新增违规"
  else
    log "✗ bandit 门禁失败：新增违规（存量勿动，新增请修复）"
    SCAN_FAIL=$((SCAN_FAIL+1))
  fi
  rm -f "$cur" "$cur.counts"
}

static_scan_pip_audit() {
  log "──── 静态扫描门禁 3/3：pip-audit（依赖 CVE 基线 diff，新增即失败）────"
  if [ ! -x "$REPO/.venv/bin/pip-audit" ]; then
    log "✗ pip-audit 不可用，门禁判失败"; SCAN_FAIL=$((SCAN_FAIL+1)); return 1
  fi
  local baseline="$REPO/scripts/quality-baselines/pip-audit-baseline.txt"
  local cur="/tmp/xh-pip-audit-current.$$"
  (cd "$REPO" && "$REPO/.venv/bin/pip-audit" -r requirements.txt -r requirements-infra.txt -f json -o "$cur") >/dev/null 2>&1 || true
  if [ ! -s "$cur" ]; then
    log "✗ pip-audit 未产出结果（工具失败？），门禁判失败"; rm -f "$cur"; SCAN_FAIL=$((SCAN_FAIL+1)); return 1
  fi
  "$REPO/.venv/bin/python" - "$cur" <<'PY' > "$cur.counts"
import json, sys, collections
d = json.load(open(sys.argv[1]))
c = collections.Counter()
for dep in d.get("dependencies", []):
    for v in dep.get("vulns", []):
        c[(dep["name"], v["id"])] += 1
for (name, vid), n in sorted(c.items()):
    print(f"{n}\t{name}\t{vid}")
PY
  if awk '
    NR==FNR { if ($0 !~ /^#/) { split($0, f, "\t"); base[f[2] " " f[3]] = f[1] + 0; next } }
    { split($0, f, "\t"); if (length(f) >= 3) cur[f[2] " " f[3]] = f[1] + 0 }
    END {
      bad = 0
      for (k in cur) { b = (k in base) ? base[k] : 0
        if (cur[k] > b) { printf "  NEW %s: %d (基线 %d)\n", k, cur[k], b; bad++ } }
      exit bad
    }' "$baseline" "$cur.counts"; then
    log "✓ pip-audit 无新增 CVE"
  else
    log "✗ pip-audit 门禁失败：新增 CVE（升级另行立项，勿自动升版）"
    SCAN_FAIL=$((SCAN_FAIL+1))
  fi
  rm -f "$cur" "$cur.counts"
}

# ---------- 写本轮任务的切片说明书 ----------
mkdir -p /tmp/night-specs
cat > /tmp/night-specs/curator-s2.md <<'MSG'
任务：Memory Curator 第二刀——生命周期 sweep 与画像刷新钩子。先读完整规格：webchat/docs/backlog/task-memory-curator.md（重点"生命周期维护（sweep 模式）"一节）。

第一刀已交付（勿重做）：webchat/memory_curator.py 的五步管线 + 写穿回填 + Provenance + TokenBudget。

本刀范围：
1. 生命周期 sweep：sweep_user_memories(user_id)——
   a) TTL：kind=task 且 created_at 超 30 天 → status=archived（软过期，可审计）
   b) 重复合并 sweep：同用户相似度 0.85-0.90 区间记忆对（写入阈值以下的漏网），LLM 判重后合并（保留较早，晚行 supersede 指向早行，双方 evidence_snippet 保留）
   c) 归档策略：active 且 hits=0 且 last_used_at < 90 天 → archived；archived 超 180 天 → 硬删除（audit 记摘要；用户主动删除 = 立即硬删并触发画像刷新）
   d) expires_at 列：db.py 迁移列表追加 `ALTER TABLE user_memories ADD COLUMN IF NOT EXISTS expires_at TEXT DEFAULT ''`（PG 由 owner 执行——在代码注释中注明，运行时不要对 PG 执行 DDL）
2. 画像刷新钩子：Curator 产出 longterm 写入后 → 调用 user_profile 的刷新入口（惰性，失败 soft）
3. sweep 触发：每日一次语义的惰性实现（记录 last_sweep，距上次 ≥20h 才执行），跟随 done 事件顺带
4. 测试（≥8 用例）：TTL 过期、合并保留双方 evidence、归档阈值、硬删除 audit、画像钩子、幂等、失败 soft、预算

纪律（标准）：只跑自己的测试；禁止 git 写操作；只改 memory_curator.py、db.py（迁移语句追加）、user_profile.py（刷新入口如需小改）、你的测试文件；L2/messages 零接触；密钥零落盘；FINAL: 汇报。
MSG
cat > /tmp/night-specs/procedural-s2.md <<'MSG'
任务：程序性记忆第二刀——pi 加载已生效技能。先读完整规格：webchat/docs/backlog/task-procedural-memory.md。

第一刀已交付（勿重做）：procedural_memory.py 提炼器 + skills_registry.py 注册表 + selfiter committed 钩子。

本刀范围：
1. 生效技能加载：selfiter run 启动 pi 时，读取 skills_registry 中 enabled=1 的技能（scope=selfiter），
   将其 SKILL.md 摘要（名称+五要素简表）注入实现者的任务上下文（作为可用技能清单 section）。
2. 技能文件读取：从 webchat/skills/generated/<name>/SKILL.md 读取全文的逻辑封装（供按需加载）。
3. 安全：draft/未授权技能绝不加载；路径白名单校验（防目录穿越）。
4. 测试（≥6 用例）：enabled 过滤、draft 不加载、摘要注入格式、路径穿越拒绝、registry 空时零影响、多技能排序。

纪律（标准）：只跑自己的测试；禁止 git 写操作；只改 selfiter.py（启动注入点）、skills_registry.py（如需查询方法）、新文件如需、你的测试文件；不要动 pi_agent.py（容器加载是后续）；密钥零落盘；FINAL: 汇报。
MSG
cat > /tmp/night-specs/idle-recycle.md <<'MSG'
任务：容器级 idle 回收（运维小件）。背景：PiAgentIdleReaper 目前只关闭 RPC 进程，容器（sleep infinity）常驻占内存。

实现：
1. PiAgentIdleReaper 关闭 RPC 进程后，若该用户无其他活跃会话 → 调用 runtime.stop(key) 停止容器（docker stop；数据在卷+会话文件已持久化，安全）。
2. 下次请求 ensure() 自动重启容器（docker start + exec，现有 resume 机制覆盖）。
3. 配置：WEBCHAT_PI_CONTAINER_IDLE_STOP=1（默认开）。
4. 测试（≥3 用例）：idle 触发 stop、活跃会话不误停、stop 后请求自动恢复。

纪律（标准）：分支 worker/container-idle-recycle；只跑自己的测试 + 全套；只改 pi_agent.py、你的测试文件；密钥零落盘；完成后 worker_done 汇报。
MSG

# ---------- 任务队列（顺序执行） ----------
if [ "${NIGHT_RUNNER_LIB_ONLY:-0}" = "1" ]; then
  # 仅加载函数定义（供门禁单点测试/干跑），不执行队列
  log "（NIGHT_RUNNER_LIB_ONLY=1：函数已加载，跳过队列执行）"
  return 0 2>/dev/null || exit 0
fi
log "════════ 星环夜间迭代启动 ════════"
full_suite
ensure_scan_tools ruff bandit pip-audit
static_scan_ruff
static_scan_bandit
static_scan_pip_audit
[ "$SCAN_FAIL" -gt 0 ] && log "✗ 静态扫描门禁失败 $SCAN_FAIL 项（三件套 3/3 全接入，新增违规/CVE 需人工处理）" \
                        || log "✓ 静态扫描门禁全绿（三件套 3/3 已接入）"
run_task "curator-sweep"      "Curator 生命周期 sweep（第二刀）"   /tmp/night-specs/curator-s2.md
run_task "procedural-load"    "程序性记忆：pi 加载技能（第二刀）"  /tmp/night-specs/procedural-s2.md
run_task "idle-recycle"       "容器级 idle 回收（运维）"           /tmp/night-specs/idle-recycle.md
log "════════ 夜间队列结束 ════════"
echo "DONE"
