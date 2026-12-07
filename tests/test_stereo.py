import asyncio
import io
from pathlib import Path
import struct
import tempfile
import time
import unittest

import av
from aiortc import RTCPeerConnection
import numpy as np
from PIL import Image

from core import h265, protocol, stereo
from core.slam_capture import SlamCapture


class StereoTests(unittest.TestCase):
    def test_dual_track_offer_and_mask(self):
        async def check_offer():
            h265.patch_aiortc_h265()
            pc = RTCPeerConnection()
            try:
                pc.createDataChannel("beni")
                for _ in range(2):
                    track = pc.addTransceiver("video", direction="recvonly")
                    track.setCodecPreferences(h265.preferred_h265_codecs())
                sdp = h265.receive_only_offer((await pc.createOffer()).sdp, 2)
                self.assertEqual(sdp.count("a=recvonly"), 2)
                self.assertEqual(sdp.count("H265/90000"), 2)
                self.assertNotIn("a=msid:", sdp)
            finally:
                await pc.close()

        asyncio.run(check_offer())
        _, fields = protocol.decode_envelope(
            protocol.encode_preview_request(1, 1, bytes(16), 1, stream_mask=3))
        self.assertEqual((fields[1], fields[5]), (2, 3))

    def test_point_disparity_and_texture_rejection(self):
        left = np.random.default_rng(2).integers(0, 255, (480, 640), dtype=np.uint8)
        right = np.roll(left, -24, axis=1)
        image = Image.fromarray(np.vstack((left, right)))
        self.assertEqual(stereo.point_disparity(image, 320, 240), 24)
        self.assertEqual(stereo.point_disparity(image, 40, 240), 24)
        with self.assertRaises(ValueError):
            stereo.point_disparity(image, 30, 240)
        with self.assertRaises(ValueError):
            stereo.point_disparity(Image.new("L", (640, 960)), 320, 240)

    def test_stereo_recording_preserves_device_timestamps(self):
        meta = b"MDSTEREOPAIRV1\0\1" + struct.pack("<BBIIQQQ", 1, 1, 14, 15, 120003, 120100, 123456789)
        escaped = bytearray()
        zeros = 0
        for byte in b"\x05\x32" + meta + b"\x80":
            if zeros == 2 and byte <= 3:
                escaped.append(3)
                zeros = 0
            escaped.append(byte)
            zeros = zeros + 1 if byte == 0 else 0
        timestamps = stereo.stereo_sei(b"\x00\x00\x00\x01\x4e\x01" + escaped)
        self.assertEqual(timestamps["left_mono_ns"], 120003)

        p = protocol
        ts = p.field_varint(1, 120005)
        imu = ts + b"".join(p.field_bytes(tag, struct.pack("<3f", 1, 2, 3)) for tag in (2, 3, 4))
        joints = ts + b"".join(p.field_bytes(tag, struct.pack("<7f", *range(7))) for tag in (2, 3))
        fields = p.field_varint(1, 1) + p.field_varint(2, 7)
        fields += p.field_bytes(3, imu) * 4 + p.field_bytes(4, imu) + p.field_bytes(5, joints)
        batch = p.decode_sensor_batch(p.encode_envelope(fields))
        self.assertEqual(len(batch["body_imu"]), 4)
        self.assertEqual(batch["joints"][0]["sample_ts_ns"], 120005)

        with tempfile.TemporaryDirectory() as directory:
            recording = SlamCapture(Path(directory), stereo=True)
            frame = av.VideoFrame(640, 960)
            frame.opaque = timestamps
            image_bytes = io.BytesIO()
            Image.new("L", (640, 960)).save(image_bytes, format="JPEG")
            recording.push_sensor(batch)
            recording.push(image_bytes.getvalue(), frame, time.monotonic(), {})
            recording.stop()
            recording.worker.join(5)
            self.assertIsNone(recording.error)
            self.assertEqual(recording.sensor_batches, 1)
            self.assertIn("120003", (recording.path / "frames.csv").read_text())
            self.assertIn("120005", (recording.path / "sensors.jsonl").read_text())
            with av.open(str(recording.path / "video.mkv")) as video:
                self.assertEqual(next(video.decode(video=0)).height, 960)
