#!/usr/bin/env bash
# Deploy the four-camera RGB-D watchdog and restart its systemd service.
set -Eeuo pipefail

if (( EUID != 0 )); then
  echo "Run with sudo: sudo ./install-rgbd-service.sh" >&2
  exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install -d -o root -g root -m 755 /opt/rtsp-realsense
install -o root -g root -m 755 "$source_dir/camera-rgbd-watchdog.sh" /opt/rtsp-realsense/camera-rgbd-watchdog.sh
install -o root -g root -m 644 "$source_dir/camera-rgbd.conf" /opt/rtsp-realsense/camera-rgbd.conf
install -o root -g root -m 644 "$source_dir/rgbd_publisher.py" /opt/rtsp-realsense/rgbd_publisher.py
install -o root -g root -m 644 "$source_dir/realsense-rgbd-watchdog.service" /etc/systemd/system/realsense-rgbd-watchdog.service
systemctl daemon-reload
systemctl enable realsense-rgbd-watchdog.service
systemctl restart realsense-rgbd-watchdog.service
systemctl --no-pager --full status realsense-rgbd-watchdog.service
