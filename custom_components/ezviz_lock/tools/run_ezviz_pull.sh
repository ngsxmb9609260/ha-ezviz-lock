#!/bin/sh
# 门锁录像补录 —— HA 侧入口（仅本地 SD 卡直取，无云端兜底）
#   run_ezviz_pull.sh [--bg] [脚本参数...]
#   --bg：后台运行后立即返回（给 shell_command / 自动化用，避开 shell_command 60 秒上限）
#   不带 --bg：前台运行，日志直接打在终端（SSH 调试用）
#
# 说明（v2.0.3 起）：只从门锁 SD 卡本地回放取流，云端（萤石云回放 / 开放平台）通道
# 已彻底移除，脚本失败不会再切云端补录。
#   SD_FIRST 恒为 1（保留变量只为兼容）
#   SD_DUAL=0 可临时只出 A 路（便于排查，默认双路上下拼合）
set -u

BG=0
if [ "${1:-}" = "--bg" ]; then BG=1; shift; fi

# 脚本与本包装器同目录。HAOS 部署在 /config/scripts/，HACS 安装在
# /config/custom_components/ezviz_lock/tools/ ，两处都能直接用。
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ ! -f "$SCRIPT_DIR/ezviz_sd_pull.py" ] && [ -f /config/scripts/ezviz_sd_pull.py ]; then
  SCRIPT_DIR=/config/scripts
fi
SELF="$SCRIPT_DIR/$(basename -- "$0")"
SD_SCRIPT="$SCRIPT_DIR/ezviz_sd_pull.py"

SD_DUAL=1
SD_DUAL_WIDTH=720

LOG_DIR=/config/logs
SD_LOG="$LOG_DIR/ezviz_sd_pull.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true

PY=""
for c in /usr/local/bin/python3 /usr/bin/python3; do
  [ -x "$c" ] && PY="$c" && break
done
[ -z "$PY" ] && PY="$(command -v python3 2>/dev/null || true)"
if [ -z "$PY" ]; then
  echo "[$(date '+%F %T')] 找不到 python3，任务未启动" >>"$SD_LOG"
  exit 4
fi

# --- 环境自检：只查本地 SD 取流所需的凭据 / ffmpeg / 目录 ---
case " $* " in
  *" --check "*)
    "$PY" "$SD_SCRIPT" "$@"
    exit $?
    ;;
esac

# --- 后台模式：把自己重新拉起来跑链式流程 ---------------------------
if [ "$BG" = "1" ]; then
  # setsid 让任务脱离当前会话，HA 重启/超时都不会打断正在跑的取流与转码
  if command -v setsid >/dev/null 2>&1; then
    setsid /bin/sh "$SELF" --chain "$@" </dev/null >/dev/null 2>&1 &
  else
    /bin/sh "$SELF" --chain "$@" </dev/null >/dev/null 2>&1 &
  fi
  echo "[$(date '+%F %T')] 已后台启动补录任务 pid=$! 参数：$*" >>"$SD_LOG"
  exit 0
fi

[ "${1:-}" = "--chain" ] && shift

# --- 主体（前台执行；--bg 时由上面的分支拉起） -------------------
set -- --log-file "$SD_LOG" "$@"
[ "$SD_DUAL" = "1" ] && set -- --dual-road --dual-width "$SD_DUAL_WIDTH" "$@"

"$PY" "$SD_SCRIPT" "$@"
rc=$?

case "$rc" in
  0)
    exit 0 ;;
  7)
    # 7=本轮既有产出又有段失败：不要把「有产出」误报成未产出
    echo "[$(date '+%F %T')] SD 有产出但有段失败（rc=7），仅本地取流，不做云端兜底" >>"$SD_LOG"
    exit 7 ;;
  1|2|5|6)
    # 1=有段失败且本轮无产出 2=回放通道不可用 5=节流跳过 6=没有可补的段
    # 不再切云端兜底：失败段由脚本按 --max-attempts / --retry-wait 自行安排重试与放弃
    echo "[$(date '+%F %T')] SD 未产出（rc=$rc），仅本地取流，不做云端兜底" >>"$SD_LOG"
    exit "$rc" ;;
  *)
    # 3=另一个进程正在跑 4=环境不可用
    echo "[$(date '+%F %T')] SD 跳过（rc=$rc），不做云端兜底" >>"$SD_LOG"
    exit "$rc" ;;
esac
