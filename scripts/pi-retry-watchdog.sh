#!/bin/bash
# GLM Coding Plan 5小时窗口等待 + pi worker 自动重试
LOG=/Users/mac/code/xinghuan-chat/data/logs/pi-retry-$(date +%Y%m%d).log
log() { echo "[$(date '+%H:%M:%S')] $*" >> "$LOG"; }
log "看门狗启动：等待 GLM Coding Plan 窗口重置后自动重试 semantic-cache pi worker"
DEADLINE=$(( $(date +%s) + 8*3600 ))   # 最长等 8 小时
PROBE_OK=0
while [ $(date +%s) -lt $DEADLINE ]; do
  OUT=$(printf '{"id":"p","type":"get_state"}' | /Users/mac/.pi/agent/bin/pi --mode json --no-session --provider zai-coding-cn --model glm-5.3 --no-approve --no-extensions --no-mcp --no-skills --no-prompt-templates --no-themes --no-context-files --thinking off --no-tools 2>&1 | head -2)
  if echo "$OUT" | grep -q '"type":"response"'; then
    log "✓ 窗口已重置（探活成功），重试 pi worker"
    PROBE_OK=1
    break
  else
    log "⏸ 仍受限（$(echo "$OUT" | head -1 | cut -c1-80)），20 分钟后再探"
  fi
  sleep 1200
done
if [ "$PROBE_OK" = "1" ]; then
  cd /Users/mac
  /Applications/Orca.app/Contents/Resources/bin/orca orchestration worker-start \
    --task task_f48e1ab04731 --retry-of ctx_fa7d1ef39a74 \
    --environment local --agent pi \
    --worktree fd510ec5-8920-4e34-898b-5b32e40999fa::/Users/mac/orca/workspaces/xinghuan-chat/semantic-cache \
    --json >> "$LOG" 2>&1 && log "✓ retry worker 已发射（同任务同工作区）"
else
  log "✗ 8 小时窗口仍未恢复，放弃自动重试（人工介入）"
fi
