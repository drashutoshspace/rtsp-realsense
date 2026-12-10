#!/usr/bin/env python3
"""Publish and recover original RealSense Z16 samples over lossless H.264/RTSP."""

import argparse
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
import zlib

try:
    import numpy as np
except ModuleNotFoundError:
    print(
        f"NumPy is missing from {sys.executable}. Install it in this Python environment:\n"
        f"  {sys.executable} -m pip install numpy\n"
        "Or select a Python interpreter that already has NumPy installed.",
        file=sys.stderr,
    )
    raise SystemExit(1)


MAGIC = b"RSDEPTH1"
HEADER = struct.Struct("!8sII")
HEADER_BYTES = 1024


def header_rows(wire_width):
    """Reserve at least 1 KiB, rounded up to an even number of luma rows."""
    return 2 * math.ceil(HEADER_BYTES / (2 * wire_width))


def wire_size(width, height):
    if width <= 0 or height <= 0 or height % 2:
        raise ValueError("Depth width must be positive and height must be positive and even")
    return width * 2, height + header_rows(width * 2)


def pack_depth(depth, metadata):
    """Store low/high bytes side by side in Y; U/V carry no measurement data."""
    if depth.ndim != 2 or depth.dtype.kind != "u" or depth.dtype.itemsize != 2:
        raise ValueError("Expected a two-dimensional uint16 depth image")
    height, width = depth.shape
    wire_width, wire_height = wire_size(width, height)
    rows = header_rows(wire_width)
    y = np.zeros((wire_height, wire_width), dtype=np.uint8)
    y[rows:, :width] = depth & 255
    y[rows:, width:] = depth >> 8
    metadata = dict(metadata, width=width, height=height)
    encoded = json.dumps(metadata, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > rows * wire_width - HEADER.size:
        raise ValueError("Depth metadata exceeds the frame header capacity")
    checksum = zlib.crc32(y[rows:].tobytes(), zlib.crc32(encoded))
    header = HEADER.pack(MAGIC, len(encoded), checksum) + encoded
    y.reshape(-1)[:len(header)] = np.frombuffer(header, dtype=np.uint8)
    # Supply YUV directly: no RGB conversion or range scaling may touch these bytes.
    return y.tobytes() + bytes([128]) * (wire_width * wire_height // 2)


def unpack_depth(frame, wire_width, wire_height):
    if wire_width <= 0 or wire_width % 2 or wire_height <= 0 or wire_height % 2:
        raise ValueError("Invalid packed depth dimensions")
    if len(frame) != wire_width * wire_height * 3 // 2:
        raise ValueError("Incomplete YUV420 frame")
    rows = header_rows(wire_width)
    if wire_height <= rows:
        raise ValueError("Packed frame has no depth samples")
    magic, length, checksum = HEADER.unpack_from(frame)
    if magic != MAGIC or not 0 < length <= rows * wire_width - HEADER.size:
        raise ValueError("Not an RSDEPTH1 stream (or its header was changed)")
    encoded = frame[HEADER.size:HEADER.size + length]
    pixels = frame[rows * wire_width:wire_width * wire_height]
    if zlib.crc32(pixels, zlib.crc32(encoded)) != checksum:
        raise ValueError("Depth checksum failed; scaling, transcoding or corruption changed the samples")
    metadata = json.loads(encoded)
    width, height = wire_width // 2, wire_height - rows
    if metadata["width"] != width or metadata["height"] != height:
        raise ValueError("Depth metadata does not match the encoded dimensions")
    scale = metadata["depth_scale"]
    if not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0:
        raise ValueError("Invalid depth scale")
    y = np.frombuffer(pixels, dtype=np.uint8).reshape(height, wire_width)
    depth = y[:, :width].astype(np.uint16) | (y[:, width:].astype(np.uint16) << 8)
    return depth, metadata


def encoder_args(width, height, fps):
    wire_width, wire_height = wire_size(width, height)
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "rawvideo", "-pixel_format", "yuv420p",
        "-video_size", f"{wire_width}x{wire_height}", "-framerate", str(fps),
        "-i", "pipe:0", "-an", "-c:v", "libx264", "-preset", "ultrafast",
        "-tune", "zerolatency", "-qp", "0", "-g", str(fps), "-bf", "0",
        "-threads", "2", "-pix_fmt", "+yuv420p",
    ]


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            stream.close()


def write_all(stream, frame):
    remaining = memoryview(frame)
    while remaining:
        written = stream.write(remaining)
        if not written:
            raise BrokenPipeError("FFmpeg closed its input")
        remaining = remaining[written:]


def read_exact(stream, size):
    parts = bytearray()
    while len(parts) < size:
        chunk = stream.read(size - len(parts))
        if not chunk:
            if parts:
                raise RuntimeError("FFmpeg returned an incomplete frame")
            return None
        parts.extend(chunk)
    return parts


def receive_frames(url):
    """Yield (uint16_depth, metadata); zero samples mean invalid/missing depth."""
    transport = ["-rtsp_transport", "tcp", "-timeout", "5000000"]
    probe = subprocess.run(
        ["ffprobe", "-v", "error", *transport, "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,width,height,pix_fmt", "-of", "json", url],
        check=True, capture_output=True, text=True, timeout=15,
    )
    streams = json.loads(probe.stdout)["streams"]
    if not streams or streams[0]["codec_name"] != "h264" or streams[0]["pix_fmt"] != "yuv420p":
        raise ValueError("Expected lossless H.264 with yuv420p sample packing")
    width, height = streams[0]["width"], streams[0]["height"]
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *transport,
        "-hwaccel", "none", "-err_detect", "explode", "-c:v", "h264", "-i", url,
        "-map", "0:v:0", "-an", "-sn", "-pix_fmt", "+yuv420p",
        "-vsync", "0", "-f", "rawvideo", "pipe:1",
    ]
    decoder = subprocess.Popen(command, stdout=subprocess.PIPE, bufsize=0)
    try:
        while True:
            frame = read_exact(decoder.stdout, width * height * 3 // 2)
            if frame is None:
                if decoder.wait(timeout=5):
                    raise RuntimeError("Depth decoder stopped; check the publisher and RTSP URL")
                return
            yield unpack_depth(frame, width, height)
    finally:
        stop_process(decoder)


def publish(serial, url, width, height, fps):
    import pyrealsense2 as rs

    pipeline = rs.pipeline()
    config = rs.config()
    config.enable_device(serial)
    config.enable_stream(rs.stream.depth, width, height, rs.format.z16, fps)
    profile = pipeline.start(config)
    encoder = None
    try:
        intr = profile.get_stream(rs.stream.depth).as_video_stream_profile().get_intrinsics()
        calibration = {
            "fx": intr.fx, "fy": intr.fy, "ppx": intr.ppx, "ppy": intr.ppy,
            "model": str(intr.model), "coeffs": list(intr.coeffs),
        }
        encoder = subprocess.Popen(
            [*encoder_args(width, height, fps), "-f", "rtsp", "-rtsp_transport", "tcp", url],
            stdin=subprocess.PIPE, bufsize=0,
        )
        print(f"Depth camera {serial} -> {url} ({width}x{height} @ {fps}, lossless)", flush=True)
        while True:
            frame = pipeline.wait_for_frames(timeout_ms=5000).get_depth_frame()
            if not frame:
                continue
            metadata = {
                "serial": serial, "depth_scale": frame.get_units(), "intrinsics": calibration,
                "frame_number": frame.get_frame_number(), "timestamp_ms": frame.get_timestamp(),
                "timestamp_domain": str(frame.get_frame_timestamp_domain()),
            }
            write_all(encoder.stdin, pack_depth(np.asanyarray(frame.get_data()), metadata))
    finally:
        if encoder is not None:
            stop_process(encoder)
        pipeline.stop()


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def publisher_worker(*args):
    signal.signal(signal.SIGTERM, interrupt)
    try:
        publish(*args)
    except KeyboardInterrupt:
        pass
    except Exception as error:
        print(f"Depth camera {args[0]}: {error}", file=sys.stderr)
        raise SystemExit(1)


def load_paths(filename):
    paths = {}
    for line in Path(filename).read_text().splitlines():
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        if (len(fields) != 2 or not fields[0].isdigit()
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", fields[1])
                or fields[0] in paths or fields[1] in paths.values()):
            raise ValueError(f"Invalid or duplicate camera mapping: {line}")
        paths[fields[0]] = fields[1]
    return paths


def send(args):
    import pyrealsense2 as rs

    paths = load_paths(args.camera_paths)
    devices = [
        (device.get_info(rs.camera_info.serial_number), device.get_info(rs.camera_info.name))
        for device in rs.context().query_devices()
        if any(sensor.is_depth_sensor() for sensor in device.query_sensors())
    ]
    devices.sort()
    if not devices:
        raise RuntimeError("No RealSense depth cameras found")
    if args.serial:
        selected = [serial for serial, _ in devices if serial == args.serial]
        if not selected:
            raise ValueError(f"Depth camera {args.serial} is not connected")
    elif args.all:
        selected = [serial for serial, _ in devices]
    else:
        for index, (serial, name) in enumerate(devices):
            path = paths.get(serial, f"realsense-{serial}") + "-depth"
            print(f"[{index}] {name} serial={serial} path={path}")
        choice = input("Select camera to stream (index, or a/all): ").strip().lower()
        if choice in ("a", "all"):
            selected = [serial for serial, _ in devices]
        elif choice.isdigit() and int(choice) < len(devices):
            selected = [devices[int(choice)][0]]
        else:
            raise ValueError("Invalid camera selection")
    wire_size(args.width, args.height)
    workers = []
    try:
        for serial in selected:
            url = args.rtsp_base.rstrip("/") + "/" + paths.get(serial, f"realsense-{serial}") + "-depth"
            worker = multiprocessing.get_context("spawn").Process(
                target=publisher_worker, args=(serial, url, args.width, args.height, args.fps),
            )
            worker.start()
            workers.append(worker)
        print("Press Ctrl+C to stop depth streams.", flush=True)
        while True:
            if any(worker.exitcode is not None for worker in workers):
                raise RuntimeError("A depth publisher stopped; stopping the remaining depth streams")
            time.sleep(0.2)
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
        for worker in workers:
            worker.join(timeout=10)
            if worker.is_alive():
                worker.kill()
                worker.join()


def receive(args):
    frames = receive_frames(args.url)
    try:
        depth, metadata = next(frames)
        with Path(args.output).open("xb") as output:
            np.savez(output, depth=depth, metadata=json.dumps(metadata))
        x, y = depth.shape[1] // 2, depth.shape[0] // 2
        value = int(depth[y, x])
        distance = f"{value * metadata['depth_scale']:.4f} m" if value else "invalid depth"
        print(f"Saved {args.output}: {depth.shape}, uint16; centre ({x}, {y}) = {distance}")
    finally:
        frames.close()


def depth_intensity(depth, scale, max_depth):
    """Map metres to display brightness without modifying measurement samples."""
    return (np.clip(depth.astype(np.float64) * scale / max_depth, 0, 1) * 255).astype(np.uint8)


def view(args):
    try:
        import cv2
    except ImportError as error:
        raise RuntimeError(
            f"OpenCV is missing from {sys.executable}. Install the GUI package with "
            f"'{sys.executable} -m pip install opencv-python' (not opencv-python-headless)"
        ) from error
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise RuntimeError("The viewer needs a desktop display. Run it on your desktop computer, not a headless SSH session")
    title = "RealSense depth - move mouse to measure; Q/Esc to quit"
    cursor = [None, None]

    def mouse(event, x, y, flags, userdata):
        cursor[:] = [x, y]

    frames = receive_frames(args.url)
    try:
        cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
        cv2.setMouseCallback(title, mouse)
        for depth, metadata in frames:
            intensity = depth_intensity(depth, metadata["depth_scale"], args.max_depth)
            preview = cv2.applyColorMap(intensity, cv2.COLORMAP_JET)
            preview[depth == 0] = 0
            height, width = depth.shape
            x = width // 2 if cursor[0] is None else min(max(cursor[0], 0), width - 1)
            y = height // 2 if cursor[1] is None else min(max(cursor[1], 0), height - 1)
            sample = int(depth[y, x])
            distance = f"{sample * metadata['depth_scale']:.4f} m" if sample else "invalid depth"
            cv2.drawMarker(preview, (x, y), (255, 255, 255), cv2.MARKER_CROSS, 15, 1)
            labels = [f"({x}, {y}): {distance}", f"Display range: 0-{args.max_depth:g} m; black = invalid"]
            for index, label in enumerate(labels):
                origin = (10, 25 + index * 25)
                cv2.putText(preview, label, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
                cv2.putText(preview, label, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
            cv2.imshow(title, preview)
            if cv2.waitKey(1) & 0xFF in (27, ord("q"), ord("Q")):
                break
            if cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        frames.close()
        cv2.destroyAllWindows()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    sender = subcommands.add_parser("send", help="Publish selected depth cameras")
    selection = sender.add_mutually_exclusive_group()
    selection.add_argument("--serial", help="Physical camera serial number")
    selection.add_argument("--all", action="store_true", help="Publish all connected depth cameras")
    sender.add_argument("--camera-paths", default=str(Path(__file__).with_name("camera-paths.conf")))
    sender.add_argument("--rtsp-base", default="rtsp://127.0.0.1:8554")
    sender.add_argument("--width", type=int, default=640)
    sender.add_argument("--height", type=int, default=480)
    sender.add_argument("--fps", type=int, default=30)
    receiver = subcommands.add_parser("receive", help="Save one original depth frame and its metadata")
    receiver.add_argument("url")
    receiver.add_argument("--output", default="depth.npz", help="New .npz file (never overwritten)")
    viewer = subcommands.add_parser("view", help="View live depth and measure the pixel under the mouse")
    viewer.add_argument("url")
    viewer.add_argument("--max-depth", type=float, default=5.0, help="Display range in metres (default: 5)")
    args = parser.parse_args()
    for command in ("ffmpeg", "ffprobe") if args.command != "send" else ("ffmpeg",):
        if shutil.which(command) is None:
            parser.error(f"Missing command: {command}")
    if args.command == "send" and args.fps <= 0:
        parser.error("--fps must be positive")
    if args.command == "view" and (not math.isfinite(args.max_depth) or args.max_depth <= 0):
        parser.error("--max-depth must be positive and finite")
    signal.signal(signal.SIGTERM, interrupt)
    try:
        {"send": send, "receive": receive, "view": view}[args.command](args)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"Depth RTSP: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
