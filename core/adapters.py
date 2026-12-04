"""机器人链路适配器。

MockAdapter：无需真机即可联调界面与协议位域。
OfficialAdapter：把官方 SDK 示例封装成 official_client.BeniClient 后即可接真机。
公开仓库只有文档，没有可运行的 SDK 示例，因此真机适配采用插件式接口。
"""

from __future__ import annotations

import importlib
import math
import os
import struct
import sys
import threading
import time
import zlib
from typing import Any, Dict, Iterator, List, Optional

from . import protocol

LOG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "control.log")


def _now() -> str:
    return time.strftime("%H:%M:%S")


class BaseAdapter:
    def __init__(self) -> None:
        self._logs: List[Dict[str, str]] = []
        self._log_history: List[Dict[str, str]] = []  # 持久历史，前端重连回放用
        self._log_seq = 0
        self._lock = threading.Lock()
        self.state: Dict[str, Any] = self._default_state()

    def _default_state(self) -> Dict[str, Any]:
        return {
            "connected": False,
            "phase": "idle",
            "ip": "",
            "sn": "",
            "session_id": "",
            "preview": False,
            "battery": 0,
            "robot_state": "未连接",
            "scheduler": {"mode": 0, "sub_mode": 0, "label": "未知", "locked": False, "paused": False},
            "velocity": 0.0,
            "trip_odom": 0.0,
            "obstacle_distance": None,
            "pitch": 0.0,
            "gimbal": 0.0,
            "roll": 0.0,
            "height": 0.0,
            "link": {"tcp": False, "webrtc": False, "datachannel": False, "video": False},
            "hms": [],
            "parameters": {"1": 4.0, "2": 120.0, "3": 2.0, "16": 0.5, "17": 0.025, "18": 0.0},
        }

    def log(self, level: str, message: str, source: str = "SDK") -> None:
        with self._lock:
            self._log_seq += 1
            entry = {"time": _now(), "level": level, "message": message,
                     "source": source, "seq": self._log_seq}
            self._logs.append(entry)
            if len(self._logs) > 300:
                self._logs = self._logs[-300:]
            self._log_history.append(entry)
            if len(self._log_history) > 300:
                self._log_history = self._log_history[-300:]
        # 落盘，服务重启/前端断线也不丢
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as handle:
                handle.write(f"{entry['time']} [{level}/{source}] {message}\n")
        except Exception:
            pass

    def pop_logs(self) -> List[Dict[str, str]]:
        with self._lock:
            logs = list(self._logs)
            self._logs.clear()
            return logs

    def peek_logs(self) -> List[Dict[str, str]]:
        """读取日志但不消费，供诊断接口使用，避免和 SSE pump 抢日志。"""
        with self._lock:
            return list(self._logs)

    def history_logs(self) -> List[Dict[str, str]]:
        """返回持久日志历史（含 seq），供前端重连时全量回放。"""
        with self._lock:
            return list(self._log_history)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def connect(self, config: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def disconnect(self) -> None:
        raise NotImplementedError

    def send_joystick(self, bits: int) -> None:
        raise NotImplementedError

    def set_mission(self, mission_id: int, sub_mode: int, mode_params: bytes) -> None:
        raise NotImplementedError

    def set_preview(self, enabled: bool) -> None:
        raise NotImplementedError

    def parameter(self, action: str, param_id: int, value: Optional[float] = None) -> Dict[str, Any]:
        raise NotImplementedError

    def query_hms(self) -> List[Dict[str, Any]]:
        return []

    def frame_iter(self) -> Iterator[bytes]:
        return iter(())


class MockAdapter(BaseAdapter):
    """本地仿真：用于验证 UI、摇杆位域、状态展示与视频链路。"""

    MODE_LABELS = {
        (1, 0): "相机 · 手动",
        (1, 1): "相机 · 聚焦",
        (1, 2): "相机 · 跟随",
        (3, 0): "宠物 · 待机",
        (3, 2): "宠物 · 回基站",
    }

    def __init__(self) -> None:
        super().__init__()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_bits = protocol.build_joystick()
        self._last_joystick_log = 0.0
        self._frame_index = 0

    def connect(self, config: Dict[str, Any]) -> Dict[str, Any]:
        self._stop.clear()
        self.state = self._default_state()
        self.state["ip"] = config.get("ip") or "192.168.1.1"
        self.state["sn"] = config.get("sn") or "BENI-SIM"
        self.state["connected"] = False
        self.state["phase"] = "connecting"
        self.log("info", "模拟模式启动：不会向真实机器人发送任何指令", "SIM")
        self.log("info", f"目标地址 {self.state['ip']}:1024（TCP + UDP）", "SIM")

        def stages():
            for delay, text in (
                (0.35, "TCP/TLS 1.3 外部 PSK 身份校验通过"),
                (0.70, "Zenoh SDP offer / answer 交换完成"),
                (1.05, "DTLS 指纹校验通过，WebRTC DataChannel 就绪"),
            ):
                time.sleep(delay if delay else 0)
                self.log("ok", text, "SIM")
            session = os.urandom(16)
            self.state["session_id"] = session.hex()
            self.state["link"] = {"tcp": True, "webrtc": True, "datachannel": True, "video": False}
            self.state["connected"] = True
            self.state["phase"] = "ready"
            self.state["robot_state"] = "Active"
            self.state["scheduler"] = {
                "mode": 1, "sub_mode": 0, "label": "相机 · 手动", "locked": False, "paused": False
            }
            self.state["battery"] = 78
            self.state["obstacle_distance"] = 164
            self.log("ok", f"取得 beni/session 连接 ID：{session.hex()[:16]}…", "SIM")
            self.log("ok", "控制会话已建立；可在右侧开启视频预览", "SIM")

        threading.Thread(target=stages, daemon=True).start()
        self._thread = threading.Thread(target=self._telemetry_loop, daemon=True)
        self._thread.start()
        return {"accepted": True, "mode": "simulation"}

    def _telemetry_loop(self) -> None:
        last = time.time()
        while not self._stop.wait(0.1):
            now = time.time()
            dt = min(now - last, 0.5)
            last = now
            if not self.state.get("connected"):
                continue
            with self._lock:
                joy = protocol.unpack_joystick(self._last_bits)
                max_speed = float(self.state["parameters"].get("1", 4.0))
                target = ((joy["forward"] - 1000) / 1000.0) * max_speed
                current = float(self.state["velocity"])
                self.state["velocity"] = current + (target - current) * min(1.0, dt * 4)
                self.state["trip_odom"] += abs(self.state["velocity"]) * dt
                self.state["obstacle_distance"] = max(
                    20, int((self.state["obstacle_distance"] or 164) - self.state["velocity"] * dt * 4)
                )
                self.state["gimbal"] = round((joy["gimbal_yaw"] - 1000) / 1000.0 * 90, 1)
                self.state["pitch"] = round((joy["pitch"] - 31) / 31.0 * 30, 1)
                self.state["battery"] = max(0, self.state["battery"] - dt * 0.002)
                self.state["height"] = round(joy["height"] * 0.1, 1)
                sched = self.state["scheduler"]
                sched["locked"] = bool(joy["locked"])
                sched["paused"] = bool(joy["paused"])
                self.state["robot_state"] = "Released" if joy["locked"] else "Active"

            if now - self._last_joystick_log > 1.2:
                self._last_joystick_log = now
                self.log(
                    "debug",
                    f"RcJoystick bits={self._last_bits} | 前进={joy['forward']} 转向={joy['turn']} 云台={joy['gimbal_yaw']}",
                    "SIM",
                )

    def disconnect(self) -> None:
        self._stop.set()
        self.log("warn", "模拟会话已断开", "SIM")
        self.state["connected"] = False
        self.state["phase"] = "idle"
        self.state["link"] = {"tcp": False, "webrtc": False, "datachannel": False, "video": False}
        self.state["session_id"] = ""
        self.state["preview"] = False

    def send_joystick(self, bits: int) -> None:
        self._last_bits = bits & 0xFFFFFFFFFFFFFFFF
        joy = protocol.unpack_joystick(self._last_bits)
        if joy["jump"] and time.time() - self._last_joystick_log > 0.4:
            self.log("action", "触发：普通跳跃（模拟）", "SIM")
        if joy["flip"]:
            names = {1: "前空翻", 2: "后空翻", 3: "左空翻", 4: "右空翻"}
            self.log("action", f"触发：{names.get(joy['flip'], '空翻')}（模拟）", "SIM")
            self._last_joystick_log = time.time()

    def set_mission(self, mission_id: int, sub_mode: int, mode_params: bytes) -> None:
        label = self.MODE_LABELS.get((mission_id, sub_mode), "自定义模式")
        self.log("info", f"模式切换请求 → mission={mission_id}, sub={sub_mode}, params={mode_params.hex()}", "SIM")
        time.sleep(0.15)
        self.state["scheduler"] = {
            "mode": mission_id,
            "sub_mode": sub_mode,
            "label": label,
            "locked": False,
            "paused": False,
        }
        self.log("ok", f"回执 result_code=0，当前模式：{label}", "SIM")

    def set_preview(self, enabled: bool) -> None:
        self.state["preview"] = bool(enabled)
        self.state["link"]["video"] = bool(enabled)
        self.log("ok", f"视频预览已{'开启' if enabled else '关闭'}（模拟 H.265 轨道）", "SIM")

    def parameter(self, action: str, param_id: int, value: Optional[float] = None) -> Dict[str, Any]:
        key = str(param_id)
        if action == "query":
            current = float(self.state["parameters"].get(key, 0.0))
            self.log("info", f"参数查询 id={param_id} → {current}", "SIM")
            return {"ret_code": 0, "param_id": param_id, "param_value": current}
        if action == "update":
            if value is None:
                raise ValueError("更新参数需要 value")
            self.state["parameters"][key] = float(value)
            self.log("ok", f"参数更新 id={param_id} → {value}，已持久化（模拟）", "SIM")
            return {"ret_code": 0, "param_id": param_id, "param_value": float(value)}
        raise ValueError("未知的 parameter action")

    def query_hms(self) -> List[Dict[str, Any]]:
        self.log("ok", "HMS 快照：无活跃故障（模拟）", "SIM")
        return []

    def frame_iter(self) -> Iterator[bytes]:
        """生成 PNG 帧（multipart/x-mixed-replace 同样可承载 PNG）。"""
        while True:
            frame = self._make_frame()
            self._frame_index += 1
            yield frame
            time.sleep(0.1)

    def _make_frame(self) -> bytes:
        w, h = 480, 270
        t = self._frame_index * 0.1
        rows = bytearray()
        for y in range(h):
            rows.append(0)  # PNG filter: None
            for x in range(w):
                horizon = h // 2 + int(math.sin(x / 70 + t) * 12)
                if y < horizon:
                    r, g, b = 18 + y // 12, 34 + y // 10, 54 + y // 8
                else:
                    r, g, b = 26, 45 + (y - horizon) // 8, 44
                # 移动扫描线
                scan_x = int((t * 90) % (w + 80)) - 40
                if abs(x - scan_x) < 2:
                    r, g, b = 60, 220, 200
                # 模拟机器人与地面参考线
                cx, cy = w // 2, int(h * 0.62)
                d = math.hypot(x - cx, y - cy)
                if 26 < d < 29:
                    r, g, b = 93, 204, 255
                if abs(y - int(h * 0.78)) < 1:
                    r, g, b = 70, 100, 110
                rows.extend((r, g, b))

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + chunk(b"IEND", b"")
        )


