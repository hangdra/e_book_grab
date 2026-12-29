#!/usr/bin/env bash
set -euo pipefail

# start.sh 会在参数和依赖检查通过后调用 stop.sh，停止失败时取消启动。
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec bash "$ROOT/start.sh" "$@"
