#!/usr/bin/env bash
# Experimental RGB-D watchdog. Does NOT modify the old camera-watchdog.sh.
set -Eeuo pipefail

ROOT=${ROOT:-/opt/rtsp-realsense}
CONFIG=${CONFIG:-$ROOT/camera-rgbd.conf}
PUBLISHER=${PUBLISHER:-$ROOT/rgbd_publisher.py}
PYTHON_BIN=${PYTHON_BIN:-/usr/bin/python3}
POLL_SECONDS=${POLL_SECONDS:-3}
RETRY_SECONDS=${RETRY_SECONDS:-5}
WIDTH=${WIDTH:-640}
HEIGHT=${HEIGHT:-480}
FPS=${FPS:-30}
RTSP_BASE=${RTSP_BASE:-rtsp://127.0.0.1:8554}

[[ -r $CONFIG && -r $PUBLISHER ]] || { echo "Missing $CONFIG or $PUBLISHER" >&2; exit 1; }
declare -a cameras=()
declare -A pids=() next_retry=() seen_serial=() seen_path=() seen_port=()

while read -r serial path port extra; do
  [[ -n ${serial:-} && $serial != \#* ]] || continue
  if [[ -n ${extra:-} || ! $serial =~ ^[0-9]+$ || ! $path =~ ^[a-zA-Z0-9_-]+$ ||
        ! $port =~ ^[0-9]+$ || $port -lt 1024 || $port -gt 65535 ||
        -n ${seen_serial[$serial]:-} || -n ${seen_path[$path]:-} || -n ${seen_port[$port]:-} ]]; then
    echo "Invalid/duplicate config: $serial $path $port" >&2; exit 1
  fi
  cameras+=("$serial:$path:$port")
  seen_serial[$serial]=1; seen_path[$path]=1; seen_port[$port]=1
done < "$CONFIG"
((${#cameras[@]} > 0)) || { echo "Empty config" >&2; exit 1; }

shutdown() {
  trap - EXIT INT TERM
  for serial in "${!pids[@]}"; do kill "${pids[$serial]}" 2>/dev/null || true; done
  for serial in "${!pids[@]}"; do wait "${pids[$serial]}" 2>/dev/null || true; done
}
trap shutdown EXIT
trap 'exit 0' INT TERM

while true; do
  now=$(date +%s)
  for item in "${cameras[@]}"; do
    IFS=: read -r serial path port <<<"$item"
    if [[ -n ${pids[$serial]:-} ]]; then
      if kill -0 "${pids[$serial]}" 2>/dev/null; then continue; fi
      echo "Publisher $path exited; restarting after backoff" >&2
      wait "${pids[$serial]}" 2>/dev/null || true
      unset 'pids[$serial]'
    fi
    ((now >= ${next_retry[$serial]:-0})) || continue
    case "$serial" in
      336222301245) rgb_w=1280; rgb_h=800; depth_w=848; depth_h=480; kbps=5000 ;;
      230322271562|230322270462) rgb_w=848; rgb_h=480; depth_w=848; depth_h=480; kbps=3000 ;;
      244422300930) rgb_w=848; rgb_h=480; depth_w=848; depth_h=480; kbps=3000 ;;
      *) echo "Unknown SDK serial: $serial" >&2; exit 1 ;;
    esac
    echo "Starting SDK serial $serial: RGB=${rgb_w}x${rgb_h}, Depth=${depth_w}x${depth_h} @ ${FPS} FPS"
    "$PYTHON_BIN" -u "$PUBLISHER" \
        --serial "$serial" --path "$path" --depth-port "$port" \
        --rgb-width "$rgb_w" --rgb-height "$rgb_h" \
        --depth-width "$depth_w" --depth-height "$depth_h" \
        --fps "$FPS" --bitrate-kbps "$kbps" \
        --rtsp-base "$RTSP_BASE" &
    pids[$serial]=$!
    next_retry[$serial]=$((now + RETRY_SECONDS))
  done
  sleep "$POLL_SECONDS"
done
