#!/usr/bin/env bash
# Keep the three serial-bound RealSense RTSP publishers alive across hotplug.
set -Eeuo pipefail

CAMERA_CONFIG_FILE=${CAMERA_CONFIG_FILE:-/opt/rtsp-realsense/camera-paths.conf}
CAMERA_BY_ID_DIR=${CAMERA_BY_ID_DIR:-/dev/v4l/by-id}
V4L2_CTL_BIN=${V4L2_CTL_BIN:-v4l2-ctl}
FFMPEG_BIN=${FFMPEG_BIN:-ffmpeg}
RTSP_BASE_URL=${RTSP_BASE_URL:-rtsp://127.0.0.1:8554}
POLL_SECONDS=${POLL_SECONDS:-3}
RETRY_SECONDS=${RETRY_SECONDS:-5}

[[ -r "$CAMERA_CONFIG_FILE" ]] || { echo "Missing $CAMERA_CONFIG_FILE" >&2; exit 1; }
CAMERAS=()
declare -A known_serials=() known_paths=()
while read -r serial path; do
  [[ -n "$serial" && "$serial" != \#* ]] || continue
  if [[ ! "$serial" =~ ^[0-9]+$ || ! "$path" =~ ^[a-zA-Z0-9_-]+$ ||
        -n ${known_serials[$serial]:-} || -n ${known_paths[$path]:-} ]]; then
    echo "Invalid or duplicate camera mapping: $serial $path" >&2
    exit 1
  fi
  CAMERAS+=("$serial:$path")
  known_serials[$serial]=1
  known_paths[$path]=1
done < "$CAMERA_CONFIG_FILE"
(( ${#CAMERAS[@]} > 0 )) || { echo "No cameras configured" >&2; exit 1; }

declare -A stream_pids=()
declare -A stream_devices=()
declare -A stream_aliases=()
declare -A retry_at=()
declare -A missing_logged=()

find_rgb_device() {
  local serial=$1 alias target formats format
  for alias in "$CAMERA_BY_ID_DIR"/*_"$serial"-video-index*; do
    [[ -e "$alias" ]] || continue
    target=$(readlink -f "$alias") || continue
    formats=$($V4L2_CTL_BIN -d "$alias" --list-formats-ext 2>/dev/null) || continue
    if [[ "$formats" == *"'YUYV'"* ]]; then
      format=yuyv422
    elif [[ "$formats" == *"'MJPG'"* ]]; then
      format=mjpeg
    elif [[ "$formats" == *"'RGB3'"* ]]; then
      format=rgb24
    else
      continue
    fi
    printf '%s|%s|%s\n' "$alias" "$target" "$format"
    return 0
  done
  return 1
}

stop_stream() {
  local serial=$1 pid=${stream_pids[$1]:-}
  [[ -n "$pid" ]] || return 0
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
  fi
  wait "$pid" 2>/dev/null || true
  unset 'stream_pids[$serial]' 'stream_devices[$serial]' 'stream_aliases[$serial]'
}

cleanup() {
  for serial in "${!stream_pids[@]}"; do
    stop_stream "$serial"
  done
}
trap cleanup EXIT
trap 'exit 0' INT TERM

while true; do
  now=$(date +%s)
  for camera in "${CAMERAS[@]}"; do
    serial=${camera%%:*}
    path=${camera#*:}
    if [[ -n ${stream_pids[$serial]:-} ]]; then
      alias=${stream_aliases[$serial]}
      current_target=$(readlink -f "$alias" 2>/dev/null || true)
      if [[ -e "$alias" && "$current_target" == "${stream_devices[$serial]}" ]] &&
         kill -0 "${stream_pids[$serial]}" 2>/dev/null; then
        continue
      fi
      echo "Stream $path stopped or its camera disconnected; retrying"
      stop_stream "$serial"
    fi

    device_info=$(find_rgb_device "$serial" || true)
    target=''
    if [[ -n "$device_info" ]]; then
      IFS='|' read -r alias target format <<< "$device_info"
      unset 'missing_logged[$serial]'
    elif [[ -z ${missing_logged[$serial]:-} ]]; then
      echo "Waiting for camera $serial ($path)"
      missing_logged[$serial]=1
    fi

    [[ -n "$target" ]] || continue
    (( now >= ${retry_at[$serial]:-0} )) || continue
    echo "Starting $path from camera $serial ($alias)"
    "$FFMPEG_BIN" -hide_banner -nostdin -loglevel warning \
      -f v4l2 -input_format "$format" -video_size 1280x720 -framerate 30 \
      -i "$alias" -pix_fmt yuv420p \
      -c:v libx264 -preset ultrafast -tune zerolatency -g 60 -b:v 3000k \
      -bsf:v h264_mp4toannexb \
      -f rtsp -rtsp_transport tcp "$RTSP_BASE_URL/$path" &
    stream_pids[$serial]=$!
    stream_devices[$serial]=$target
    stream_aliases[$serial]=$alias
    retry_at[$serial]=$((now + RETRY_SECONDS))
  done
  sleep "$POLL_SECONDS"
done
