# RealSense RTSP streaming

Run `./stream-rtsp.sh`, then enter a camera index or `a` / `all` to stream every
detected RealSense RGB camera. The menu prints each camera's serial number and
stable RTSP path. The index is only a temporary menu choice; the URL is bound
to the physical camera's serial number and stays the same after reboots:

| Camera serial | RTSP path | VR view |
| --- | --- | --- |
| `346543061171` | `head_ur5e` | Rear/main |
| `235123071229` | `wrist_left_ur5e` | Side |
| `235123072981` | `wrist_right_ur5e` | Side |

For example, the rear camera publishes at
`rtsp://<this-pc-ip>:8554/head_ur5e`. A new, unlisted RealSense camera uses
`realsense-<serial>` until it is assigned a named path in `camera-paths.conf`.
Press Ctrl+C to stop all streams. Restart the streaming script after changing
its path mapping.

Before streaming, the script stops processes holding the selected cameras,
including owners of their depth/metadata nodes and USB devices. It may ask for
your sudo password to find and stop processes belonging to another user.

If an owner belongs to a `realsense@...service` system service, the script stops
that specific service and temporarily masks it so the Zenoh watchdog cannot
restart it during streaming. The mask is removed when the script exits. Other
camera services and the watchdog keep running. If the script is forcibly killed
with SIGKILL, remove any leftover mask with
`sudo systemctl unmask --runtime realsense@<name>.service` (or reboot).

Dependencies: `ffmpeg`, `v4l-utils`, `psmisc` (provides `fuser`), and `sudo`, plus
a running MediaMTX / rtsp-simple-server installation. On Ubuntu/Debian, install
the command-line tools with `sudo apt-get install ffmpeg v4l-utils psmisc sudo`.

## Original depth values over RTSP

Use `./stream-depth-rtsp.sh` for original 16-bit depth samples used for distance
measurements. It offers a camera menu and uses the same serial mapping, with
`-depth` appended to each path. The rear camera publishes at
`rtsp://<this-pc-ip>:8554/head_ur5e-depth`.

The sender requires Python 3, `numpy`, `pyrealsense2`, FFmpeg with `libx264`, and
an already running MediaMTX server. The receiver requires Python 3, `numpy`,
`ffmpeg`, and `ffprobe`; it does not need the RealSense SDK. Activate your
RealSense environment with `source ./source_realsense.sh` if necessary.

On this machine, `/usr/bin/python3` already has NumPy, OpenCV, and the RealSense
SDK. The virtual environment activated by `source_realsense.sh` has the SDK but
lacks NumPy and OpenCV. To use the installed system packages even while that
environment is active:

```bash
PYTHON_BIN=/usr/bin/python3 ./stream-depth-rtsp.sh
```

On another machine, install NumPy into the Python environment you use to run
the receiver. The live viewer also needs OpenCV with GUI support:

```bash
python3 -m pip install numpy opencv-python
```

```bash
# Interactive selection, or select a camera explicitly:
./stream-depth-rtsp.sh
./stream-depth-rtsp.sh --serial 346543061171
./stream-depth-rtsp.sh --all

# Optional capture size, frame rate, and publisher destination:
./stream-depth-rtsp.sh --serial 346543061171 --width 640 --height 480 --fps 30 \
  --rtsp-base rtsp://127.0.0.1:8554

# On the receiving machine, save one frame and its metadata (new file only):
python3 depth_rtsp.py receive 'rtsp://<camera-pc-ip>:8554/head_ur5e-depth' \
  --output depth.npz
```

### View live depth

Run the viewer in a second terminal on a computer with a desktop display:

```bash
# On this camera PC (system Python already has the required packages):
/usr/bin/python3 depth_rtsp.py view rtsp://127.0.0.1:8554/head_ur5e-depth

# On another computer, copy depth_rtsp.py there and replace <camera-pc-ip>:
python3 depth_rtsp.py view 'rtsp://<camera-pc-ip>:8554/head_ur5e-depth' --max-depth 5
```

The viewer reconstructs the original depth and colorizes it for display. Move
the mouse over the image to read that pixel's measured depth in metres. Black
pixels have no valid depth. The display saturates at `--max-depth` metres;
this setting does not limit or change the measurements. Press Q or Esc, or
close the window, to quit. VLC and ffplay display the packed transport bytes
rather than this reconstructed depth view. A headless OpenCV package cannot
open the viewer window.

