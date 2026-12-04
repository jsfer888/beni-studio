"""小智专用、带令牌的有限控制入口；不暴露中台配对凭据。"""
from __future__ import annotations

import hmac
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import protocol

FLIPS = {"flip_forward": 1, "flip_backward": 2, "flip_left": 3, "flip_right": 4}
VOICE_ACTIONS = {*FLIPS, "jump", "stand", "sit", "pause", "resume", "third_person",
                 "pitch_stick", "gear_up", "gear_down"}
POSTURE_TIMEOUT = 2.5
WEB_INPUT_TIMEOUT = 0.5
VOICE_MOVE_DEFAULT_MS = 2000
VOICE_MOVE_MAX_MS = 10000
VOICE_MOVE_AXES = {
    "forward": {"forward": 700},
    "backward": {"forward": 1300},
    "left": {"turn": 650},
    "right": {"turn": 1350},
}


class ControlBusy(ValueError):
    pass


class VoiceControl:
    def __init__(self, runtime, *, allow_motion=False, pitch_v2=False):
        self.runtime = runtime
        self.allow_motion = allow_motion
        self.lock = threading.Lock()
        self.priority_lock = threading.Lock()
        self.interrupt = threading.Event()
        self.stop_event = threading.Event()
        self.thread = None
        self.active_until = 0.0
        self.stop_latched = False
        self.pause_latched = False
        self.pitch_v2 = pitch_v2
        self._last_web_bits = None
        self._voice_flags = {}
        self._web_active_until = 0.0
        self._web_owner = None
        self._last_move = None
        self.visual = None

    @property
    def active(self):
        return bool(self.thread and self.thread.is_alive())

    def status(self):
        state = self.runtime.state()
        return {key: state.get(key) for key in (
            "connected", "mode", "battery", "robot_state", "scheduler", "preview", "hms",
        )} | {"voice_motion_enabled": self.allow_motion, "voice_moving": self.active,
              "voice_move_blocker": self._voice_move_blocker(state), "last_move": self._last_move}

    @staticmethod
    def _manual_blocker(state, *, spotlight=False):
        sched = state.get("scheduler") or {}
        if not state.get("connected"):
            return "机器人未连接"
        if state.get("hms") or state.get("abnormal_flags"):
            return "机器人上报故障，请查看 HMS 和机身状态"
        if sched.get("paused", True):
            return "机器人处于暂停状态或尚未上报调度状态"
        if sched.get("locked", True) or state.get("robot_state") != "Active":
            return "机器人尚未起身，请等机身进入 Active 状态"
        if sched.get("ego_active"):
            return "机器人正在自主互动，请退出自主互动后再试"
        if sched.get("mode") != 1 or sched.get("sub_mode") not in ((0, 1) if spotlight else (0,)):
            return "请切换到相机手动或聚焦模式" if spotlight else "请切换到相机手动模式"
        return None

    def _voice_move_blocker(self, state, *, browser=False):
        if not self.allow_motion and not browser:
            return "中台语音移动未启用"
        if self.pause_latched:
            return "中台急停已锁定，请先解除急停"
        return self._manual_blocker(state)

    def _ready(self, adapter, *, spotlight=False):
        return (self.runtime.adapter is adapter
                and self._manual_blocker(adapter.get_state(), spotlight=spotlight) is None)

    @contextmanager
    def command(self, *, priority=False):
        if priority:
            with self.priority_lock:
                self.interrupt.set()
                try:
                    with self.lock:
                        if self.visual:
                            self.visual.cancel("控制已被接管")
                        self.stop()
                        self._web_active_until = 0.0
                        yield
                finally:
                    self.interrupt.clear()
            return
        if not self.lock.acquire(blocking=False):
            raise ControlBusy("控制正由另一项动作占用，请在结束后重新发出指令")
        try:
            if self.interrupt.is_set() or self.active or time.monotonic() < self._web_active_until:
                raise ControlBusy("控制正由另一项动作或网页摇杆占用，请先结束当前输入")
            if self.visual:
                self.visual.cancel("控制已被接管")
            yield
        finally:
            self.lock.release()

    @contextmanager
    def change_session(self):
        with self.command(priority=True):
            self.stop_latched = False
            self.pause_latched = False
            self._last_web_bits = None
            self._voice_flags.clear()
            self._last_move = None
            yield

    def send_web(self, bits, *, follow_posture=False, source=None):
        if not self.lock.acquire(blocking=False):
            return None
        try:
            if self.interrupt.is_set() or self.active or self.stop_latched or self.pause_latched:
                return None
            if time.monotonic() < self._web_active_until and self._web_owner != source:
                return None
            web = protocol.unpack_joystick(bits)
            movement = (web["forward"], web["turn"], web["gimbal_yaw"], web["pitch"]) != (1000, 1000, 1000, 31)
            if self.visual and self.visual.owner is not None:
                if follow_posture and not movement:
                    return bits
                self.visual.cancel("网页手动接管")
            if follow_posture:
                adapter = self.runtime.adapter
                state = adapter.get_state()
                scheduler = state.get("scheduler") or {}
                if not state.get("connected") or "locked" not in scheduler:
                    return None
                self._web_active_until = time.monotonic() + WEB_INPUT_TIMEOUT if movement else 0.0
                self._web_owner = source
                for key in ("jump", "flip", "paused", "locked", "max_speed", "third_person", "pitch_stick"):
                    web.pop(key)
                bits = protocol.build_joystick(**(web | self._flags(adapter)))
            else:
                protocol.encode_joystick(bits)
            if self.runtime.adapter.send_joystick(bits) is False:
                raise ConnectionError("摇杆发送未确认，请查看中台 SDK 日志")
            self._last_web_bits = bits
            if not follow_posture:
                self._voice_flags.clear()
            return bits
        finally:
            self.lock.release()

    def _flags(self, adapter, **overrides):
        state = adapter.get_state()
        scheduler = state.get("scheduler") or {}
        previous = protocol.unpack_joystick(self._last_web_bits) if self._last_web_bits is not None else {}
        flags = {key: previous[key] for key in ("max_speed", "nav_flag", "third_person", "pitch_stick")
                 if key in previous}
        flags.update(self._voice_flags)
        flags.update(locked=scheduler.get("locked", True),
                     paused=self.pause_latched or scheduler.get("paused", False),
                     no_liveview=not state.get("preview", False))
        return flags | overrides

    def control_action(self, action, args, *, web=False):
        if action in ("stand", "sit"):
            return self.set_posture(action)
        if not isinstance(action, str) or action not in VOICE_ACTIONS:
            raise ValueError("不支持的控制动作")
        toggle = web and "enabled" not in args
        if action in ("third_person", "pitch_stick") and not toggle and type(args.get("enabled")) is not bool:
            raise ValueError("enabled 必须是布尔值")
        with self.command(priority=action == "pause"):
            adapter = self.runtime.adapter
            state = adapter.get_state()
            scheduler = state.get("scheduler") or {}
            if not state.get("connected") or "locked" not in scheduler or "paused" not in scheduler:
                raise ValueError("等待机器人连接及调度状态")
            stunt = action == "jump" or action in FLIPS
            if action not in ("pause", "resume") and self.pause_latched:
                raise ValueError("语音急停已锁定")
            if stunt or action in ("third_person", "pitch_stick", "gear_up", "gear_down"):
                blocker = self._manual_blocker(state, spotlight=stunt)
                if blocker:
                    raise ValueError(blocker)
            flags = self._flags(adapter)
            if action == "pause":
                self.pause_latched = True
                flags["paused"] = True
            elif action == "resume":
                flags["paused"] = False
            elif action in ("third_person", "pitch_stick"):
                enabled = not flags.get(action, False) if toggle else args["enabled"]
                if action == "pitch_stick" and enabled and not (self.pitch_v2 or web):
                    raise ValueError("确认固件支持俯仰杆量版本 2 后，再启用中台 PitchV2")
                self._voice_flags[action] = flags[action] = enabled
            elif action in ("gear_up", "gear_down"):
                step = 1 if action == "gear_up" else -1
                self._voice_flags["max_speed"] = flags["max_speed"] = max(0, min(3, flags.get("max_speed", 0) + step))

            frames = 11 if action == "jump" else 10 if stunt or action in ("pause", "resume") else 3
            for frame in range(frames):
                if action != "pause" and self.interrupt.is_set():
                    raise RuntimeError("控制输入已中断")
                if self.runtime.adapter is not adapter or not adapter.get_state().get("connected"):
                    raise RuntimeError("机器人连接已结束")
                if stunt and not self._ready(adapter, spotlight=True):
                    break
                adapter.send_joystick(protocol.build_joystick(
                    **flags, jump=action == "jump" and frame < 10,
                    flip=FLIPS.get(action, 0) if frame < 9 else 0,
                ))
                if frame + 1 < frames:
                    if action == "pause":
                        time.sleep(0.02)
                    else:
                        self.interrupt.wait(0.02)
            if action == "resume":
                self.pause_latched = False
                self.stop_latched = False
            result = {"accepted": True, "action": action, "meaning": "控制输入已提交，执行结果以设备状态为准"}
            if action in ("gear_up", "gear_down"):
                result["gear"] = flags["max_speed"]
            if action in ("third_person", "pitch_stick"):
                result["enabled"] = flags[action]
            return result

    def set_posture(self, action):
        if action not in ("stand", "sit"):
            raise ValueError("姿态动作必须是 stand 或 sit")
        locked = action == "sit"
        target = "Released" if locked else "Active"
        with self.command():
            adapter = self.runtime.adapter
            state = adapter.get_state()
            scheduler = state.get("scheduler") or {}
            if not state.get("connected") or "locked" not in scheduler or "paused" not in scheduler:
                raise ValueError("等待机器人连接及调度状态")
            if self.pause_latched or scheduler["paused"]:
                raise ValueError("暂停状态下无法请求姿态切换")
            if not locked and (state.get("hms") or state.get("abnormal_flags") or scheduler.get("ego_active")
                    or (scheduler.get("mode"), scheduler.get("sub_mode")) not in ((1, 0), (1, 1))
                    or state.get("robot_state") not in ("Released", "Active")):
                raise ValueError("需要无已知故障、未暂停且处于相机手动或聚焦模式")

            bits = protocol.build_joystick(**self._flags(adapter, locked=locked))
            deadline = time.monotonic() + POSTURE_TIMEOUT
            sent = False
            while True:
                state = adapter.get_state()
                scheduler = state.get("scheduler") or {}
                if self.runtime.adapter is not adapter or not state.get("connected"):
                    raise RuntimeError("机器人连接已结束")
                if self.interrupt.is_set() or scheduler.get("paused"):
                    raise RuntimeError("姿态输入已停止")
                if not locked and (state.get("hms") or state.get("abnormal_flags")):
                    raise RuntimeError("检测到设备故障，已停止起身输入")
                robot_state = state.get("robot_state")
                if robot_state == target and scheduler.get("locked") is locked:
                    meaning = "设备报告已释放驱动" if locked else "设备报告已起身"
                    return {"accepted": True, "confirmed": True, "action": action,
                            "robot_state": robot_state, "meaning": meaning}
                if sent and time.monotonic() >= deadline:
                    return {"accepted": True, "confirmed": False, "action": action,
                            "robot_state": robot_state, "meaning": "等待超时，设备尚未报告目标姿态状态"}
                adapter.send_joystick(bits)
                sent = True
                self.interrupt.wait(0.02)

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
        if self.thread and self.thread.is_alive():
            raise RuntimeError("移动发送线程尚未退出，拒绝新的移动")
        self.active_until = 0.0
        return {"stopped": True, "meaning": "已停止中台语音移动输入，实际停止以设备状态为准"}

    def call(self, action, args, *, browser=False):
        if action == "status":
            return self.status()
        if action == "stop":
            with self.command(priority=True):
                self.stop_latched = True
                adapter = self.runtime.adapter
                if adapter.get_state().get("connected"):
                    adapter.send_joystick(protocol.build_joystick(**self._flags(adapter)))
                return {"stopped": True, "meaning": "已停止中台控制输入，实际停止以设备状态为准"}
        if action == "preview":
            if type(args.get("enabled")) is not bool:
                raise ValueError("enabled 必须是布尔值")
            if not self.runtime.state().get("connected"):
                raise ValueError("机器人未连接")
            self.runtime.adapter.set_preview(args["enabled"])
            return {"preview": self.runtime.state().get("preview")}
        if not isinstance(action, str) or (action != "move" and action not in VOICE_ACTIONS):
            raise ValueError("不支持的语音工具")
        if not self.allow_motion and not browser:
            raise ValueError("中台语音移动未启用")
        if action in VOICE_ACTIONS:
            return self.control_action(action, args)
        direction = args.get("direction")
        duration = args.get("duration_ms", VOICE_MOVE_DEFAULT_MS)
        if not isinstance(direction, str) or direction not in VOICE_MOVE_AXES:
            raise ValueError("direction 无效")
        if type(duration) is not int or not 100 <= duration <= VOICE_MOVE_MAX_MS:
            raise ValueError(f"duration_ms 必须是 100..{VOICE_MOVE_MAX_MS} 的整数")
        with self.command():
            adapter = self.runtime.adapter
            blocker = self._voice_move_blocker(adapter.get_state(), browser=browser)
            if blocker:
                raise ValueError(blocker)
            self.stop_latched = False
            self.stop_event = threading.Event()
            event = self.stop_event
            self.active_until = time.monotonic() + duration / 1000
            flags = self._flags(adapter)
            # A directional voice request may retain obstacle avoidance, but
            # must not implicitly request the automatic-jump navigation level.
            flags["nav_flag"] = min(flags.get("nav_flag", 0), 1)
            axes = VOICE_MOVE_AXES[direction]
            if browser and "forward" in axes:
                # Same channel polarity as the dashboard's manual joystick.
                axes = {"forward": 2000 - axes["forward"]}
            bits = protocol.build_joystick(**axes, **flags)
            axes = protocol.unpack_joystick(bits)
            move = {
                "direction": direction, "duration_ms": duration,
                "forward": axes["forward"], "turn": axes["turn"], "nav_flag": axes["nav_flag"],
                "obstacle_avoidance_flags_before": (
                    adapter.get_state().get("scheduler") or {}
                ).get("obstacle_avoidance_flags"),
            }
            self._last_move = move

            def run():
                frames = 0
                try:
                    while (not event.is_set() and not self.interrupt.is_set()
                           and time.monotonic() < self.active_until and self._ready(adapter)):
                        if adapter.send_joystick(bits) is False:
                            break
                        frames += 1
                        event.wait(0.02)
                finally:
                    # 不向重连后的另一个会话发送旧任务的停止输入。
                    if self.runtime.adapter is adapter and self._ready(adapter):
                        adapter.send_joystick(protocol.build_joystick(
                            **self._flags(adapter, nav_flag=flags["nav_flag"])))
                    self._last_move = move | {
                        "frames_submitted": frames,
                        "obstacle_avoidance_flags_after": (
                            adapter.get_state().get("scheduler") or {}
                        ).get("obstacle_avoidance_flags"),
                    }
                    self.active_until = 0.0

            self.thread = threading.Thread(target=run, name="beni-voice-move", daemon=True)
            self.thread.start()
            return {"accepted": True, "direction": direction, "duration_ms": duration,
                    "meaning": "限时输入已受理，不代表已移动指定距离"}


def start_voice_server(controller, host, port, token):
    if len(token) < 32:
        raise ValueError("BENI_VOICE_TOKEN 至少 32 字符")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            status, result = 200, {}
            try:
                auth = self.headers.get("Authorization", "")
                if not hmac.compare_digest(auth, "Bearer " + token):
                    status = 401
                    raise ValueError("认证失败")
                if self.path != "/voice/tool":
                    status = 404
                    raise ValueError("不存在的接口")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError("请求长度无效")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not isinstance(body.get("arguments", {}), dict):
                    raise ValueError("请求格式无效")
                result = {"ok": True, "result": controller.call(body.get("action"), body.get("arguments", {}))}
            except Exception as exc:
                status = 409 if isinstance(exc, ControlBusy) else status if status != 200 else 400
                result = {"ok": False, "error": str(exc)}
            data = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="beni-voice-http", daemon=True).start()
    return server
