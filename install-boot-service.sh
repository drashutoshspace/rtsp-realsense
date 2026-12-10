#!/usr/bin/env bash
# Install the all-users-accessible RTSP watchdog and give RTSP camera priority.
set -Eeuo pipefail

if (( EUID != 0 )); then
  echo "Run this installer with sudo: sudo ./install-boot-service.sh" >&2
  exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
for command in ffmpeg v4l2-ctl systemctl install; do
  command -v "$command" >/dev/null || { echo "Missing dependency: $command" >&2; exit 1; }
done
systemctl cat rtsp-simple-server.service >/dev/null
id shami >/dev/null
getent group plugdev >/dev/null

install -d -o root -g root -m 755 /opt/rtsp-realsense
install -o root -g root -m 755 "$source_dir/camera-watchdog.sh" /opt/rtsp-realsense/camera-watchdog.sh
install -o root -g root -m 644 "$source_dir/camera-paths.conf" /opt/rtsp-realsense/camera-paths.conf
install -o root -g root -m 644 "$source_dir/realsense-rtsp-watchdog.service" /etc/systemd/system/realsense-rtsp-watchdog.service
systemctl daemon-reload

# These existing services open the same V4L2 cameras. Disable them at boot so
# the RTSP publishers can own all three cameras continuously.
for unit in realsense-zenoh-watchdog.service \
            realsense@d405_a.service \
            realsense@d405_b.service \
            realsense@d456.service; do
  systemctl disable --now "$unit"
done

systemctl enable --now rtsp-simple-server.service
systemctl enable realsense-rtsp-watchdog.service
systemctl restart realsense-rtsp-watchdog.service
systemctl --no-pager --full status realsense-rtsp-watchdog.service
