#!/usr/bin/env bash
# 停止云台书屋电子书采集台
#
# 用法：./stop.sh [--port 8111]
# 会综合 run/server.pid、run/server.json、监听端口和本项目 app.py 进程来定位服务
#（PID 文件丢失或换过端口时也能找到），先发 SIGTERM，10 秒内没退出再 SIGKILL。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$ROOT/run/server.pid"
STATE_FILE="$ROOT/run/server.json"
PORT=""
PORT_EXPLICIT=0

normalize_port() {
  local value="$1"
  [[ "$value" =~ ^[0-9]+$ ]] || return 1
  value="$((10#$value))"
  if (( value < 1 || value > 65535 )); then
    return 1
  fi
  printf '%s' "$value"
}

usage() {
  cat <<'EOF'
停止云台书屋电子书采集台。

用法：
  ./stop.sh                使用默认端口 8111 定位服务
  ./stop.sh --port 8123    同时按指定端口定位服务
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      if (( $# < 2 )); then
        echo "--port 需要参数。" >&2
        exit 2
      fi
      PORT="$2"
      PORT_EXPLICIT=1
      shift 2
      ;;
    --port=*)
      PORT="${1#*=}"
      PORT_EXPLICIT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1（可用 --port <端口>）"
      exit 2
      ;;
  esac
done

if (( PORT_EXPLICIT == 1 )); then
  RAW_PORT="$PORT"
  if ! PORT="$(normalize_port "$RAW_PORT")"; then
    echo "端口必须是 1-65535 的整数：$RAW_PORT" >&2
    exit 2
  fi
fi

strip_lead_ws() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  printf '%s' "$s"
}

STATE_PORT=""
STATE_PID=""
if [[ -f "$STATE_FILE" ]]; then
  STATE_PORT="$(sed -n 's/.*"port"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$STATE_FILE" 2>/dev/null | head -n 1 || true)"
  STATE_PID="$(sed -n 's/.*"pid"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$STATE_FILE" 2>/dev/null | head -n 1 || true)"
fi

if [[ -n "$STATE_PORT" ]] && ! STATE_PORT="$(normalize_port "$STATE_PORT")"; then
  STATE_PORT=""
fi

if (( PORT_EXPLICIT == 0 )); then
  EBOOK_PORT_VALUE=""
  if [[ -n "${EBOOK_PORT:-}" ]]; then
    EBOOK_PORT_VALUE="$(normalize_port "$EBOOK_PORT" || true)"
  fi
  if [[ -n "$EBOOK_PORT_VALUE" ]]; then
    PORT="$EBOOK_PORT_VALUE"
  elif [[ -n "$STATE_PORT" ]]; then
    PORT="$STATE_PORT"
  else
    PORT="8111"
  fi
fi

cwd_of() {
  lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
}

is_project_server() {
  local pid="$1" cmd="" cwd="" exe=""
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  kill -0 "$pid" 2>/dev/null || return 1

  cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null || true)"
  cmd="$(strip_lead_ws "$cmd")"
  if [[ -n "$cmd" ]]; then
    exe="$(strip_lead_ws "$(ps -p "$pid" -o comm= 2>/dev/null || true)")"
    if [[ -z "$exe" ]]; then
      exe="${cmd%% *}"
    fi
    exe="${exe##*/}"
    case "$exe" in
      python*|py|py3*) ;;
      *) return 1 ;;
    esac
    [[ "$cmd" == *"app.py"* ]] || return 1
    if [[ "$cmd" == *"$ROOT/app.py"* ]]; then
      return 0
    fi
    cwd="$(cwd_of "$pid")"
    [[ "$cwd" == "$ROOT" ]]
    return
  fi

  cwd="$(cwd_of "$pid")"
  [[ "$cwd" == "$ROOT" ]] || return 1
  exe="$(lsof -a -p "$pid" -d txt -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true)"
  exe="${exe##*/}"
  case "$exe" in
    python*|py|py3*) return 0 ;;
    *) return 1 ;;
  esac
}

