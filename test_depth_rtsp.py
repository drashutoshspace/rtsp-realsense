"""Verify measurement preservation without opening any camera devices."""

import io
from argparse import Namespace
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from depth_rtsp import (
    encoder_args, pack_depth, read_exact, receive_frames, stop_process, unpack_depth,
    wire_size, write_all,
    view,
)


class DepthTests(unittest.TestCase):
    def setUp(self):
        # Every possible Z16 sample, including zero, byte boundaries and 65535.
        self.depth = np.arange(65536, dtype=np.uint16).reshape(256, 256)
        self.metadata = {
            "serial": "123456", "depth_scale": 0.001, "frame_number": 42,
            "timestamp_ms": 1234.5, "timestamp_domain": "timestamp_domain.hardware_clock",
            "intrinsics": {"fx": 600.1, "fy": 601.2, "ppx": 128.0, "ppy": 128.0,
                           "model": "distortion.brown_conrady", "coeffs": [0.0] * 5},
        }
        self.wire_width, self.wire_height = wire_size(256, 256)

    def test_all_values_and_metadata(self):
        depth, metadata = unpack_depth(
            pack_depth(self.depth, self.metadata), self.wire_width, self.wire_height,
        )
        np.testing.assert_array_equal(depth, self.depth)
        self.assertEqual(depth.dtype, np.dtype("uint16"))
        self.assertEqual(metadata, dict(self.metadata, width=256, height=256))

    def test_changes_to_samples_or_metadata_are_rejected(self):
        for offset in (100, 30000):
            frame = bytearray(pack_depth(self.depth, self.metadata))
            frame[offset] ^= 1
            with self.assertRaisesRegex(ValueError, "checksum"):
                unpack_depth(frame, self.wire_width, self.wire_height)

    def test_wrong_stream_is_rejected(self):
        frame = bytes(len(pack_depth(self.depth, self.metadata)))
        with self.assertRaisesRegex(ValueError, "Not an RSDEPTH1"):
            unpack_depth(frame, self.wire_width, self.wire_height)

    def test_bad_dimensions_dtype_and_partial_reads(self):
        with self.assertRaises(ValueError):
            wire_size(640, 479)
        with self.assertRaises(ValueError):
            pack_depth(self.depth.astype(np.uint8), self.metadata)
        self.assertIsNone(read_exact(io.BytesIO(), 10))
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            read_exact(io.BytesIO(b"abc"), 10)

    def test_view_preserves_measurements_and_reads_mouse_pixel(self):
        original = self.depth.copy()
        closed = []

        def frames():
            try:
                yield self.depth, self.metadata
            finally:
                closed.append(True)

        cv2 = MagicMock()
        cv2.applyColorMap.side_effect = lambda image, palette: np.repeat(image[:, :, None], 3, axis=2)
        cv2.setMouseCallback.side_effect = lambda title, mouse: mouse(0, 255, 255, 0, None)
        cv2.waitKey.return_value = ord("q")
        with patch.dict("sys.modules", {"cv2": cv2}), patch.dict("os.environ", {"DISPLAY": ":test"}), \
                patch("depth_rtsp.receive_frames", return_value=frames()):
            view(Namespace(url="rtsp://test/depth", max_depth=5.0))
        labels = [call.args[1] for call in cv2.putText.call_args_list]
        # Even though the display clips to 5 m, the readout keeps the real value.
        self.assertIn("(255, 255): 65.5350 m", labels)
        preview = cv2.imshow.call_args.args[1]
        np.testing.assert_array_equal(preview[0, 0], [0, 0, 0])
        np.testing.assert_array_equal(self.depth, original)
        self.assertEqual(closed, [True])
        cv2.destroyAllWindows.assert_called_once()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg not installed")
    def test_lossless_h264_roundtrip(self):
        rng = np.random.default_rng(42)
        samples = [self.depth, 65535 - self.depth,
                   rng.integers(0, 65536, (256, 256), dtype=np.uint16)]
        original = b"".join(pack_depth(depth, self.metadata) for depth in samples)
        encoded = subprocess.run(
            [*encoder_args(256, 256, 30), "-f", "h264", "pipe:1"],
            input=original, capture_output=True, check=True, timeout=20,
        )
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0",
             "-pix_fmt", "+yuv420p", "-vsync", "0", "-f", "rawvideo", "pipe:1"],
            input=encoded.stdout, capture_output=True, check=True, timeout=20,
        )
        self.assertEqual(decoded.stdout, original)
        size = len(original) // len(samples)
        for index, depth in enumerate(samples):
            recovered, _ = unpack_depth(
                decoded.stdout[index * size:(index + 1) * size], self.wire_width, self.wire_height,
            )
            np.testing.assert_array_equal(recovered, depth)

    @unittest.skipUnless(
        all(shutil.which(command) for command in ("ffmpeg", "ffprobe", "mediamtx")),
        "FFmpeg, ffprobe and MediaMTX are needed for the local RTSP test",
    )
    def test_mediamtx_rtsp_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            config = Path(directory, "mediamtx.yml")
            config.write_text(
                f"logLevel: warn\nrtspAddress: 127.0.0.1:{port}\nrtspTransports: [tcp]\n"
                "rtmp: no\nhls: no\nwebrtc: no\nsrt: no\npaths:\n  all_others:\n"
            )
            with Path(directory, "server.log").open("w+") as log:
                server = subprocess.Popen(["mediamtx", str(config)], stdout=log, stderr=log)
                try:
                    for attempt in range(100):
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                                break
                        except OSError:
                            if server.poll() is not None:
                                log.seek(0)
                                self.fail(log.read())
                            time.sleep(0.05)
                    else:
                        self.fail("Test RTSP server did not start")
                    url = f"rtsp://127.0.0.1:{port}/depth-test"
                    publisher = subprocess.Popen(
                        [*encoder_args(256, 256, 30), "-f", "rtsp", "-rtsp_transport", "tcp", url],
                        stdin=subprocess.PIPE, bufsize=0,
                    )
                    stopped = threading.Event()
                    frame = pack_depth(self.depth, self.metadata)

                    def feed():
                        try:
                            while not stopped.is_set():
                                write_all(publisher.stdin, frame)
                                stopped.wait(1 / 30)
                        except (BrokenPipeError, ValueError):
                            pass

                    feeder = threading.Thread(target=feed, daemon=True)
                    feeder.start()
                    frames = receive_frames(url)
                    try:
                        # Allow the publisher to send its first frame before DESCRIBE.
                        time.sleep(0.5)
                        recovered, metadata = next(frames)
                        np.testing.assert_array_equal(recovered, self.depth)
                        self.assertEqual(metadata, dict(self.metadata, width=256, height=256))
                    finally:
                        frames.close()
                        stopped.set()
                        stop_process(publisher)
                        feeder.join(timeout=5)
                finally:
                    stop_process(server)


if __name__ == "__main__":
    unittest.main()
