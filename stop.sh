#!/usr/bin/env bash
# 停止云台书屋电子书采集台
#
# 用法：./stop.sh [--port 8111]
# 会综合 run/server.pid、run/server.json、监听端口和本项目 app.py 进程来定位服务
#（PID 文件丢失或换过端口时也能找到），先发 SIGTERM，15 秒内没退出再 SIGKILL。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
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
  ./stop.sh                停止本项目所有书屋实例及托管的本机合成进程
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
  if [[ -d "/proc/$1" ]]; then
    readlink "/proc/$1/cwd" 2>/dev/null || true
  else
    lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
  fi
}

# 在 macOS 上用内核短名筛选 Python，再单独读取完整的解释器与入口参数。
# 0：本项目；1：明确不匹配；2：进程消失或身份信息不足。
is_project_server() {
  local pid="$1" cmd args exe name cwd argline app_dir
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  exe="$(ps -ww -p "$pid" -o comm= 2>/dev/null)" || return 2
  exe="$(strip_lead_ws "$exe")"
  name="${exe##*/}"
  if [[ "$OSTYPE" == darwin* ]]; then
    name="$(ps -ww -p "$pid" -o ucomm= 2>/dev/null)" || return 2
    name="$(strip_lead_ws "$name")"
    name="${name%"${name##*[![:space:]]}"}"  # BSD ps 补齐列宽
  fi
  [[ -n "$name" ]] || return 2
  [[ "$name" =~ ^[Pp]ython([0-9.]+)?$ ]] || return 1
  cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null)" || return 2
  cmd="$(strip_lead_ws "$cmd")"
  [[ -n "$cmd" ]] || return 2
  if [[ -n "$exe" && "$cmd" == "$exe "* ]]; then
    args="${cmd#"$exe "}"
  elif [[ -r "/proc/$pid/cmdline" ]]; then
    IFS= read -r -d '' exe < "/proc/$pid/cmdline" || return 2
    [[ "$cmd" == "$exe "* ]] || return 2
    args="${cmd#"$exe "}"
  else
    local python_re='^([^[:space:]]*/)?[Pp]ython([0-9.]+)?[[:space:]]+'
    [[ "$cmd" =~ $python_re ]] || return 2
    args="${cmd:${#BASH_REMATCH[0]}}"
  fi
  while [[ "$args" =~ ^-[BuEOIs]+[[:space:]]+ ]]; do
    args="${args:${#BASH_REMATCH[0]}}"
  done
  argline="$args "
  case "$argline" in
    /*"/app.py "*)
      # Bash 3 的 pwd -P 可保留 code/Code 的输入拼写。按目录设备和 inode
      # 核对 Python 的脚本入口，既接受同一目录，也不匹配另一份同名项目。
      app_dir="${argline%%/app.py *}"
      [[ "${app_dir:-/}" -ef "$ROOT" ]] ;;
    "app.py "*|"./app.py "*)
      cwd="$(cwd_of "$pid")"
      [[ -n "$cwd" ]] || return 2
      [[ "$cwd" -ef "$ROOT" ]] ;;
    "-m novel_tts serve --host "*' --port '*" --no-open --no-supervisor --no-firewall ")
      cwd="$(cwd_of "$pid")"
      [[ -n "$cwd" ]] || return 2
      [[ "$cwd" -ef "$ROOT/synthesis" ]] ;;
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

# 记录可能是旧的。能确定是别的进程就忽略；活着但看不清身份则不能放行启动。
collect_marker() {
  local pid="$1" source="$2" rc
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 0
  if is_project_server "$pid"; then
    add_pid "$pid"
  else
    rc=$?
    if (( rc == 1 )); then
      echo "${source}中的 PID ${pid} 属于其他进程，已忽略旧记录，不会向该进程发送信号。"
    elif kill -0 "$pid" 2>/dev/null || ps -p "$pid" -o pid= >/dev/null 2>&1; then
      echo "无法核实${source}中存活 PID ${pid} 的身份，未执行停止。" >&2
      return 1
    fi
  fi
}

# 1、2) PID 文件和运行状态文件（同一个 PID 只检查一次）。
FILE_PID=""
if [[ -f "$PID_FILE" ]]; then
  FILE_PID="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
  collect_marker "$FILE_PID" "PID 文件"
fi
if [[ "$STATE_PID" != "$FILE_PID" ]]; then
  collect_marker "$STATE_PID" "运行状态文件"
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

# 4) 跨端口查找其他实例，以及主进程异常退出后留下的本机合成进程。
if ! processes="$(ps -axww -o pid=,command=)"; then
  echo "无法读取进程列表，取消停止。" >&2
  exit 1
fi
while read -r pid cmd; do
  case "$cmd" in
    *app.py*|*"-m novel_tts serve "*)
      if is_project_server "$pid"; then
        add_pid "$pid"
      fi ;;
  esac
done <<< "$processes"

TARGETS="${PIDS# }"
TARGETS="${TARGETS% }"

if [[ -z "$TARGETS" ]]; then
  echo "没有发现正在运行的电子书采集台服务。"
  exit 0
fi

echo "正在停止电子书采集台（PID ${TARGETS// /、}）…"
for pid in $TARGETS; do
  if is_project_server "$pid"; then kill -TERM "$pid" 2>/dev/null || true; fi
done

alive_pids() {
  local out="" pid
  for pid in "$@"; do
    if kill -0 "$pid" 2>/dev/null && [[ "$(ps -p "$pid" -o stat= 2>/dev/null || true)" != *Z* ]]; then
      out="$out $pid"
    fi
  done
  printf '%s' "${out# }"
}

ALIVE=""
for ((i = 0; i < 75; i++)); do
  ALIVE="$(alive_pids $TARGETS)"
  if [[ -z "$ALIVE" ]]; then
    break
  fi
  sleep 0.2
done

if [[ -n "$ALIVE" ]]; then
  echo "15 秒内没有退出，发送 SIGKILL：${ALIVE}"
  for pid in $ALIVE; do
    if is_project_server "$pid"; then kill -KILL "$pid" 2>/dev/null || true; fi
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
  echo "请核对进程身份和权限。"
  exit 1
fi

# 正常退出由 app.py 清理。强制停止时只处理本次目标的状态文件。
if [[ -f "$PID_FILE" ]]; then
  current="$(tr -d '[:space:]' < "$PID_FILE")"
  if [[ "$current" =~ ^[1-9][0-9]*$ && "$PIDS" == *" $current "* ]]; then
    rm -f "$PID_FILE"
  fi
fi
if [[ "$STATE_PID" =~ ^[1-9][0-9]*$ && "$PIDS" == *" $STATE_PID "* && -f "$STATE_FILE" ]]; then
  if grep -Eq '"pid"[[:space:]]*:[[:space:]]*'"$STATE_PID"'[,}]' "$STATE_FILE"; then
    rm -f "$STATE_FILE"
  fi
fi
echo "已停止。"