PIDS=" "
add_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 0
  if [[ "$PIDS" != *" $pid "* ]]; then
    PIDS="$PIDS$pid "
  fi
}

# 1) PID 文件
if [[ -f "$PID_FILE" ]]; then
  FILE_PID="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$FILE_PID" ]] && is_project_server "$FILE_PID"; then
    add_pid "$FILE_PID"
  fi
fi

# 2) 运行状态文件
if [[ -n "$STATE_PID" ]] && is_project_server "$STATE_PID"; then
  add_pid "$STATE_PID"
fi

# 3) 当前端口（以及状态文件里记录的端口）上的监听进程
for p in "$PORT" "$STATE_PORT"; do
  [[ -n "$p" ]] || continue
  while IFS= read -r pid; do
    [[ -n "$pid" ]] || continue
    if is_project_server "$pid"; then
      add_pid "$pid"
    fi
  done < <(lsof -nP -t -iTCP:"$p" -sTCP:LISTEN 2>/dev/null || true)
done

# 4) 本项目所有 app.py 进程（覆盖前台启动、换了端口、PID 文件丢失等情况）
while IFS= read -r line; do
  line="$(strip_lead_ws "$line")"
  [[ -n "$line" ]] || continue
  pid="${line%% *}"
  cmd="${line#* }"
  cmd="$(strip_lead_ws "$cmd")"
  [[ -n "$pid" ]] || continue
  case "$cmd" in
    *app.py*) ;;
    *) continue ;;
  esac
  if [[ "$cmd" == *"$ROOT/app.py"* ]]; then
    if is_project_server "$pid"; then
      add_pid "$pid"
    fi
  else
    cwd="$(cwd_of "$pid")"
    if [[ "$cwd" == "$ROOT" ]] && is_project_server "$pid"; then
      add_pid "$pid"
    fi
  fi
done < <(ps -axww -o pid=,command= 2>/dev/null || true)

TARGETS="${PIDS# }"
TARGETS="${TARGETS% }"

if [[ -z "$TARGETS" ]]; then
  if [[ -f "$PID_FILE" ]]; then
    FILE_PID="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$FILE_PID" ]] && kill -0 "$FILE_PID" 2>/dev/null; then
      echo "PID 文件里的进程 ${FILE_PID} 不是本项目服务，未执行停止。"
      echo "如确认要清理，请手动删除 ${PID_FILE}。"
      exit 1
    fi
  fi
  echo "没有发现正在运行的电子书采集台服务。"
  rm -f "$PID_FILE" "$STATE_FILE" 2>/dev/null || true
  exit 0
fi

echo "正在停止电子书采集台（PID ${TARGETS// /、}）…"
for pid in $TARGETS; do
  kill -TERM "$pid" 2>/dev/null || true
done

alive_pids() {
  local out="" pid
  for pid in "$@"; do
    if kill -0 "$pid" 2>/dev/null; then
      out="$out $pid"
    fi
  done
  printf '%s' "${out# }"
}

ALIVE=""
for ((i = 0; i < 50; i++)); do
  ALIVE="$(alive_pids $TARGETS)"
  if [[ -z "$ALIVE" ]]; then
    break
  fi
  sleep 0.2
done

if [[ -n "$ALIVE" ]]; then
  echo "10 秒内没有退出，发送 SIGKILL：${ALIVE}"
  for pid in $ALIVE; do
    kill -KILL "$pid" 2>/dev/null || true
  done
  for ((i = 0; i < 10; i++)); do
    ALIVE="$(alive_pids $TARGETS)"
    if [[ -z "$ALIVE" ]]; then
      break
    fi
    sleep 0.2
  done
fi

if [[ -n "$ALIVE" ]]; then
  echo "无法停止进程：${ALIVE}"
  echo "请检查是否有权限结束这些进程，或手动执行：kill -9 ${ALIVE}"
  exit 1
fi

rm -f "$PID_FILE" "$STATE_FILE"
echo "已停止。"
