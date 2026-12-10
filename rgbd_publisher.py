#!/usr/bin/env python3
"""Capture one RealSense RGB-D pair and publish RGB by RTSP and lossless Z16 by TCP.

Only this process opens the USB camera. Requires matching pyrealsense2 bindings,
NumPy, and ffmpeg. The TCP Z16 protocol is documented in README.md.
"""
import argparse
import json
import logging
import queue
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib

import numpy as np
import pyrealsense2 as rs

LOG = logging.getLogger("rgbd_publisher")
MAGIC = b"RSD1"
PACKET_HEADER = struct.Struct("!4sII")


def put_latest(q, item):
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


class LatestDepth:
    def __init__(self):
        self.cv = threading.Condition()
        self.seq = 0
        self.item = None

    def publish(self, item):
        with self.cv:
            self.seq += 1
            self.item = item
            self.cv.notify_all()

    def next_after(self, last_seq, stop):
        with self.cv:
            self.cv.wait_for(lambda: self.seq > last_seq or stop.is_set(), timeout=1.0)
            if self.seq > last_seq:
                return self.seq, self.item
            return last_seq, None


class DepthTCP(threading.Thread):
    def __init__(self, host, port, latest, stop):
        super().__init__(name="depth-tcp", daemon=True)
        self.host, self.port, self.latest, self.stop = host, port, latest, stop
        self.server = None

    def run(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                self.server = s
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((self.host, self.port))
                s.listen(2)
                s.settimeout(0.5)
                LOG.info("Z16 TCP listening on %s:%d (one client at a time)", self.host, self.port)
                while not self.stop.is_set():
                    try:
                        conn, address = s.accept()
                    except socket.timeout:
                        continue
                    LOG.info("Depth receiver connected: %s", address)
                    with conn:
                        conn.settimeout(2.0)
                        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        last_seq = 0
                        try:
                            while not self.stop.is_set():
                                seq, item = self.latest.next_after(last_seq, self.stop)
                                if item is None:
                                    continue
                                last_seq = seq
                                depth, meta = item
                                compressed = zlib.compress(depth.tobytes(), level=1)
                                meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
                                conn.sendall(PACKET_HEADER.pack(MAGIC, len(meta_bytes), len(compressed)))
                                conn.sendall(meta_bytes)
                                conn.sendall(compressed)
                        except (OSError, ConnectionError) as ex:
                            LOG.info("Depth receiver disconnected: %s", ex)
        except OSError as ex:
            LOG.error("Depth TCP server failed on port %d: %s", self.port, ex)
            self.stop.set()


def color_writer(q, stop, path, fps, width, height, bitrate):
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-f", "rawvideo", "-pixel_format", "bgr24",
        "-video_size", f"{width}x{height}", "-framerate", str(fps),
        "-i", "pipe:0", "-an", "-pix_fmt", "yuv420p",
        "-c:v", "h264_nvenc", "-preset", "p3", "-tune", "ll",
        "-bf", "0", "-g", str(fps), "-b:v", f"{bitrate}k",
        "-f", "rtsp", "-rtsp_transport", "tcp", path,
    ]
    LOG.info("Starting FFmpeg RGB publisher: %s", path)
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, bufsize=0)
        while not stop.is_set():
            try:
                data = q.get(timeout=0.5)
            except queue.Empty:
                if process.poll() is not None:
                    raise RuntimeError(f"FFmpeg exited: {process.returncode}")
                continue
            if process.poll() is not None:
                raise RuntimeError(f"FFmpeg exited: {process.returncode}")
            # Raw unbuffered pipes can short-write; send the entire BGR frame.
            remaining = memoryview(data)
            while remaining:
                written = process.stdin.write(remaining)
                if not written:
                    raise BrokenPipeError("FFmpeg stdin returned a short/zero write")
                remaining = remaining[written:]
    except Exception as ex:
        if not stop.is_set():
            LOG.error("RGB publishing failed: %s", ex)
            stop.set()
    finally:
        if process is not None:
            if process.stdin:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def intrinsics_dict(profile):
    i = profile.as_video_stream_profile().get_intrinsics()
    return {"width": i.width, "height": i.height, "fx": i.fx, "fy": i.fy,
            "ppx": i.ppx, "ppy": i.ppy, "model": str(i.model), "coeffs": list(i.coeffs)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--serial", required=True, help="SDK serial, not ASIC serial")
    ap.add_argument("--path", required=True, help="RTSP stream path, e.g. realsense0")
    ap.add_argument("--depth-port", type=int, required=True)
    ap.add_argument("--bind", default="0.0.0.0", help="Bind TCP depth listener (trusted LAN only)")
    ap.add_argument("--rtsp-base", default="rtsp://127.0.0.1:8554")
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--rgb-width", type=int, default=None)
    ap.add_argument("--rgb-height", type=int, default=None)
    ap.add_argument("--depth-width", type=int, default=None)
    ap.add_argument("--depth-height", type=int, default=None)
    ap.add_argument("--bitrate-kbps", type=int, default=3000)
    ap.add_argument("--depth-only", action="store_true", help="No FFmpeg or RGB; diagnostics only")
    ap.add_argument("--seconds", type=int, default=0, help="Optional stop-after duration for testing")
    args = ap.parse_args()
    rgb_w = args.rgb_width if args.rgb_width is not None else args.width
    rgb_h = args.rgb_height if args.rgb_height is not None else args.height
    depth_w = args.depth_width if args.depth_width is not None else args.width
    depth_h = args.depth_height if args.depth_height is not None else args.height
    if min(rgb_w, rgb_h, depth_w, depth_h) <= 0 or rgb_w % 2 or rgb_h % 2:
        ap.error("Invalid dimensions (RGB dimensions must be positive/even)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not (1024 <= args.depth_port <= 65535):
        ap.error("depth port must be in 1024..65535")
    if not args.path.replace("_", "").replace("-", "").isalnum():
        ap.error("RTSP path must be alphanumeric, underscore or hyphen")

    stop = threading.Event()
    def request_stop(_signum, _frame):
        stop.set()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    cfg = rs.config()
    cfg.enable_device(args.serial)
    cfg.enable_stream(rs.stream.depth, depth_w, depth_h, rs.format.z16, args.fps)
    if not args.depth_only:
        cfg.enable_stream(rs.stream.color, rgb_w, rgb_h, rs.format.bgr8, args.fps)

    pipeline = rs.pipeline()
    started = False
    threads = []
    try:
        # No external FFmpeg/V4L2 camera handle: pyrealsense2 owns both streams.
        profile = pipeline.start(cfg)
        started = True
        scale = float(profile.get_device().first_depth_sensor().get_depth_scale())
        intrinsics = intrinsics_dict(profile.get_stream(rs.stream.depth))
        LOG.info("Opened %s RGB=%dx%d Depth=%dx%d @ %d Hz; depth scale=%g m/unit",
                 args.serial, rgb_w, rgb_h, depth_w, depth_h, args.fps, scale)

        latest = LatestDepth()
        server = DepthTCP(args.bind, args.depth_port, latest, stop)
        server.start()
        threads.append(server)

        if not args.depth_only:
            rgbq = queue.Queue(maxsize=1)
            url = f"{args.rtsp_base.rstrip('/')}/{args.path}"
            writer = threading.Thread(target=color_writer,
                args=(rgbq, stop, url, args.fps, rgb_w, rgb_h, args.bitrate_kbps),
                name="rgb-ffmpeg", daemon=True)
            writer.start()
            threads.append(writer)

        captured = 0
        since = time.monotonic()
        begin = since
        failures = 0
        while not stop.is_set():
            if args.seconds and time.monotonic() - begin >= args.seconds:
                break
            try:
                frames = pipeline.wait_for_frames(3000)
                depth_frame = frames.get_depth_frame()
                color_frame = frames.get_color_frame() if not args.depth_only else None
                if not depth_frame or (not args.depth_only and not color_frame):
                    raise RuntimeError("Missing depth or color frame")
            except Exception as ex:
                failures += 1
                LOG.warning("No RGB-D frames: %s (failure %d/3)", ex, failures)
                if failures >= 3:
                    raise RuntimeError("Repeated camera timeouts; restarting") from ex
                continue
            failures = 0
            depth = np.asanyarray(depth_frame.get_data()).copy()
            if depth.dtype != np.uint16:
                raise RuntimeError(f"Unexpected depth dtype {depth.dtype}")
            meta = {
                "sdk_serial": args.serial,
                "rtsp_path": args.path,
                "width": int(depth.shape[1]), "height": int(depth.shape[0]),
                "pixel_format": "Z16_LE", "compression": "zlib",
                "depth_scale_m": scale,
                "frame_number": int(depth_frame.get_frame_number()),
                "device_timestamp_ms": float(depth_frame.get_timestamp()),
                "timestamp_domain": str(depth_frame.get_frame_timestamp_domain()),
                "host_receive_time_ns": time.time_ns(),
                "intrinsics": intrinsics,
                "rgb_width": rgb_w, "rgb_height": rgb_h,
            }
            latest.publish((depth, meta))
            if not args.depth_only:
                color = np.asanyarray(color_frame.get_data())
                put_latest(rgbq, color.tobytes())
            captured += 1
            now = time.monotonic()
            if now - since >= 5:
                LOG.info("%s captured %.1f RGB-D frames/s", args.serial, captured / (now-since))
                since, captured = now, 0
    except Exception:
        LOG.exception("Camera process failed")
        return 1
    finally:
        stop.set()
        if started:
            try:
                pipeline.stop()
            except Exception:
                LOG.exception("Error stopping camera")
        for thread in threads:
            thread.join(timeout=3)
    LOG.info("Camera %s stopped", args.serial)
    return 0


if __name__ == "__main__":
    sys.exit(main())
