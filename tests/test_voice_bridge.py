import time
import threading
import unittest
import json
import urllib.request
import urllib.error
from core.voice_bridge import ControlBusy, VoiceControl, start_voice_server
from core import protocol


class Adapter:
    def __init__(self):
        self.sent = []
        self.state = {"connected": True, "robot_state": "Active", "hms": [],
                      "scheduler": {"mode": 1, "sub_mode": 0, "locked": False, "paused": False}}
        self.posture_frames = 1
        self.posture_inputs = 0
    def get_state(self): return self.state
    def send_joystick(self, bits):
        self.sent.append(bits)
        locked = bool(protocol.unpack_joystick(bits)["locked"])
        if locked != self.state["scheduler"]["locked"]:
            self.posture_inputs += 1
            if self.posture_inputs >= self.posture_frames:
                self.state["scheduler"]["locked"] = locked
                self.state["robot_state"] = "Released" if locked else "Active"
                self.posture_inputs = 0


class Runtime:
    def __init__(self): self.adapter = Adapter()
    def state(self): return self.adapter.get_state()


class VoiceTests(unittest.TestCase):
    def test_action_frames_and_pause_latch(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        for action, bit, count, value in (("jump", "jump", 10, 1), ("flip_forward", "flip", 9, 1),
                ("flip_backward", "flip", 9, 2), ("flip_left", "flip", 9, 3), ("flip_right", "flip", 9, 4)):
            with self.subTest(action=action):
                runtime.adapter.sent.clear()
                voice.call(action, {})
                self.assertEqual([protocol.unpack_joystick(b)[bit] for b in runtime.adapter.sent],
                                 [value] * count + [0])
        voice.call("pause", {})
        voice.call("pause", {})
        self.assertEqual(protocol.unpack_joystick(runtime.adapter.sent[-1])["paused"], 1)
        self.assertFalse(voice.send_web(protocol.build_joystick()))
        with self.assertRaises(ValueError):
            voice.call("move", {"direction": "forward"})
        voice.call("resume", {})
        self.assertEqual(protocol.unpack_joystick(runtime.adapter.sent[-1])["paused"], 0)

    def test_flags_gear_and_stand_from_released_state(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True, pitch_v2=True)
        voice.call("third_person", {"enabled": True})
        voice.call("pitch_stick", {"enabled": True})
        voice.call("gear_up", {})
        voice.call("gear_down", {})
        applied = protocol.unpack_joystick(runtime.adapter.sent[-1])
        self.assertEqual((applied["third_person"], applied["pitch_stick"], applied["max_speed"]), (1, 1, 0))
        voice.call("sit", {})
        self.assertEqual(protocol.unpack_joystick(runtime.adapter.sent[-1])["locked"], 1)
        runtime.adapter.state["scheduler"]["locked"] = True
        runtime.adapter.state["robot_state"] = "Released"
        voice.call("stand", {})
        self.assertEqual(protocol.unpack_joystick(runtime.adapter.sent[-1])["locked"], 0)

    def test_http_token_and_status(self):
        token = "a" * 32
        server = start_voice_server(VoiceControl(Runtime()), "127.0.0.1", 0, token)
        url = "http://127.0.0.1:%d/voice/tool" % server.server_address[1]
        try:
            body = json.dumps({"action": "status"}).encode()
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=2)
            self.assertEqual(error.exception.code, 401)
            request = urllib.request.Request(url, data=body, headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(request, timeout=2) as response:
                result = json.load(response)
            self.assertTrue(result["ok"])
            self.assertFalse(result["result"]["voice_motion_enabled"])
        finally:
            server.shutdown()
            server.server_close()

    def test_disabled_by_default(self):
        runtime = Runtime()
        with self.assertRaisesRegex(ValueError, "未启用"):
            VoiceControl(runtime).call("move", {"direction": "forward", "duration_ms": 100})
        self.assertEqual(runtime.adapter.sent, [])

    def test_timed_move_stops_and_preserves_session(self):
        for direction, expected in {
            "forward": (700, 1000), "backward": (1300, 1000),
            "left": (1000, 650), "right": (1000, 1350),
        }.items():
            with self.subTest(direction=direction):
                runtime = Runtime()
                voice = VoiceControl(runtime, allow_motion=True)
                voice.call("move", {"direction": direction, "duration_ms": 100})
                voice.thread.join(timeout=1)
                self.assertFalse(voice.active)
                self.assertGreaterEqual(len(runtime.adapter.sent), 2)
                first = protocol.unpack_joystick(runtime.adapter.sent[0])
                last = protocol.unpack_joystick(runtime.adapter.sent[-1])
                self.assertEqual((first["forward"], first["turn"]), expected)
                self.assertEqual((last["forward"], last["turn"]), (1000, 1000))
                trace = voice.status()["last_move"]
                self.assertEqual(trace["direction"], direction)
                self.assertEqual((trace["forward"], trace["turn"]), expected)
                self.assertEqual(trace["frames_submitted"], len(runtime.adapter.sent) - 1)

    def test_locked_and_duration_rejected(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        runtime.adapter.state["scheduler"]["locked"] = True
        with self.assertRaises(ValueError):
            voice.call("move", {"direction": "left", "duration_ms": 100})
        runtime.adapter.state["scheduler"]["locked"] = False
        with self.assertRaises(ValueError):
            voice.call("move", {"direction": "left", "duration_ms": 10001})
        self.assertEqual(runtime.adapter.sent, [])

    def test_voice_direction_does_not_inherit_automatic_jump(self):
        for previous, expected in ((0, 0), (1, 1), (2, 1)):
            with self.subTest(previous=previous):
                runtime = Runtime()
                voice = VoiceControl(runtime, allow_motion=True)
                runtime.adapter.state["scheduler"]["obstacle_avoidance_flags"] = 10
                voice.send_web(protocol.build_joystick(nav_flag=previous))
                runtime.adapter.sent.clear()
                voice.call("move", {"direction": "forward", "duration_ms": 100})
                voice.thread.join(timeout=1)
                self.assertFalse(voice.active)
                self.assertGreaterEqual(len(runtime.adapter.sent), 2)
                self.assertTrue(all(protocol.unpack_joystick(bits)["nav_flag"] == expected
                                    for bits in runtime.adapter.sent))
                trace = voice.status()["last_move"]
                self.assertEqual(trace["nav_flag"], expected)
                self.assertEqual(trace["obstacle_avoidance_flags_before"], 10)

    def test_default_direction_duration_is_two_seconds(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        try:
            result = voice.call("move", {"direction": "left"})
            self.assertEqual(result["duration_ms"], 2000)
            self.assertTrue(voice.active)
            self.assertGreater(voice.active_until - time.monotonic(), 1.7)
        finally:
            voice.stop()

    def test_ten_second_move_can_be_stopped_early(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        result = voice.call("move", {"direction": "right", "duration_ms": 10000})
        self.assertEqual(result["duration_ms"], 10000)
        self.assertTrue(voice.active)
        voice.call("stop", {})
        self.assertFalse(voice.active)
        self.assertEqual(protocol.unpack_joystick(runtime.adapter.sent[-1])["turn"], 1000)

    def test_new_adapter_receives_no_old_stop(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        voice.call("move", {"direction": "forward", "duration_ms": 500})
        runtime.adapter = Adapter()
        voice.stop()
        self.assertEqual(runtime.adapter.sent, [])

    def test_autonomous_interaction_explains_all_direction_refusals(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        runtime.adapter.state["scheduler"]["ego_active"] = True
        self.assertIn("自主互动", voice.status()["voice_move_blocker"])
        for direction in ("forward", "backward", "left", "right"):
            with self.subTest(direction=direction), self.assertRaisesRegex(ValueError, "自主互动"):
                voice.call("move", {"direction": direction})
        self.assertEqual(runtime.adapter.sent, [])
        runtime.adapter.state["scheduler"]["ego_active"] = False
        self.assertIsNone(voice.status()["voice_move_blocker"])

    def test_web_and_voice_cannot_mix_direction_inputs(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        neutral = protocol.build_joystick()
        self.assertIsNotNone(voice.send_web(
            protocol.build_joystick(turn=1200), follow_posture=True, source="tab-a"))
        self.assertIsNone(voice.send_web(neutral, follow_posture=True, source="tab-b"))
        with self.assertRaises(ControlBusy):
            voice.call("move", {"direction": "forward"})
        voice.send_web(neutral, follow_posture=True, source="tab-a")
        voice.call("move", {"direction": "backward"})
        self.assertIsNone(voice.send_web(neutral, follow_posture=True))
        with self.assertRaises(ControlBusy):
            voice.control_action("jump", {}, web=True)
        voice.control_action("pause", {}, web=True)
        self.assertFalse(voice.active)
        final = protocol.unpack_joystick(runtime.adapter.sent[-1])
        self.assertEqual((final["forward"], final["turn"], final["paused"]), (1000, 1000, 1))

    def test_posture_keeps_control_through_device_confirmation(self):
        runtime = Runtime()
        voice = VoiceControl(runtime, allow_motion=True)
        runtime.adapter.posture_frames = 15
        results = []
        thread = threading.Thread(target=lambda: results.append(voice.call("sit", {})))
        thread.start()
        try:
            deadline = time.monotonic() + 1
            while not runtime.adapter.sent and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(runtime.adapter.sent)
            self.assertIsNone(voice.send_web(protocol.build_joystick(), follow_posture=True))
            with self.assertRaises(ControlBusy):
                voice.control_action("stand", {}, web=True)
        finally:
            thread.join(timeout=3)
        self.assertTrue(results[0]["confirmed"])
        self.assertEqual(results[0]["robot_state"], "Released")
        self.assertGreaterEqual(len(runtime.adapter.sent), 15)
        sent = voice.send_web(protocol.build_joystick(), follow_posture=True)
        self.assertEqual(protocol.unpack_joystick(sent)["locked"], 1)


if __name__ == "__main__": unittest.main()
