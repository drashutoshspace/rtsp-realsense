#!/usr/bin/env bash
set -euo pipefail

# Config
WIDTH=1280
HEIGHT=720
FPS=30
BITRATE=3000k
INPUT_FORMAT="yuyv422"
BASE_RTSP_PORT=8554

# Camera serials and fixed RTSP paths are shared with the boot watchdog.
CAMERA_PATHS_FILE=$(dirname -- "${BASH_SOURCE[0]}")/camera-paths.conf
[[ -r "$CAMERA_PATHS_FILE" ]] || { echo "Missing $CAMERA_PATHS_FILE" >&2; exit 1; }
stream_path_for_serial() {
  local configured_serial configured_path
  while read -r configured_serial configured_path; do
    [[ "$configured_serial" == "$1" ]] || continue
    printf '%s\n' "$configured_path"
    return 0
  done < "$CAMERA_PATHS_FILE"
  printf 'realsense-%s\n' "$1"
}

# Get IP
HOST_IP=$(hostname -I | awk '{print $1}')
HOST_IP=${HOST_IP:-localhost}

for command in v4l2-ctl ffmpeg fuser; do
  if ! command -v "$command" >/dev/null; then
    echo "❌ Missing command: $command (install ffmpeg, v4l-utils and psmisc)." >&2
    exit 1
  fi
done

# Detect RealSense RGB cameras
REALCAM_DEVICES=()
REALCAM_FORMATS=()
REALCAM_SERIALS=()
REALCAM_PATHS=()
for dev in /dev/video*; do
  [ -e "$dev" ] || continue
  info=$(v4l2-ctl -d "$dev" --all 2>/dev/null) || continue
  [[ "$info" == *RealSense* ]] || continue
  if [[ "$info" =~ Serial[[:space:]]*:[[:space:]]*([0-9]+) ]]; then
    serial=${BASH_REMATCH[1]}
  else
    echo "⚠️ Skipping $dev: camera serial unavailable." >&2
    continue
  fi
  formats=$(v4l2-ctl -d "$dev" --list-formats-ext 2>/dev/null) || continue
  if [[ "$formats" == *"'YUYV'"* ]]; then
    format=$INPUT_FORMAT
  elif [[ "$formats" == *"'MJPG'"* ]]; then
    format=mjpeg
  elif [[ "$formats" == *"'RGB3'"* ]]; then
    format=rgb24
  else
    continue
  fi
  REALCAM_DEVICES+=("$dev")
  REALCAM_FORMATS+=("$format")
  REALCAM_SERIALS+=("$serial")
  REALCAM_PATHS+=("$(stream_path_for_serial "$serial")")
done

