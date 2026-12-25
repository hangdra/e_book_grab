#!/usr/bin/env bash

# Default lazy model loading; explicit environment values are preserved.
export NOVEL_TTS_PRELOAD="${NOVEL_TTS_PRELOAD:-none}"
export NOVEL_TTS_WARMUP_SYNTH="${NOVEL_TTS_WARMUP_SYNTH:-0}"
# 启动云台书屋电子书采集台（macOS / Linux，默认后台运行）
#
# 用法：
#   ./start.sh                       # 后台运行；默认允许局域网访问全部页面
#   ./start.sh --lan                 # 允许局域网访问书屋全部页面（默认）
#   ./start.sh --port 8123           # 换端口
#   ./start.sh --host 127.0.0.1      # 仅本机访问（默认监听 0.0.0.0）
#   ./start.sh --open                # 启动后打开浏览器
#   ./start.sh --foreground          # 前台运行，Ctrl+C 停止
#
# 环境变量：EBOOK_HOST / EBOOK_PORT / EBOOK_DATA_DIR / EBOOK_PROXY_URL / EBOOK_BROWSE_URL / EBOOK_RANK_URL / PYTHON
#            （PYTHON 未指定时依次尝试 python3、python）
# 运行状态：run/server.pid、run/server.json；后台日志：logs/server.log

set -euo pipefail

# 与 start.bat 保持一致：让 Python 始终使用 UTF-8。
export PYTHONUTF8=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BIND_HOST="${EBOOK_HOST:-0.0.0.0}"
PORT="${EBOOK_PORT:-8111}"
if [[ -n "${PYTHON:-}" ]]; then
  BASE_PYTHON="$PYTHON"
elif command -v python3 >/dev/null 2>&1; then
  BASE_PYTHON="python3"
elif command -v python >/dev/null 2>&1; then
  BASE_PYTHON="python"
else
  BASE_PYTHON="python3"
fi
LOCAL_SPEECH=0
LAN_PAGES=1
OPEN_BROWSER=0
FOREGROUND=0
PID_FILE="$ROOT/run/server.pid"
STATE_FILE="$ROOT/run/server.json"
LOG_FILE="$ROOT/logs/server.log"
VENV_DIR="$ROOT/.venv"
VENV_PY="$VENV_DIR/bin/python"

usage() {
  cat <<'EOF'
启动云台书屋电子书采集台（默认后台运行，启动前自动停止本项目旧服务）。

用法：
  ./start.sh                       后台运行；默认允许局域网访问全部页面
  ./start.sh --lan                 允许局域网访问书屋全部页面（默认）
  ./start.sh --no-lan              局域网仅可访问合成 API
  ./start.sh --port 8123           换端口
  ./start.sh --host 127.0.0.1      仅本机访问（默认监听 0.0.0.0）
  ./start.sh --tts                 同时启动本机合成服务（Mac 默认不启动）
  ./start.sh --open                启动后打开浏览器
  ./start.sh --foreground          前台运行，Ctrl+C 停止

监听地址优先使用 --host，其次使用 EBOOK_HOST，默认 0.0.0.0。

环境变量：
  EBOOK_HOST / EBOOK_PORT / EBOOK_DATA_DIR / EBOOK_PROXY_URL / EBOOK_BROWSE_URL / EBOOK_RANK_URL / PYTHON

本机合成（--tts，Mac）：
  NOVEL_TTS_ENGINE=auto|mlx|mock    默认 auto；Mac 优先 mlx，没有可用真实引擎时回退 mock
  NOVEL_TTS_MLX_CUSTOM_MODEL / NOVEL_TTS_MLX_BASE_MODEL   指定 MLX 模型
  EBOOK_TTS_PYTHON                  可选，指定独立合成 Python 环境
  8GB M1 Air 请使用 4bit/6bit 量化 MLX 模型，或使用 mock / 连接 Windows 服务

停止服务：./stop.sh
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port 需要参数}"
      shift 2
      ;;
    --port=*)
      PORT="${1#*=}"
      shift
      ;;
    --host)
      BIND_HOST="${2:?--host 需要参数}"
      shift 2
      ;;
    --host=*)
      BIND_HOST="${1#*=}"
      shift
      ;;
    --lan)
      LAN_PAGES=1
      shift
      ;;
    --no-lan)
      LAN_PAGES=0
      shift
      ;;
    --tts)
      LOCAL_SPEECH=1
      shift
      ;;
    --open)
      OPEN_BROWSER=1
      shift
      ;;
    --foreground)
      FOREGROUND=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1"
      echo "可用参数：--port <端口>  --host <地址>  --lan  --no-lan  --tts  --open  --foreground"
      exit 2
      ;;
  esac
done

if ! [[ "$PORT" =~ ^[0-9]+$ ]]; then
  echo "端口必须是数字：$PORT"
  exit 2
fi
PORT="$((10#$PORT))"
if (( PORT < 1 || PORT > 65535 )); then
  echo "端口必须在 1-65535 之间：$PORT"
  exit 2
fi

