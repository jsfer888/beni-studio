"""Beni 控制中台本地服务（模拟模式仅需标准库）。

真机环境：Python 3.13+，先 pip install -r requirements.txt。
启动：python server.py
访问：http://127.0.0.1:8765
"""

from __future__ import annotations

import json
import math
import os
import queue
import socket
import subprocess
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit

from core import adapters, protocol
from core import speaker
from core import local_speech
from core.stereo import point_match
from core.voice_bridge import ControlBusy, VoiceControl, start_voice_server

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(ROOT, "static")
GESTURE_ASSETS = {
    "/vendor/gesture/vision_bundle.mjs": "application/javascript",
    "/vendor/gesture/gesture_recognizer.task": "application/octet-stream",
    **{
        f"/vendor/gesture/wasm/vision_wasm{suffix}_internal.{extension}": mime
        for suffix in ("", "_nosimd")
        for extension, mime in (("js", "application/javascript"), ("wasm", "application/wasm"))
    },
}
HOST = "127.0.0.1"
PORT = 8765


class Runtime:
    def __init__(self) -> None:
        self.adapter: adapters.BaseAdapter = adapters.MockAdapter()
        self.subscribers: list[queue.Queue] = []
        self.lock = threading.Lock()
        self.seq = 1
        self.config: Dict[str, Any] = {}
        self._placeholder: bytes | None = None
        self.last_error: str = ""
        self.last_error_trace: str = ""

    def next_seq(self) -> int:
        with self.lock:
            self.seq = (self.seq + 1) & 0xFFFFFFFF
            return self.seq or 1

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def broadcast(self, event: str, payload: Any) -> None:
        message = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        with self.lock:
            targets = list(self.subscribers)
        for q in targets:
            try:
                q.put_nowait(message)
            except queue.Full:
                pass

    def state(self) -> Dict[str, Any]:
        state = self.adapter.get_state()
        if not state.get("connected") or time.monotonic() - getattr(self.adapter, "power_status_at", 0) > 5:
            state.pop("power", None)
        state["mode"] = "simulation" if isinstance(self.adapter, adapters.MockAdapter) else "official"
        capture = getattr(self.adapter, "slam_capture", None)
        state["slam_capture"] = capture.status() if capture else None
        return state

    def placeholder_frame(self) -> bytes:
        if self._placeholder is None:
            self._placeholder = adapters.MockAdapter()._make_frame()
        return self._placeholder


RUNTIME = Runtime()
VOICE = VoiceControl(RUNTIME, allow_motion=os.environ.get("BENI_VOICE_ALLOW_MOTION") == "1",
                     pitch_v2=os.environ.get("BENI_VOICE_PITCH_V2") == "1")
SPEAKER_LOCK = threading.Lock()


def pump() -> None:
    """把适配器的状态与日志推送到前端。"""
    last_state = ""
    while True:
        try:
            state = RUNTIME.state()
            encoded = json.dumps(state, ensure_ascii=False, sort_keys=True)
            if encoded != last_state:
                last_state = encoded
                RUNTIME.broadcast("state", state)
            logs = RUNTIME.adapter.pop_logs()
            if logs:
                RUNTIME.broadcast("logs", logs)
        except Exception as exc:
            RUNTIME.adapter.log("error", f"状态泵异常：{exc}", "SYS")
        time.sleep(0.15)