if [ ${#REALCAM_DEVICES[@]} -eq 0 ]; then
  echo "❌ No RealSense RGB cameras found."
  exit 1
fi

# Prompt user to choose camera
echo "🎥 Detected RealSense cameras:"
for idx in "${!REALCAM_DEVICES[@]}"; do
  echo "[$idx] ${REALCAM_DEVICES[$idx]} serial=${REALCAM_SERIALS[$idx]} path=${REALCAM_PATHS[$idx]}"
done
echo "[a] Stream all cameras"

read -rp "Select camera to stream (index, or a/all): " CHOICE
if [[ "${CHOICE,,}" == a || "${CHOICE,,}" == all ]]; then
  SELECTED_INDICES=("${!REALCAM_DEVICES[@]}")
elif [[ "$CHOICE" =~ ^(0|[1-9][0-9]*)$ ]] && [ "$CHOICE" -lt "${#REALCAM_DEVICES[@]}" ] 2>/dev/null; then
  SELECTED_INDICES=("$CHOICE")
else
  echo "❌ Invalid selection."
  exit 1
fi

as_root() {
  if (( EUID == 0 )); then
    "$@"
  else
    sudo "$@"
  fi
}

STREAM_PIDS=()
MASKED_SERVICES=()
cleanup() {
  if (( ${#STREAM_PIDS[@]} > 0 )); then
    echo "🛑 Stopping streams..."
    kill "${STREAM_PIDS[@]}" 2>/dev/null || true
    wait "${STREAM_PIDS[@]}" 2>/dev/null || true
  fi
  if (( ${#MASKED_SERVICES[@]} > 0 )); then
    if ! as_root systemctl unmask --runtime "${MASKED_SERVICES[@]}"; then
      echo "Remove temporary service masks with: sudo systemctl unmask --runtime ${MASKED_SERVICES[*]}" >&2
    fi
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Other users' camera processes are only visible to root. Authenticate before
# querying fuser so a permissions failure cannot be mistaken for a free camera.
echo "🔓 Taking control of the selected cameras (sudo may ask for your password)..."
if (( EUID != 0 )); then
  sudo -v
fi

# SDK applications can hold a sibling depth/metadata node or the raw USB device
# instead of the RGB node. Only inspect nodes on the selected physical cameras.
usb_parent() {
  local path
  path=$(readlink -f "/sys/class/video4linux/${1##*/}/device") || return 1
  while [[ -n "$path" && "$path" != / ]]; do
    if [[ -r "$path/busnum" && -r "$path/devnum" ]]; then
      printf '%s\n' "$path"
      return 0
    fi
    path=${path%/*}
  done
  return 1
}

CAMERA_NODES=()
for idx in "${SELECTED_INDICES[@]}"; do
  dev=${REALCAM_DEVICES[$idx]}
  CAMERA_NODES+=("$dev")
  if usb_dir=$(usb_parent "$dev"); then
    for node in /dev/video*; do
      if [[ "$(usb_parent "$node" || true)" == "$usb_dir" ]]; then
        CAMERA_NODES+=("$node")
      fi
    done
    read -r bus < "$usb_dir/busnum"
    read -r device < "$usb_dir/devnum"
    printf -v usb_node '/dev/bus/usb/%03d/%03d' "$bus" "$device"
    if [[ -e "$usb_node" ]]; then
      CAMERA_NODES+=("$usb_node")
    fi
  fi
done

camera_owners() {
  # fuser returns 1 when there are no owners; its stdout contains only PIDs.
  { as_root fuser "${CAMERA_NODES[@]}" 2>/dev/null || true; } |
    tr -s '[:space:]' '\n' |
    awk -v self="$$" -v parent="$PPID" '/^[0-9]+$/ && $1 > 1 && $1 != self && $1 != parent' |
    sort -nu
}

mapfile -t OWNER_PIDS < <(camera_owners)
for pid in "${OWNER_PIDS[@]}"; do
  # Stop only a RealSense service whose process actually holds a selected
  # camera. A temporary mask prevents the shared watchdog from restarting it.
  while IFS=: read -r hierarchy controllers cgroup_path; do
    case "$cgroup_path" in
      /system.slice/realsense@*.service)
        unit=${cgroup_path##*/}
        state=$(systemctl is-enabled "$unit" 2>/dev/null || true)
        echo "🛑 Stopping camera owner service: $unit"
        if [[ "$state" == masked || "$state" == masked-runtime ]]; then
          as_root systemctl stop "$unit"
        else
          MASKED_SERVICES+=("$unit")
          as_root systemctl mask --runtime --now "$unit"
        fi
        break
        ;;
    esac
  done < <(cat "/proc/$pid/cgroup" 2>/dev/null || true)
done

mapfile -t OWNER_PIDS < <(camera_owners)
if (( ${#OWNER_PIDS[@]} > 0 )); then
  echo "🛑 Stopping processes using the selected cameras: ${OWNER_PIDS[*]}"
  TERM_PIDS=("${OWNER_PIDS[@]}")
  as_root kill -TERM "${TERM_PIDS[@]}" 2>/dev/null || true
  for attempt in {1..10}; do
    sleep 0.3
    mapfile -t OWNER_PIDS < <(camera_owners)
    (( ${#OWNER_PIDS[@]} > 0 )) || break
  done
  for pid in "${OWNER_PIDS[@]}"; do
    for terminated_pid in "${TERM_PIDS[@]}"; do
      if [[ "$pid" == "$terminated_pid" ]]; then
        echo "🛑 Force-stopping camera process: $pid"
        as_root kill -KILL "$pid" 2>/dev/null || true
      fi
    done
  done
  sleep 0.5
fi
mapfile -t OWNER_PIDS < <(camera_owners)
if (( ${#OWNER_PIDS[@]} > 0 )); then
  echo "❌ Cameras are still busy (PIDs: ${OWNER_PIDS[*]}). Check for another restarting camera service." >&2
  exit 1
fi

# Start RTSP server if not running
if ! pgrep -f "mediamtx" >/dev/null && ! pgrep -f "rtsp-simple-server" >/dev/null; then
  echo "📡 Starting RTSP server..."
  as_root systemctl start mediamtx || as_root systemctl start rtsp-simple-server
  sleep 2
fi

for idx in "${SELECTED_INDICES[@]}"; do
  SELECTED_DEVICE=${REALCAM_DEVICES[$idx]}
  RTSP_PATH=${REALCAM_PATHS[$idx]}
  RTSP_URL="rtsp://localhost:${BASE_RTSP_PORT}/${RTSP_PATH}"
  echo "🚀 Starting $SELECTED_DEVICE → $RTSP_URL"
  echo "   View from another PC: rtsp://${HOST_IP}:${BASE_RTSP_PORT}/${RTSP_PATH}"
  ffmpeg \
    -hide_banner -nostdin \
    -f v4l2 -input_format "${REALCAM_FORMATS[$idx]}" -video_size "${WIDTH}x${HEIGHT}" -framerate "${FPS}" -i "${SELECTED_DEVICE}" \
    -pix_fmt yuv420p \
    -c:v libx264 -preset ultrafast -tune zerolatency -g $((FPS*2)) -b:v "${BITRATE}" \
    -bsf:v h264_mp4toannexb \
    -f rtsp -rtsp_transport tcp "${RTSP_URL}" &
  STREAM_PIDS+=("$!")
done

echo "Press Ctrl+C to stop all streams."
while true; do
  for pid in "${STREAM_PIDS[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      status=0
      wait "$pid" || status=$?
      echo "❌ A camera stream stopped; stopping the remaining streams." >&2
      (( status != 0 )) || status=1
      exit "$status"
    fi
  done
  sleep 0.5
done