if ! command -v "$BASE_PYTHON" >/dev/null 2>&1; then
  echo "找不到 Python：$BASE_PYTHON"
  echo "请安装 Python 3.10+，或用 PYTHON=/path/to/python3 ./start.sh 指定解释器。"
  exit 1
fi

if ! "$BASE_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
  echo "需要 Python 3.10 或更高版本：$BASE_PYTHON"
  exit 1
fi

mkdir -p "$ROOT/run" "$ROOT/logs"

if [[ ! -x "$VENV_PY" ]] || ! "$VENV_PY" -c 'import sys' >/dev/null 2>&1; then
  if [[ -e "$VENV_DIR" ]]; then
    echo "现有虚拟环境不可用，已保留原目录。请检查 $VENV_PY" >&2
    exit 1
  fi
  echo "正在准备 Python 虚拟环境..."
  if ! "$BASE_PYTHON" -m venv "$VENV_DIR"; then
    echo "创建虚拟环境失败。请确认 Python 带有 venv 模块，并检查目录权限。"
    exit 1
  fi
fi

if ! "$VENV_PY" -c "import requests, bs4, regex" >/dev/null 2>&1; then
  echo "正在安装依赖，首次运行可能需要一两分钟..."
  if ! "$VENV_PY" -m pip install --disable-pip-version-check --retries 5 --timeout 30 -r "$ROOT/requirements.txt"; then
    echo "依赖安装失败。请检查网络后重试，或手动执行："
    echo "  \"$VENV_PY\" -m pip install -r \"$ROOT/requirements.txt\""
    exit 1
  fi
fi

# 先完成参数和依赖检查。即使状态文件丢失，也由 stop.sh 查找本项目旧实例。
if ! bash "$ROOT/stop.sh" --port "$PORT"; then
  echo "无法确认旧服务已停止，取消启动。" >&2
  exit 1
fi

HEALTH_HOST="$BIND_HOST"
if [[ "$BIND_HOST" == "0.0.0.0" || "$BIND_HOST" == "::" || -z "$BIND_HOST" ]]; then
  HEALTH_HOST="127.0.0.1"
fi

if "$VENV_PY" - "$PORT" <<'PY'
import socket
import sys

port = int(sys.argv[1])
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.settimeout(0.35)
try:
    busy = sock.connect_ex(("127.0.0.1", port)) == 0
finally:
    sock.close()
sys.exit(0 if busy else 1)
PY
then
  echo "端口 ${PORT} 已被占用。"
  echo "可以换一个端口：./start.sh --port 8112"
  echo "或者查看占用：lsof -nP -iTCP:${PORT} -sTCP:LISTEN"
  exit 1
fi

echo "监听地址：${BIND_HOST}:${PORT}"
APP_ARGS=(--host "$BIND_HOST" --port "$PORT")
if [[ "$LOCAL_SPEECH" == "1" ]]; then APP_ARGS+=(--tts); fi
if [[ "$LAN_PAGES" == "1" ]]; then APP_ARGS+=(--lan); fi
if [[ "$OPEN_BROWSER" == "1" ]]; then
  APP_ARGS+=(--open)
fi

if [[ "$FOREGROUND" == "1" ]]; then
  echo "前台运行：http://${HEALTH_HOST}:${PORT}/"
  echo "按 Ctrl+C 或另开终端运行 ./stop.sh 停止服务。"
  cd "$ROOT"
  exec "$VENV_PY" "$ROOT/app.py" "${APP_ARGS[@]}"
fi

echo "===== start $(date '+%Y-%m-%d %H:%M:%S') =====" >> "$LOG_FILE"
cd "$ROOT"
nohup "$VENV_PY" "$ROOT/app.py" "${APP_ARGS[@]}" < /dev/null >> "$LOG_FILE" 2>&1 &
PID=$!

READY=0
for ((i = 0; i < 75; i++)); do
  if curl --noproxy '*' -fsS --max-time 1 "http://${HEALTH_HOST}:${PORT}/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  if ! kill -0 "$PID" 2>/dev/null; then
    break
  fi
  sleep 0.2
done

if [[ "$READY" != "1" ]]; then
  echo "启动失败，最近日志："
  tail -n 30 "$LOG_FILE" 2>/dev/null || true
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null || true
    for ((i = 0; i < 10; i++)); do
      kill -0 "$PID" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "$PID" 2>/dev/null; then
      kill -KILL "$PID" 2>/dev/null || true
    fi
  fi
  if [[ -f "$PID_FILE" ]] && [[ "$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)" == "$PID" ]]; then
    rm -f "$PID_FILE" "$STATE_FILE"
  fi
  exit 1
fi

echo "电子书采集台已启动（PID ${PID}）"
echo "  后台：http://${HEALTH_HOST}:${PORT}/"
echo "  数据目录：${EBOOK_DATA_DIR:-$ROOT/data}"
echo "  日志：$LOG_FILE"
if [[ "$BIND_HOST" == "0.0.0.0" || "$BIND_HOST" == "::" ]]; then
  if [[ "$LAN_PAGES" == "1" ]]; then
    echo "  注意：局域网可访问书屋全部页面，请只在可信局域网使用。"
  else
    echo "  局域网仅可访问合成 API。"
  fi
fi
echo "停止服务：./stop.sh"
