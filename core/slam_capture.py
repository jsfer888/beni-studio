"""Record the existing preview JPEGs without a second video encode."""

import csv
import json
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from uuid import uuid4

import av


class SlamCapture:
    def __init__(self, root: Path, *, stereo=False):
        self.path = root / uuid4().hex[:12]
        self.path.mkdir(parents=True)
        self.frames = 0
        self.dropped = 0
        self.stereo = stereo
        self.sensor_batches = 0
        self.error = None
        self.queue = Queue(maxsize=32)
        self.stopping = Event()
        self.worker = Thread(target=self._write, name="beni-slam-capture", daemon=True)
        self.worker.start()

    def status(self):
        return {
            "folder": self.path.name,
            "active": self.worker.is_alive() and not self.stopping.is_set(),
            "finalizing": self.worker.is_alive() and self.stopping.is_set(),
            "frames": self.frames,
            "dropped": self.dropped,
            "error": self.error,
            "stereo": self.stereo,
            "sensor_batches": self.sensor_batches,
        }

    def stop(self):
        self.stopping.set()

    def push(self, image, frame, decoded_at, telemetry):
        self._enqueue((image, frame.width, frame.height, frame.pts,
                       frame.time_base, decoded_at, telemetry, frame.opaque if self.stereo else None))

    def push_sensor(self, batch):
        if self.stereo:
            self._enqueue(batch)

    def _enqueue(self, item):
        if self.stopping.is_set():
            return
        try:
            self.queue.put_nowait(item)
        except Full:
            self.dropped += 1

    def _write(self):
        try:
            self._write_video()
            if not self.frames:
                self.error = "录制期间未收到画面"
        except Exception as exc:
            self.error = f"录制失败：{exc}"
        finally:
            self.stopping.set()

    def _write_video(self):
        camera = None
        base = Fraction(1, 1000)
        fields = ("robot_received_at", "velocity", "trip_odom", "pitch", "roll", "gimbal", "height")
        stereo_fields = ("left_seq", "right_seq", "left_mono_ns", "right_mono_ns", "unix_ns") if self.stereo else ()
        with ExitStack() as stack:
            log = stack.enter_context((self.path / "frames.csv").open("w", newline="", encoding="utf-8"))
            sensor_log = stack.enter_context((self.path / "sensors.jsonl").open("w", encoding="utf-8")) if self.stereo else None
            rows = csv.writer(log)
            rows.writerow(("frame", "video_ms", "pts", "time_base", "decoded_at", *fields, *stereo_fields))
            with av.open(str(self.path / "video.mkv"), "w") as container:
                while True:
                    try:
                        item = self.queue.get(timeout=0.1)
                    except Empty:
                        if self.stopping.is_set():
                            break
                        continue
                    if isinstance(item, dict):
                        sensor_log.write(json.dumps(item) + "\n")
                        self.sensor_batches += 1
                        continue
                    image, width, height, pts, time_base, decoded_at, telemetry, metadata = item
                    if camera is None:
                        camera = (width, height)
                        start = decoded_at
                        source_start = pts * time_base if pts is not None and time_base else None
                        last_ms = -1
                        stream = container.add_mux_stream("mjpeg", rate=30,
                                                          width=width, height=height, time_base=base)
                    if (width, height) != camera:
                        raise ValueError("图传分辨率发生变化，请按新分辨率重新录制")
                    elapsed = decoded_at - start
                    if source_start is not None and pts is not None and time_base:
                        elapsed = pts * time_base - source_start
                    video_ms = max(last_ms + 1, round(elapsed * 1000))
                    packet = av.Packet(image)
                    packet.stream = stream
                    packet.time_base = base
                    packet.pts = packet.dts = video_ms
                    packet.is_keyframe = True
                    container.mux(packet)
                    rows.writerow((self.frames, video_ms, pts, time_base, decoded_at,
                                   *(telemetry.get(name) for name in fields),
                                   *((metadata or {}).get(name) for name in stereo_fields)))
                    self.frames += 1
                    last_ms = video_ms