class Handler(BaseHTTPRequestHandler):
    server_version = "BeniControl/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # 降低访问日志噪音；错误仍会输出
        if args and str(args[1]).startswith("5"):
            super().log_message(fmt, *args)

    # ---------------- 基础响应 ----------------

    def _send(self, status: int, body: bytes, content_type: str, extra_headers: Dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status)

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"JSON 解析失败：{exc}") from exc

    def _static(self, filename: str, content_type: str) -> None:
        path = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(path):
            self._error("文件不存在", 404)
            return
        with open(path, "rb") as handle:
            self._send(200, handle.read(), content_type)

    # ---------------- GET ----------------

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._static("index.html", "text/html; charset=utf-8")
        elif path == "/styles.css":
            self._static("styles.css", "text/css; charset=utf-8")
        elif path == "/pet-home.webp":
            self._static("pet-home.webp", "image/webp")
        elif path == "/app.js":
            self._static("app.js", "application/javascript; charset=utf-8")
        elif path == "/interaction.js":
            self._static("interaction.js", "application/javascript; charset=utf-8")
        elif path in GESTURE_ASSETS:
            self._static(path[1:], GESTURE_ASSETS[path])
        elif path == "/talk-capture.js":
            self._static("talk-capture.js", "application/javascript; charset=utf-8")
        elif path == "/stereo.js":
            self._static("stereo.js", "application/javascript; charset=utf-8")
        elif path == "/pose.js":
            self._static("pose.js", "application/javascript; charset=utf-8")
        elif path == "/api/pose":
            adapter = RUNTIME.adapter
            pose = getattr(adapter, "latest_pose", None)
            state = adapter.get_state()
            connected = not isinstance(adapter, adapters.MockAdapter) and bool(state.get("connected"))
            fresh = connected and pose and time.monotonic() - pose[0] < 0.75
            batch = pose[1] if fresh else None
            if batch:
                latest = {"batch_seq": batch["batch_seq"]}
                for group, angles, online in (("joints", "position", "online_mask"), ("body_imu", "euler", "online")):
                    latest[group] = []
                    if batch[group]:
                        sample = batch[group][-1]
                        latest[group].append({
                            online: sample[online],
                            "angles": [value if math.isfinite(value) else None for value in sample[angles]],
                        })
                batch = latest
            self._json({"connected": connected, "session": state.get("session_id"), "pose": batch})
        elif path == "/api/stereo/frame":
            frames = tuple(getattr(RUNTIME.adapter, "stereo_frames", ()))
            if frames and time.monotonic() - frames[-1][1] < 1:
                sequence, _, _, jpeg = frames[-1]
                self._send(200, jpeg, "image/jpeg", {"X-Beni-Frame": str(sequence)})
            else:
                self._send(204, b"", "image/jpeg")
        elif path == "/api/speaker/live":
            self._live_speaker()
        elif path == "/api/state":
            self._json(RUNTIME.state())
        elif path == "/api/voice/status":
            self._json(VOICE.status())
        elif path == "/api/last_error":
            creds = RUNTIME.config.get("credentials") or {}
            self._json({
                "error": RUNTIME.last_error,
                "trace": RUNTIME.last_error_trace,
                "logs": RUNTIME.adapter.peek_logs(),
                "config": {
                    "ip": RUNTIME.config.get("ip", ""),
                    "mode": RUNTIME.config.get("mode", ""),
                    "fields": {k: bool(creds.get(k)) for k in
                               ("sn", "pair_id", "private_key", "public_key", "device_public_key", "local_ip")},
                },
            })
        elif path == "/api/events":
            self._sse()
        elif path == "/api/video":
            self._video()
        else:
            self._error("Not found", 404)

    def _sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = RUNTIME.subscribe()
        try:
            self.wfile.write(f"event: state\ndata: {json.dumps(RUNTIME.state(), ensure_ascii=False)}\n\n".encode("utf-8"))
            # 新连上的前端先收到持久日志历史（含 seq），避免刷新后看不到之前的报错
            backlog = RUNTIME.adapter.history_logs()
            if backlog:
                self.wfile.write(f"event: logs\ndata: {json.dumps(backlog, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    message = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(message)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            RUNTIME.unsubscribe(q)

    def _video(self) -> None:
        boundary = "beni-frame"
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            adapter = RUNTIME.adapter
            iterator = adapter.frame_iter()
            while adapter is RUNTIME.adapter:
                try:
                    frame = next(iterator)
                except StopIteration:
                    break
                if adapter is not RUNTIME.adapter:
                    break
                content_type = "image/png"
                if isinstance(frame, tuple) and len(frame) == 2:
                    content_type, frame = frame
                if not isinstance(frame, (bytes, bytearray)):
                    continue
                chunk = (
                    f"--{boundary}\r\nContent-Type: {content_type}\r\nContent-Length: {len(frame)}\r\n\r\n".encode("ascii")
                    + bytes(frame)
                    + b"\r\n"
                )
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, GeneratorExit):
            pass

    # ---------------- POST ----------------

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/speaker/recording":
            self._speak_recording()
            return
        if path == "/api/voice/recognize":
            self._recognize_voice()
            return
        if path == "/api/browser-voice" and self.headers.get_content_type() != "application/json":
            self._error("语音指令必须使用 application/json", 415)
            return
        try:
            body = self._body()
        except ValueError as exc:
            self._error(str(exc))
            return

        try:
            if path == "/api/credentials/inspect":
                self._json({"ok": True, "report": protocol.inspect_credentials(body.get("credentials") or body)})
            elif path == "/api/probe":
                self._probe(body)
            elif path == "/api/connect":
                with VOICE.change_session():
                    self._connect(body)
            elif path == "/api/disconnect":
                with VOICE.change_session():
                    RUNTIME.adapter.disconnect()
                    RUNTIME.adapter.log("warn", "会话已断开", "SYS")
                self._json({"ok": True})
            elif path == "/api/joystick":
                bits = body.get("bits")
                follow_posture = body.get("follow_posture") is True
                source = body.get("source")
                if source is not None and (not isinstance(source, str) or len(source) > 64):
                    raise ValueError("网页控制来源无效")
                if bits is None:
                    bits = protocol.build_joystick(**{k: v for k, v in body.items()
                                                     if k not in ("action", "follow_posture", "source")})
                bits = VOICE.send_web(int(bits), follow_posture=follow_posture, source=source)
                if bits is None:
                    self._error("控制已被占用或处于停止锁定", 409)
                    return
                self._json({"ok": True, "bits": bits, "wire_hex": protocol.encode_joystick(bits).hex()})
            elif path == "/api/control":
                self._json({"ok": True, **VOICE.control_action(body.get("action"), body, web=True)})
            elif path == "/api/speaker":
                self._speak(body)
            elif path == "/api/browser-voice":
                if not isinstance(body, dict):
                    self._error("语音指令格式无效")
                    return
                action = body.get("action")
                if action not in ("move", "pause", "stand", "sit"):
                    self._error("不支持的浏览器语音指令")
                    return
                if action == "move":
                    duration = body.get("duration_ms")
                    if type(duration) is not int or not 100 <= duration <= 3000:
                        self._error("语音运动时长须为 0.1～3 秒")
                        return
                adapter = RUNTIME.adapter
                if isinstance(adapter, adapters.MockAdapter) or not adapter.get_state().get("connected"):
                    self._error("请先连接 Beni 真机", 409)
                    return
                try:
                    result = VOICE.call(action, body, browser=True)
                except ValueError as exc:
                    self._error(str(exc), 409)
                    return
                self._json({"ok": True, **result})
            elif path == "/api/mission":
                with VOICE.command():
                    self._mission(body)
            elif path in ("/api/preview", "/api/stereo/preview"):
                enabled = body.get("enabled")
                stereo = path == "/api/stereo/preview"
                adapter = RUNTIME.adapter
                if type(enabled) is not bool or isinstance(adapter, adapters.MockAdapter) or not adapter.get_state().get("connected"):
                    self._error("请先连接 Beni 真机", 409)
                    return
                try:
                    adapter.set_preview(enabled, stereo=stereo)
                except ValueError as exc:
                    self._error(str(exc), 409)
                    return
                self._json({"ok": True, "enabled": enabled})
            elif path == "/api/preview/quality":
                adapter = RUNTIME.adapter
                if not adapter.get_state().get("connected") or not hasattr(adapter, "set_preview_quality"):
                    self._error("请先连接 Beni 真机", 409)
                    return
                try:
                    adapter.set_preview_quality(body.get("quality"))
                except ValueError as exc:
                    self._error(str(exc))
                    return
                self._json({"ok": True})
            elif path == "/api/stereo/measure":
                self._stereo_measure(body)
            elif path == "/api/slam/capture":
                enabled = body.get("enabled") if isinstance(body, dict) else None
                adapter = RUNTIME.adapter
                if type(enabled) is not bool or isinstance(adapter, adapters.MockAdapter):
                    self._error("录制需要真机连接及有效的录制开关")
                    return
                try:
                    capture = adapter._run(adapter.set_slam_capture(
                        enabled, Path(ROOT) / "slam-recordings", stereo=body.get("stereo") is True))
                except ValueError as exc:
                    self._error(str(exc))
                    return
                self._json({"ok": True, "slam_capture": capture})
            elif path == "/api/parameter":
                self._parameter(body)
            elif path == "/api/hms":
                faults = RUNTIME.adapter.query_hms()
                state = RUNTIME.state()
                state["hms"] = faults
                self._json({"ok": True, "faults": faults})
            else:
                self._error("Not found", 404)
        except ControlBusy as exc:
            self._error(str(exc), 409)
        except ConnectionError as exc:
            self._error(str(exc), 503)
        except Exception as exc:
            if not RUNTIME.last_error:
                RUNTIME.last_error = f"{type(exc).__name__}: {exc}"
                RUNTIME.last_error_trace = traceback.format_exc()
            RUNTIME.adapter.log("error", str(exc), "SYS")
            print("[REQUEST ERROR] " + RUNTIME.last_error_trace, flush=True)
            self._error(str(exc), 500)

    def _stereo_measure(self, body: Dict[str, Any]) -> None:
        x, y, sequence = (body.get(name) for name in ("x", "y", "frame"))
        if any(type(value) is not int for value in (x, y, sequence)):
            self._error("无效的测距坐标或帧号")
            return
        adapter = RUNTIME.adapter
        frames = tuple(getattr(adapter, "stereo_frames", ()))
        frame = next((item for item in reversed(frames) if item[0] == sequence), None)
        if not frame or time.monotonic() - frame[1] > 2:
            self._error("画面已刷新，请再点一次", 409)
            return
        try:
            match = point_match(frame[2], x, y)
        except ValueError as exc:
            self._error(str(exc), 409)
            return
        except ImportError:
            self._error("请安装 requirements.txt 中的 OpenCV 依赖", 503)
            return
        self._json({"ok": True, **match})

    def _speak(self, body: Dict[str, Any]) -> None:
        message = body.get("text")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 80:
            self._error("请输入 1～80 字的播报内容")
            return
        self._play_speaker(lambda: speaker.synthesize(message.strip()))

    def _live_speaker(self) -> None:
        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, CloseConnection, Request
        from wsproto.utilities import RemoteProtocolError

        try:
            origin = urlsplit(self.headers.get("Origin", ""))
        except ValueError:
            self._error("对讲请求来源无效", 403)
            return
        if origin.scheme not in ("http", "https") or origin.netloc.lower() != self.headers.get("Host", "").lower():
            self._error("对讲仅接受中台页面发起的连接", 403)
            return
        ws = WSConnection(ConnectionType.SERVER)
        try:
            ws.initiate_upgrade_connection(
                [(key.encode("ascii"), value.encode("latin1")) for key, value in self.headers.items()],
                self.path,
            )
            if not any(isinstance(event, Request) for event in ws.events()):
                raise ValueError("invalid upgrade")
        except (ValueError, RemoteProtocolError):
            self._error("需要 WebSocket 升级请求", 400)
            return

        self.close_connection = True
        self.connection.settimeout(2)
        try:
            self.connection.sendall(ws.send(AcceptConnection()))
            adapter = RUNTIME.adapter
            if isinstance(adapter, adapters.MockAdapter) or not adapter.get_state().get("connected"):
                self.connection.sendall(ws.send(CloseConnection(code=1008, reason="请先连接 Beni 真机")))
                return
            if not SPEAKER_LOCK.acquire(blocking=False):
                self.connection.sendall(ws.send(CloseConnection(code=1008, reason="Beni 扬声器正在使用")))
                return
            try:
                speaker.stream_microphone(ws, self.connection, self.rfile, adapter,
                                          lambda: adapter is RUNTIME.adapter)
            finally:
                SPEAKER_LOCK.release()
        except OSError:
            pass

    def _recognize_voice(self) -> None:
        if self.headers.get_content_type() not in ("audio/webm", "audio/ogg", "audio/mp4"):
            self._error("不支持的录音格式", 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 1 <= length <= 512 * 1024:
            self._error("录音为空或太大", 413)
            return
        self.connection.settimeout(5)
        try:
            recording = self.rfile.read(length)
            if len(recording) != length:
                self._error("录音上传不完整")
                return
            transcript = local_speech.transcribe(recording)
        except subprocess.CalledProcessError as exc:
            stage = "离线中文识别" if exc.cmd[0] == "powershell.exe" else "录音解码"
            self._error(f"{stage}失败，请检查本机中文语音组件和 FFmpeg", 503)
            return
        except FileNotFoundError:
            self._error("本机缺少 PowerShell 或 FFmpeg", 503)
            return
        except (TimeoutError, subprocess.TimeoutExpired):
            self._error("离线识别超时", 504)
            return
        self._json({"ok": True, "transcript": transcript})

    def _speak_recording(self) -> None:
        if self.headers.get_content_type() not in ("audio/webm", "audio/ogg", "audio/mp4"):
            self._error("录音格式不受支持", 415)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if not 1 <= length <= 1024 * 1024:
            self._error("录音为空或超过 1 MB", 413)
            return
        def prepare():
            previous_timeout = self.connection.gettimeout()
            try:
                self.connection.settimeout(5)
                recording = self.rfile.read(length)
            except OSError as exc:
                raise ValueError("录音上传中断") from exc
            finally:
                self.connection.settimeout(previous_timeout)
            if len(recording) != length:
                raise ValueError("录音上传不完整")
            return speaker.encode_recording(recording)

        self._play_speaker(prepare)

    def _play_speaker(self, prepare) -> None:
        adapter = RUNTIME.adapter
        if not hasattr(adapter, "_publish_business") or not adapter.get_state().get("connected"):
            self._error("请先连接 Beni 真机", 409)
            return
        if not SPEAKER_LOCK.acquire(blocking=False):
            self._error("上一条播报正在处理", 409)
            return
        try:
            packets = prepare()
            if adapter is not RUNTIME.adapter or not adapter.get_state().get("connected"):
                self._error("Beni 会话已断开", 409)
                return
            message = adapter._run(speaker.play(adapter, packets), timeout=35)
            self._json({"ok": True, "message": message})
        except FileNotFoundError:
            self._error("请安装 FFmpeg 并加入 PATH", 503)
        except subprocess.TimeoutExpired as exc:
            program = Path(exc.cmd[0]).stem
            message = "Windows 语音合成超时" if program.lower() == "powershell" else "FFmpeg 音频转码超时"
            adapter.log("warn", message, "AUDIO")
            self._error(message, 504)
        except subprocess.CalledProcessError as exc:
            program = Path(exc.cmd[0]).stem
            message = "Windows 语音合成失败" if program.lower() == "powershell" else "FFmpeg 音频转码失败"
            adapter.log("warn", f"{message}，退出码 {exc.returncode}", "AUDIO")
            self._error(message, 503)
        except speaker.AudioTimeout as exc:
            adapter.log("warn", str(exc), "AUDIO")
            self._error(str(exc), 504)
        except ConnectionError as exc:
            self._error(str(exc), 503)
        except TimeoutError:
            adapter.log("warn", "Beni 音频发送等待超时", "AUDIO")
            self._error("Beni 音频发送等待超时", 504)
        except ValueError as exc:
            self._error(str(exc), 409)
        except Exception as exc:
            adapter.log("warn", f"Beni 外放失败：{type(exc).__name__}", "AUDIO")
            self._error("Beni 外放失败，请检查 Windows 语音、FFmpeg 和真机会话", 503)
        finally:
            SPEAKER_LOCK.release()

    def _probe(self, body: Dict[str, Any]) -> None:
        """探测机器人 1024 端口：区分在线但 SDK 未监听、完全离线、端口可达。"""
        ip = str(body.get("ip") or "").strip()
        if not ip:
            self._error("请先填写机器人 IP")
            return
        result: Dict[str, Any] = {"ip": ip, "port": 1024}

        # TCP 1024
        t0 = time.time()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect((ip, 1024))
            result["tcp"] = "open"
            result["tcp_ms"] = round((time.time() - t0) * 1000)
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        except ConnectionRefusedError:
            result["tcp"] = "refused"
        except socket.timeout:
            result["tcp"] = "timeout"
        except OSError as exc:
            result["tcp"] = "error"
            result["tcp_err"] = str(exc)
        finally:
            sock.close()

        hints = []
        if result["tcp"] == "open":
            result["ok"] = True
            result["hint"] = "TCP 1024 可达，可以点「建立连接」进行 PSK 鉴权。"
        elif result["tcp"] == "refused":
            result["ok"] = False
            result["hint"] = (
                "TCP 1024 被拒绝，尚未进入 TLS 鉴权。可能是 SDK 未监听、会话占用，或网络设备主动拒绝。"
                "先核对当前 IP 和 App 中 SDK 状态；若仍已开启，可重启机器人后重试。"
                "不要直接关闭 SDK 开关：关闭会撤销旧凭据。"
            )
        else:
            result["ok"] = False
            result["hint"] = (
                "连不上 1024 端口：确认机器人已开机、IP 是它当前的局域网地址、"
                "两者在同一网段且防火墙未拦截。"
            )
        self._json({"ok": True, "probe": result})

    def _connect(self, body: Dict[str, Any]) -> None:
        mode = body.get("mode", "simulation")
        credentials = body.get("credentials") or {}
        ip = body.get("ip") or credentials.get("local_ip") or ""
        if not ip:
            raise ValueError("请填写机器人局域网 IP，或使用凭据中的 local_ip")
        RUNTIME.config = {"ip": ip, "credentials": credentials, "mode": mode}
        old = RUNTIME.adapter
        try:
            old.disconnect()
        except Exception:
            pass
        adapter = adapters.create_adapter(mode)
        # 先接管，保证 connect 过程中及失败后的日志都记录在新适配器上
        RUNTIME.adapter = adapter
        RUNTIME.last_error = ""
        RUNTIME.last_error_trace = ""
        try:
            result = adapter.connect({
                "ip": ip,
                "sn": credentials.get("sn", ""),
                "credentials": credentials,
                "stereo": body.get("stereo") is True,
            })
        except Exception as exc:
            RUNTIME.last_error = f"{type(exc).__name__}: {exc}"
            RUNTIME.last_error_trace = traceback.format_exc()
            adapter.log("error", RUNTIME.last_error, "SYS")
            print("[CONNECT ERROR] " + RUNTIME.last_error_trace, flush=True)
            raise
        if isinstance(adapter, adapters.OfficialAdapter):
            adapter.start_sync()
        self._json({"ok": True, **result})

    def _mission(self, body: Dict[str, Any]) -> None:
        mission_id = int(body.get("mission_id", 1))
        sub_mode = int(body.get("sub_mode", 0))
        if mission_id == 1 and sub_mode == 0:
            drive_mode = int(body.get("drive_mode", 1))
            orientation = int(body.get("orientation", 2))
            params = bytearray(9)
            params[0] = drive_mode
            params[2] = int(body.get("speed_radius_priority", 0))
            params[4] = orientation
            mode_params = bytes(params)
        elif mission_id == 1 and sub_mode == 2:
            params = bytearray(9)
            params[0] = int(body.get("follow_style", 0))
            import struct

            params[1:5] = struct.pack("<f", float(body.get("follow_distance", 2.0)))
            params[5:7] = struct.pack("<h", int(body.get("follow_angle", 0)))
            params[7] = int(body.get("orbit_direction", 0))
            params[8] = int(body.get("route", 0))
            mode_params = bytes(params)
        else:
            mode_params = bytes(9)
        wire = protocol.encode_mission_request(mission_id, sub_mode, mode_params, RUNTIME.next_seq())
        RUNTIME.adapter.set_mission(mission_id, sub_mode, mode_params)
        RUNTIME.adapter.log("debug", f"模式请求：{wire.hex()}", "SDK")
        self._json({"ok": True, "mission_id": mission_id, "sub_mode": sub_mode, "params": mode_params.hex()})

    def _parameter(self, body: Dict[str, Any]) -> None:
        action = str(body.get("action", "query"))
        param_id = int(body.get("param_id", 1))
        value = body.get("value")
        value = float(value) if value is not None else None
        seq = RUNTIME.next_seq()
        if action == "query":
            wire = protocol.encode_parameter_query(param_id, seq)
        elif action == "update":
            if value is None:
                raise ValueError("更新参数缺少 value")
            wire = protocol.encode_parameter_update(param_id, value, seq)
        else:
            raise ValueError("action 必须是 query 或 update")
        result = RUNTIME.adapter.parameter(action, param_id, value)
        RUNTIME.adapter.log("debug", f"参数请求：{wire.hex()}", "SDK")
        self._json({"ok": True, "result": result})


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main() -> None:
    try:
        server = DashboardServer((HOST, PORT), Handler)
    except OSError as exc:
        raise SystemExit(f"无法监听中台地址 {HOST}:{PORT}，请检查是否已启动中台。{exc}") from exc

    voice_server = None
    try:
        voice_token = os.environ.get("BENI_VOICE_TOKEN", "")
        if voice_token:
            voice_server = start_voice_server(
                VOICE, os.environ.get("BENI_VOICE_HOST", "127.0.0.1"),
                int(os.environ.get("BENI_VOICE_PORT", "8766")), voice_token,
            )
            print("小智语音桥已启用，运动权限：" + ("开启" if VOICE.allow_motion else "关闭"))
        threading.Thread(target=pump, daemon=True).start()
        print(f"Beni 控制中台已启动：http://{HOST}:{PORT}")
        print("按 Ctrl+C 停止")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if voice_server:
            voice_server.shutdown()
            voice_server.server_close()
        with VOICE.command(priority=True):
            pass


if __name__ == "__main__":
    main()