class OfficialAdapter(BaseAdapter):
    """把官方 SDK 示例封装为 official_client.BeniClient 后接入。

    BeniClient 需实现：connect(config)、disconnect()、send_joystick(bits)、
    set_mission(mission_id, sub_mode, mode_params)、set_preview(enabled)、
    parameter(action, param_id, value)、query_hms()、get_state()、
    pop_logs()、frame_iter()。frame_iter() 产出 JPEG/PNG 字节即可。
    """

    def __init__(self) -> None:
        super().__init__()
        self.client: Any = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def _load_client(self, config: Dict[str, Any]) -> Any:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if root not in sys.path:
            sys.path.insert(0, root)
        last_error: Optional[Exception] = None
        for module_name in ("official_client", "beni_sdk_client"):
            try:
                module = importlib.import_module(module_name)
                cls = getattr(module, "BeniClient", None)
                if cls:
                    return cls(config)
            except ModuleNotFoundError as exc:
                last_error = exc
                continue
        raise RuntimeError(
            "未找到官方 SDK 封装。请把示例 SDK 保存为项目根目录下的 official_client.py，"
            "并提供 BeniClient 类（见 core/adapters.py 注释中的接口清单）。"
            + (f" 详细错误：{last_error}" if last_error else "")
        )

    def connect(self, config: Dict[str, Any]) -> Dict[str, Any]:
        self.client = self._load_client(config)
        self.state["ip"] = config.get("ip", "")
        self.state["sn"] = config.get("sn", "")
        self.state["phase"] = "connecting"
        self.log("info", "正在通过 TLS 1.3 外部 PSK 连接机器人…", "SDK")
        self.client.connect(config)
        self.state["connected"] = True
        self.state["phase"] = "ready"
        self.log("ok", "SDK 链路已建立", "SDK")
        return {"accepted": True, "mode": "official"}

    def _sync(self) -> None:
        while not self._stop.wait(0.1):
            try:
                remote = self.client.get_state()
                if isinstance(remote, dict):
                    self.state.update(remote)
                for entry in self.client.pop_logs() or []:
                    self.log(
                        str(entry.get("level", "info")),
                        str(entry.get("message", "")),
                        str(entry.get("source", "SDK")),
                    )
            except Exception as exc:
                self.log("error", f"状态同步异常：{exc}", "SDK")
                break

    def disconnect(self) -> None:
        self._stop.set()
        if self.client:
            try:
                self.client.disconnect()
            except Exception as exc:
                self.log("error", f"断开异常：{exc}", "SDK")
        self.state["connected"] = False
        self.state["phase"] = "idle"
        self.log("warn", "SDK 会话已断开", "SDK")

    def send_joystick(self, bits: int) -> None:
        if self.client:
            self.client.send_joystick(bits)

    def set_mission(self, mission_id: int, sub_mode: int, mode_params: bytes) -> None:
        if self.client:
            self.client.set_mission(mission_id, sub_mode, mode_params)

    def set_preview(self, enabled: bool) -> None:
        if self.client:
            self.client.set_preview(enabled)

    def parameter(self, action: str, param_id: int, value: Optional[float] = None) -> Dict[str, Any]:
        if not self.client:
            raise RuntimeError("SDK 未连接")
        return self.client.parameter(action, param_id, value)

    def query_hms(self) -> List[Dict[str, Any]]:
        if not self.client:
            return []
        return self.client.query_hms() or []

    def frame_iter(self) -> Iterator[bytes]:
        if not self.client:
            return iter(())
        return self.client.frame_iter()

    def start_sync(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._sync, daemon=True)
        self._thread.start()


def create_adapter(mode: str) -> BaseAdapter:
    if mode == "simulation":
        return MockAdapter()
    if mode == "official":
        from .real_adapter import RealAdapter
        return RealAdapter()
    raise ValueError("mode 必须是 simulation 或 official")