Supported capture profiles depend on the camera; the default is 640x480 at
30 FPS. Stop applications using the depth sensor before starting the sender.
This launcher does not stop services or take cameras away from other programs.
The RGB-only boot watchdog does not launch depth streams. You can try depth
alongside an existing RGB publisher when the SDK backend permits separate
sensor access. Do not start `stream-rtsp.sh` while depth is running: its camera
takeover logic stops owners of sibling depth nodes too. These separate RGB and
depth publishers do not provide synchronized or color-aligned frames.

Load the received measurement image:

```python
import json
import numpy as np

with np.load("depth.npz", allow_pickle=False) as capture:
    depth = capture["depth"]                # H x W uint16, original Z16 samples
    metadata = json.loads(capture["metadata"].item())
metres = depth.astype(np.float64) * metadata["depth_scale"]
valid = depth != 0                          # zero means no valid depth
```

For continuous processing, copy `depth_rtsp.py` to the receiver and use:

```python
from contextlib import closing
from depth_rtsp import receive_frames

with closing(receive_frames("rtsp://<camera-pc-ip>:8554/head_ur5e-depth")) as frames:
    for depth, metadata in frames:
        # Example: distance along the depth camera's Z axis at pixel (320, 240).
        value = int(depth[240, 320])
        if value:
            print(value * metadata["depth_scale"], "metres")
```

FFmpeg transports a custom `RSDEPTH1` representation: each sample's low and
high bytes occupy separate halves of the luma plane. Header rows contain the
depth scale, camera serial, intrinsics, SDK frame number, timestamp and its
clock domain. A CRC32 checks the metadata and sample bytes. The sender supplies
YUV bytes directly and uses `libx264 -qp 0` for lossless encoding over RTSP/TCP.
The receiver rejects frames whose checksum fails. SDK timestamps are included
in the header; the video presentation timestamps use the nominal frame rate.

Use the matching receiver for measurements. Standard video players display
the packed bytes; RGB conversion, scaling, hardware decoding, or transcoding
can alter or discard them. Lossless H.264 needs a software decoder supporting
its High 4:4:4 Predictive profile, even though the packed pixels use YUV420.
Bandwidth varies with the scene and can greatly exceed the RGB stream's
3 Mbit/s. There is no lossy bitrate cap. Keep the original depth coordinate
system when using the embedded intrinsics; alignment to RGB requires the
camera extrinsics and a separate alignment step.

Verify sample preservation without opening cameras:

```bash
python3 -m unittest -v test_depth_rtsp.py
```

The tests cover all 65,536 possible depth values, corrupted frames, lossless
FFmpeg encoding/decoding, and a loopback RTSP round trip when MediaMTX is
installed. The test server binds an ephemeral localhost port.

## RGB-D cameras at boot

The active `realsense-rgbd-watchdog.service` publishes RGB over RTSP and Z16
depth over TCP. `camera-rgbd.conf` assigns stable SDK serials to the paths:

| SDK serial | RGB RTSP path | Depth TCP port |
| --- | --- | --- |
| `336222301245` | `head_ur5e` | `8760` |
| `230322271562` | `wrist_left_ur5e` | `8761` |
| `230322270462` | `wrist_right_ur5e` | `8762` |
| `244422300930` (D455F) | `aux_d455f` | `8763` |

Run `sudo ./install-rgbd-service.sh` to copy the four-camera config, publisher,
and watchdog into `/opt/rtsp-realsense`, install the systemd unit, and restart
it. The watchdog retries each camera independently after a disconnect. The
D455F uses 848×480 RGB and depth at 30 FPS. Its mode was tested with the
current camera before adding it to the service.

Check active streams with `systemctl status realsense-rgbd-watchdog` and
`journalctl -u realsense-rgbd-watchdog -f`. RTSP consumers can probe
`rtsp://<this-pc-ip>:8554/aux_d455f` with `ffprobe` or `ffplay`.
The earlier V4L2-only `realsense-rtsp-watchdog.service` is not the active
service on this PC.
