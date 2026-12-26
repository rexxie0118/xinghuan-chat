#!/usr/bin/env bash
set -euo pipefail
cd /Users/mac/code/xinghuan-chat
exec .venv/bin/python -m webchat.selfiter_worker --loop
