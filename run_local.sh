#!/usr/bin/env bash
# 本地开发启动脚本（生产环境由 Railway 用 Procfile 启动）
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data                     # 没设 DATA_DIR 时用它；.env 里写了别的目录，就用那个
# 本地启动不自动检查，.env 里写了 true 也一样：改一次代码就会重启一次，不能每次都去抓 BIS，更不能真的发信。
# 确实要的话：RUN_ON_STARTUP=true ./run_local.sh
export RUN_ON_STARTUP="${RUN_ON_STARTUP:-false}"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8099}" --reload
