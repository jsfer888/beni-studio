import time
import unittest

from PIL import Image, ImageDraw

from core import protocol
from core.red_ball import FRAME_TIMEOUT, RedBallTracker, detect_ball
from core.voice_bridge import VoiceControl
from test_voice_bridge import Runtime


def image_with_ball(x):
    image = Image.new("RGB", (320, 240))
    if x is not None:
        ImageDraw.Draw(image).ellipse((x - 25, 95, x + 25, 145), fill="red")
    return image


class RedBallTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime()
        self.adapter = self.runtime.adapter
        self.adapter.state["preview"] = True
        self.adapter.robot_status_at = self.adapter.scheduler_status_at = time.monotonic()
        self.adapter.manual_base_steering = True
        self.control = VoiceControl(self.runtime)
        self.tracker = self.control.visual = RedBallTracker(self.control)

    def frame(self, x, age=0):
        self.adapter.latest_image = (time.monotonic() - age, image_with_ball(x))
        self.tracker.tick()

    def enable(self, x):
        self.frame(x)
        self.frame(x)
        self.tracker.set_enabled("tab", True)
        self.tracker.tick()

    def test_detects_red_ball_but_rejects_blank_and_stripe(self):
        box = detect_ball(image_with_ball(80))
        self.assertAlmostEqual(box[0] + box[2] / 2, 0.25, delta=0.02)
        image = image_with_ball(None)
        self.assertIsNone(detect_ball(image))
        ImageDraw.Draw(image).rectangle((0, 8, 320, 20), fill="red")
        self.assertIsNone(detect_ball(image))

    def test_turn_only_and_stop_on_loss(self):
        self.enable(75)
        axes = protocol.unpack_joystick(self.adapter.sent[-1])
        self.assertEqual(axes["forward"], 1000)
        self.assertLess(axes["turn"], 1000)
        self.frame(245)
        self.assertGreater(protocol.unpack_joystick(self.adapter.sent[-1])["turn"], 1000)
        self.frame(None)
        self.assertIsNone(self.tracker.owner)
        self.assertEqual(protocol.unpack_joystick(self.adapter.sent[-1])["turn"], 1000)

    def test_rejects_stale_frames_and_expires_lease(self):
        self.enable(75)
        self.frame(75, FRAME_TIMEOUT + 0.1)
        self.assertIsNone(self.tracker.owner)
        self.enable(75)
        self.tracker.lease = time.monotonic() - 1
        self.assertFalse(self.tracker.renew("tab"))
        self.tracker.tick()
        self.assertIsNone(self.tracker.owner)

    def test_idle_web_frames_do_not_override_and_manual_input_takes_over(self):
        self.enable(75)
        count = len(self.adapter.sent)
        self.control.send_web(protocol.build_joystick(), follow_posture=True)
        self.assertEqual(len(self.adapter.sent), count)
        self.control.send_web(protocol.build_joystick(turn=1200), follow_posture=True)
        self.assertIsNone(self.tracker.owner)
        self.assertEqual(protocol.unpack_joystick(self.adapter.sent[-1])["turn"], 1200)
