"""Beni 真机适配器：按官方协议手册实现完整链路。

TLS 1.3 外部 PSK → Zenoh 信令 → WebRTC DataChannel → Zenoh 业务 → H.265 视频。
"""

from __future__ import annotations

import asyncio
from collections import deque
import io
import json
import os
from pathlib import Path
import ssl
import struct
import threading
import time
from typing import Any, Dict, Optional

import zenoh
from aiortc import RTCBundlePolicy, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

from . import h265, protocol
from .adapters import BaseAdapter
from .slam_capture import SlamCapture
from .zenoh_bridge import StreamBridge, open_peer_session, publish, subscriber_to_queue, wait_signaling_answer

TOPIC_SESSION = "beni/session"
TOPIC_OFFER = "app/sdk/webrtc/offer"
TOPIC_ANSWER = "device/sdk/webrtc/answer"
TOPIC_JOYSTICK = "app/cmd/rc/joystick"

RESPONSE_TOPICS = {
    "mission": "device/cmd/mission/request_ack",
    "preview": "device/cmd/vt/sdk_preview_rsp",
    "param_query": "device/cmd/parameter/query_rsp",
    "param_update": "device/cmd/parameter/update_rsp",
}


class RealAdapter(BaseAdapter):
    PREVIEW_PROFILES = {
        "smooth": ((960, 720), 80, 2),
        "clear": ((1440, 1080), 90, 1),
        "full": (None, 94, 0),
    }

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._loop_worker, name="beni-async", daemon=True)
        self.thread.start()

        self.psk: Optional[bytes] = None
        self.session_id = b""
        self.seq = 1

        self.tls_writer: Optional[asyncio.StreamWriter] = None
        self.tls_reader: Optional[asyncio.StreamReader] = None
        self.tls_read_task: Optional[asyncio.Task] = None
        # 诊断：TLS 上下行字节数与收到的所有 Zenoh topic
        self.diag_up = 0
        self.diag_down = 0
        self.diag_topics: list[str] = []
        self.signaling_bridge: Optional[StreamBridge] = None
        self.signaling_session: Any = None
        self.pc: Optional[RTCPeerConnection] = None
        self.dc: Any = None
        self.dc_open: asyncio.Event = None
        self.business_bridge: Optional[StreamBridge] = None
        self.business_session: Any = None

        self.business_queue: asyncio.Queue = None
        self.dispatch_task: Optional[asyncio.Task] = None
        self.diag_task: Optional[asyncio.Task] = None
        self.video_tasks: list[asyncio.Task] = []
        self._subscribers: list[Any] = []
        self._pending: Dict[tuple, asyncio.Future] = {}
        self._hms_waiters: list[asyncio.Future] = []
        self._video_ready = threading.Condition()
        self._latest_preview = None
        self.state["preview_quality"] = "clear"
        self.stereo_frames = deque(maxlen=30)
        self.latest_pose = None
        self.stereo_sequence = 0
        self.preview_lock = threading.Lock()
        self.slam_capture: Optional[SlamCapture] = None
        self.robot_status_at = 0.0
        self.scheduler_status_at = 0.0
        self.manual_base_steering = False
        self._closed = False
        self._joystick_error = None
        self._joystick_error_at = 0.0
        self._psk_used = False
        self.signaling_closed: Optional[asyncio.Event] = None
        self.capture_dir: Optional[Path] = None

    # ------------------------------------------------------------------
    # 线程与工具
    # ------------------------------------------------------------------

    def _loop_worker(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _run(self, coro, timeout: float = 15):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def _next_seq(self) -> int:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        return self.seq or 1

    @staticmethod
    def _undeclare(sub: Any) -> None:
        if sub is None:
            return
        try:
            sub.undeclare()
        except Exception:
            pass

    def _push_video(self, content_type: str, data: bytes) -> None:
        with self._video_ready:
            self._latest_preview = (content_type, data)
            self._video_ready.notify_all()

    def frame_iter(self):
        previous = None
        while self.state.get("preview") and not self._closed:
            with self._video_ready:
                self._video_ready.wait_for(
                    lambda: self._latest_preview is not previous or self._closed
                    or not self.state.get("preview"), timeout=1)
                item = self._latest_preview
            if not self.state.get("preview") or self._closed:
                return
            if item is None or item is previous:
                continue
            previous = item
            yield item

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------

    def connect(self, config: Dict[str, Any]) -> Dict[str, Any]:
        if not hasattr(ssl.SSLContext, "set_psk_client_callback"):
            raise RuntimeError("真机连接需要支持外部 PSK 的 Python 3.13+ / OpenSSL；当前 Python 不支持 set_psk_client_callback")
        credentials = config.get("credentials") or {}
        try:
            self.psk = protocol.derive_external_psk(
                str(credentials.get("private_key", "")),
                str(credentials.get("device_public_key", "")),
                str(credentials.get("pair_id", "")),
            )
        except Exception as exc:
            raise RuntimeError(f"凭据无效，无法派生外部 PSK：{exc}") from exc

        try:
            return self._run(self._connect_async(config), timeout=70)
        except Exception:
            try:
                self._run(self._disconnect_async(), timeout=10)
            finally:
                self.state["phase"] = "failed"
            raise

    async def _connect_async(self, config: Dict[str, Any]) -> Dict[str, Any]:
        ip = str(config.get("ip") or "")
        sn = str(config.get("sn") or "")
        self._closed = False
        self.log("info", f"连接 {ip}:1024，身份 {protocol.PSK_IDENTITY}", "SDK")
        self.state["phase"] = "connecting"
        self.state["ip"] = ip
        self.state["sn"] = sn
        self.capture_dir = Path(__file__).resolve().parent.parent / "diagnostics" / time.strftime("%Y%m%d-%H%M%S")
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self.log("info", f"Zenoh 配置 {os.environ.get('BENI_ZENOH_MODE', 'minimal')}", "DIAG")

        # 1. TLS 1.3 外部 PSK
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ssl_ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        # Python 3.13 未暴露 set_ciphersuites；机器人侧通常只开放指定套件。
        # 握手后仍会校验实际协商结果， suite 不符直接失败。
        if hasattr(ssl_ctx, "set_ciphersuites"):
            ssl_ctx.set_ciphersuites(protocol.PSK_CIPHERSUITE)

        def psk_cb(hint):
            self._psk_used = True
            self.log("debug", f"TLS PSK 回调触发，服务端提示={hint}", "SDK")
            return protocol.PSK_IDENTITY, self.psk

        ssl_ctx.set_psk_client_callback(psk_cb)
        try:
            reader, tls_writer = await asyncio.wait_for(asyncio.open_connection(
                ip, 1024, ssl=ssl_ctx, server_hostname=ip,
                ssl_handshake_timeout=8,
            ), timeout=10)
        except ConnectionRefusedError as exc:
            raise RuntimeError(
                f"机器人 {ip}:1024 拒绝连接（远程计算机拒绝网络连接）。"
                "尚未进入 TLS，可能是 SDK 监听未恢复、会话占用或网络主动拒绝。"
                "先确认当前 IP 与 SDK 状态；不要直接关闭 SDK 开关，关闭会撤销凭据。"
            ) from exc
        except (asyncio.TimeoutError, OSError) as exc:
            raise RuntimeError(
                f"无法连接机器人 {ip}:1024：{exc}。"
                "请确认 IP 是机器人当前局域网地址、两者可互通、防火墙放行 TCP/UDP 1024。"
            ) from exc
        self.tls_writer = tls_writer
        self.tls_reader = reader
        ssl_obj = tls_writer.get_extra_info("ssl_object")
        cipher = ssl_obj.cipher()[0]
        self.log("info", f"TLS 已建立：{ssl_obj.version()}，套件 {cipher}", "SDK")
        if cipher != protocol.PSK_CIPHERSUITE:
            raise RuntimeError(f"TLS 套件不符：期望 {protocol.PSK_CIPHERSUITE}，实际 {cipher}")
        if not self._psk_used:
            raise RuntimeError("握手未使用外部 PSK，鉴权失败")
        self.state["link"]["tcp"] = True

        # 2. TLS 上的 Zenoh 信令
        self.signaling_bridge = StreamBridge("tls-signaling", self._send_tls, self.loop)
        await self.signaling_bridge.start()
        # 关键：必须持续读取机器人经 TLS 回传的字节（含 SDP answer），
        # 否则 Zenoh 收不到任何下行数据，answer 必然超时。
        self.signaling_closed = asyncio.Event()
        self.tls_read_task = asyncio.create_task(self._read_tls_loop())
        self.signaling_session = await asyncio.to_thread(open_peer_session, self.signaling_bridge)

        answer_queue: asyncio.Queue = asyncio.Queue()
        answer_sub = subscriber_to_queue(self.signaling_session, TOPIC_ANSWER, answer_queue, self.loop)
        self._subscribers.append(answer_sub)
        # 3. 先创建 WebRTC offer，收集完整 ICE 后再通过 TLS 信道的 Zenoh 发出
        h265.patch_aiortc_h265()
        self.pc = RTCPeerConnection(configuration=RTCConfiguration(
            # aiortc 1.16 MAX_BUNDLE 在处理本设备的 answer 时会关闭已共用的
            # transport；BALANCED 在 answer 后按 BUNDLE 正常合并。
            iceServers=[], bundlePolicy=RTCBundlePolicy.BALANCED,
        ))
        self.dc = self.pc.createDataChannel("beni", ordered=True, maxRetransmits=None)
        self.dc_open = asyncio.Event()
        peer = self.pc

        @self.pc.on("iceconnectionstatechange")
        async def on_ice_state():
            self.log("info", f"ICE 状态：{peer.iceConnectionState}", "WEBRTC")

        @self.pc.on("connectionstatechange")
        async def on_connection_state():
            self.log("info", f"WebRTC 状态：{peer.connectionState}", "WEBRTC")
            if self.pc is peer and peer.connectionState in ("closed", "failed"):
                self.state.update(connected=False, preview=False, stereo_preview=False, phase="idle")
                for link in ("webrtc", "datachannel", "video"):
                    self.state["link"][link] = False
                for pending in list(self._pending.values()):
                    if not pending.done():
                        pending.set_exception(ConnectionError("Beni WebRTC 链路已断开"))

        @self.dc.on("open")
        def on_dc_open():
            self.log("ok", "WebRTC DataChannel beni 已打开", "WEBRTC")
            self.loop.call_soon_threadsafe(self.dc_open.set)

        @self.dc.on("message")
        def on_dc_message(message):
            if isinstance(message, bytes) and self.business_bridge:
                self.business_bridge.push_remote(message)

        @self.pc.on("track")
        def on_track(track):
            self.log("ok", f"收到媒体轨道：{track.kind}", "WEBRTC")
            if track.kind == "video":
                if stereo_transceiver is not None and track is stereo_transceiver.receiver.track:
                    self.state["stereo_available"] = True
                    task = asyncio.create_task(self._consume_stereo(track))
                else:
                    task = asyncio.create_task(self._consume_video(track))
                self.video_tasks.append(task)

        video_transceiver = self.pc.addTransceiver("video", direction="recvonly")
        video_transceiver.setCodecPreferences(h265.preferred_h265_codecs())
        stereo_transceiver = None
        if config.get("stereo") is True:
            stereo_transceiver = self.pc.addTransceiver("video", direction="recvonly")
            stereo_transceiver.setCodecPreferences(h265.preferred_h265_codecs())

        offer = await self.pc.createOffer()
        await self.pc.setLocalDescription(offer)
        for _ in range(100):
            if self.pc.iceGatheringState == "complete":
                break
            await asyncio.sleep(0.1)
        offer_sdp = self.pc.localDescription.sdp
        raw_len = len(offer_sdp)
        # 默认发送 aiortc 的完整 SDP，避免未经文档支持的文本改写。
        # 旧裁剪方式仅供单变量对比，使用 BENI_SDP_MODE=legacy 启用。
        sdp_mode = os.environ.get("BENI_SDP_MODE", "native")
        if sdp_mode == "legacy" and stereo_transceiver is None:
            offer_sdp = h265.normalize_offer_sdp(offer_sdp, ip)
        # beni 只发送视频：不向其声明任何本地媒体发送源。
        offer_sdp = h265.receive_only_offer(offer_sdp, 2 if stereo_transceiver else 1)
        self.log("info", "视频仅接收 recvonly；已移除 msid/ssrc 本地发送源信息", "SDK")
        self.capture_dir.joinpath("offer.sdp").write_bytes(offer_sdp.encode("utf-8"))
        # 保存实际发出的 offer，便于与机器人解析错误逐项核对。
        # 不包含配对私钥或 PSK。
        Path(__file__).resolve().parent.parent.joinpath("offer_sent.sdp").write_bytes(
            offer_sdp.encode("utf-8")
        )
        self.log("info", f"SDP 模式 {sdp_mode}，原始 {raw_len} 字节，实际发送 {len(offer_sdp)} 字节", "SDK")
        cands = [l.strip() for l in offer_sdp.splitlines() if l.startswith("a=candidate:")]
        c_line = next((l.strip() for l in offer_sdp.splitlines() if l.startswith("c=IN IP4")), "")
        self.log("debug", f"SDP {c_line} / 候选 {len(cands)} 条: {cands[:2]}", "SDK")

        # 等待真实远端订阅匹配，不以固定延时猜测就绪。
        offer_publisher = self.signaling_session.declare_publisher(
            TOPIC_OFFER, encoding=zenoh.Encoding.APPLICATION_OCTET_STREAM,
            allowed_destination=zenoh.Locality.REMOTE,
        )
        self._subscribers.append(offer_publisher)
        deadline = time.monotonic() + 5
        while not offer_publisher.matching_status:
            if self.signaling_closed.is_set():
                raise RuntimeError("远端订阅就绪前 TLS 信令已关闭")
            if time.monotonic() >= deadline:
                raise RuntimeError("未发现机器人订阅 app/sdk/webrtc/offer，未发送 SDP")
            await asyncio.sleep(0.05)
        self.log("ok", "已确认远端 offer 订阅，发送一次 SDP", "SDK")
        offer_publisher.put(offer_sdp.encode("utf-8"))
        answer_item = await wait_signaling_answer(answer_queue, self.signaling_closed)
        answer_sdp = bytes(answer_item["payload"]).decode("utf-8")
        self.capture_dir.joinpath("answer.sdp").write_bytes(answer_item["payload"])
        if "a=fingerprint:" not in answer_sdp:
            raise RuntimeError("SDP answer 缺少 DTLS 指纹")
        if "m=video" not in answer_sdp:
            raise RuntimeError("SDP answer 未包含视频轨道")
        self.log("ok", "收到 SDP answer，DTLS 指纹校验由 WebRTC 完成", "SDK")
        # DataChannel 一旦打开，对端即可立即发送 Zenoh 握手，先准备缓存。
        self.business_bridge = StreamBridge("datachannel", self._send_dc, self.loop)
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer_sdp, type="answer"))
        ice_transport = self.pc.sctp.transport.transport
        self.log("info", f"应用 answer 后 ICE 候选：本地 {len(ice_transport.iceGatherer.getLocalCandidates())}，远端 {len(ice_transport.getRemoteCandidates())}", "WEBRTC")
        # 使用简介 1.3/2.2：SDP 交换后结束 TCP 信令，不等业务通道打开。
        await self._close_signaling()
        self.state["link"]["tcp"] = False

        try:
            await asyncio.wait_for(self.dc_open.wait(), timeout=30)
        except asyncio.TimeoutError as exc:
            ice = self.pc.iceConnectionState
            connection = self.pc.connectionState
            dtls = self.pc.sctp.transport.state if self.pc.sctp else "absent"
            raise RuntimeError(f"DataChannel 未在 30 秒内建立：ICE={ice}, WebRTC={connection}, DTLS={dtls}") from exc
        self.state["link"]["webrtc"] = True
        self.state["link"]["datachannel"] = True

        # 4. DataChannel 上的业务 Zenoh
        await self.business_bridge.start()
        self.business_session = await asyncio.to_thread(open_peer_session, self.business_bridge)

        session_queue: asyncio.Queue = asyncio.Queue()
        session_sub = subscriber_to_queue(self.business_session, TOPIC_SESSION, session_queue, self.loop)
        self._subscribers.append(session_sub)
        try:
            session_item = await asyncio.wait_for(session_queue.get(), timeout=10)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("未收到 beni/session 连接 ID") from exc
        payload = bytes(session_item["payload"])
        if len(payload) != 17 or payload[16] != 0:
            raise RuntimeError(f"beni/session 载荷异常：{len(payload)} 字节")
        self.session_id = payload[:16]
        self.state["session_id"] = self.session_id.hex()
        self.log("ok", f"取得连接 ID：{self.session_id.hex()}", "SDK")

        # 5. 订阅业务回执与状态
        self.business_queue = asyncio.Queue()
        all_device = subscriber_to_queue(self.business_session, "device/**", self.business_queue, self.loop)
        self._subscribers.append(all_device)
        self.dispatch_task = asyncio.create_task(self._dispatch_loop())

        self.state["connected"] = True
        self.state["phase"] = "ready"
        self.state["robot_state"] = "等待状态上报"
        self.log("ok", "真机链路已建立，可以开始控制", "SDK")
        return {"accepted": True, "mode": "official", "session": self.session_id.hex()}

    def get_state(self) -> Dict[str, Any]:
        state = super().get_state()
        state["diag"] = {
            "tls_up": self.diag_up,
            "tls_down": self.diag_down,
            "topics": list(self.diag_topics),
        }
        return state

    async def _diag_loop(self, q: asyncio.Queue) -> None:
        """记录所有收到的 Zenoh topic，帮助定位 answer 去向。"""
        try:
            while not self._closed:
                item = await q.get()
                key = item.get("key", "")
                size = len(item.get("payload", b""))
                self.diag_topics.append(f"{key} ({size}B)")
                if len(self.diag_topics) > 40:
                    self.diag_topics = self.diag_topics[-40:]
                self.log("debug", f"[Zenoh下行] {key} {size} 字节", "DIAG")
        except asyncio.CancelledError:
            pass

    async def _read_tls_loop(self) -> None:
        """持续读取 TLS 下行字节并写入本地 Zenoh 桥。"""
        total = 0
        try:
            while not self._closed and self.tls_reader:
                data = await self.tls_reader.read(65536)
                if not data:
                    self.log("warn", "TLS 下行连接被机器人关闭", "SDK")
                    break
                total += len(data)
                if self.capture_dir:
                    with self.capture_dir.joinpath("tls-rx.bin").open("ab") as capture:
                        capture.write(data)
                self.diag_down = total
                if total <= 200:
                    self.log("debug", f"TLS 下行首批字节({len(data)}): {data[:64].hex()}", "DIAG")
                if self.signaling_bridge:
                    self.signaling_bridge.push_remote(data)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.log("error", f"TLS 读取异常：{exc}", "SDK")
        finally:
            if self.signaling_bridge:
                try:
                    await self.signaling_bridge.drain_remote()
                except (ConnectionError, OSError) as exc:
                    self.log("error", f"TLS 下行写入本机 Zenoh 失败：{exc}", "DIAG")
            if self.signaling_closed:
                self.signaling_closed.set()
            self.log("debug", f"TLS 下行累计 {total} 字节，读取循环结束", "SDK")

    async def _send_tls(self, data: bytes) -> None:
        self.diag_up += len(data)
        if self.tls_writer and not self.tls_writer.is_closing():
            self.tls_writer.write(data)
            await self.tls_writer.drain()
            if self.capture_dir:
                with self.capture_dir.joinpath("tls-tx.bin").open("ab") as capture:
                    capture.write(data)
            self.log("debug", f"TLS 实际上行 {len(data)} 字节，累计 {self.diag_up} 字节", "DIAG")
        else:
            raise ConnectionError("TLS 信令已关闭，无法发送 Zenoh 字节")

    async def _send_dc(self, data: bytes) -> None:
        if self.dc and self.dc.readyState == "open":
            self.dc.send(data)

    async def _close_signaling(self) -> None:
        if self.tls_read_task:
            self.tls_read_task.cancel()
            try:
                await self.tls_read_task
            except (asyncio.CancelledError, Exception):
                pass
            self.tls_read_task = None
        if self.diag_task:
            self.diag_task.cancel()
            self.diag_task = None
        for sub in list(self._subscribers):
            self._undeclare(sub)
        self._subscribers.clear()
        if self.signaling_session:
            try:
                await asyncio.to_thread(self.signaling_session.close)
            except Exception:
                pass
            self.signaling_session = None
        if self.signaling_bridge:
            await self.signaling_bridge.close()
            self.signaling_bridge = None
        if self.tls_writer:
            try:
                self.tls_writer.close()
                await self.tls_writer.wait_closed()
            except Exception:
                pass
            self.tls_writer = None

    # ------------------------------------------------------------------
    # 业务消息分发
    # ------------------------------------------------------------------

    async def _dispatch_loop(self) -> None:
        while not self._closed:
            try:
                item = await self.business_queue.get()
            except asyncio.CancelledError:
                break
            key = str(item.get("key", ""))
            payload = bytes(item.get("payload", b""))
            try:
                seq, _ = protocol.decode_envelope(payload)
            except Exception:
                seq = None

            if seq is not None:
                pending = self._pending.get((key, seq))
                if pending and not pending.done():
                    pending.set_result(payload)
                    self._pending.pop((key, seq), None)

            try:
                self._handle_status(key, payload)
            except Exception as exc:
                self.log("warn", f"解析 {key} 失败：{exc}", "SDK")

    def _handle_status(self, key: str, payload: bytes) -> None:
        if key == "device/status/robot/status":
            data = protocol.decode_robot_status(payload)
            self.state.update({
                "robot_state": data["robot_state"],
                "abnormal_flags": data["abnormal_flags"],
                "velocity": data["velocity"],
                "trip_odom": data["trip_odom"],
                "obstacle_distance": data["obstacle_distance"],
                "pitch": data["pitch"],
                "gimbal": data["gimbal"],
                "roll": data["roll"],
                "height": data["height"],
            })
            self.robot_status_at = time.monotonic()
        elif key == "device/status/scheduler/status":
            sched = protocol.decode_scheduler_status(payload)
            self.state["scheduler"] = sched
            if (sched["mode"], sched["sub_mode"]) != (1, 0):
                self.manual_base_steering = False
            self.scheduler_status_at = time.monotonic()
        elif key == "device/status/pmu/osd_status":
            data = protocol.decode_pmu_status(payload)
            self.state.update(battery=data["battery"], power={
                "charging": data["charging"],
                "input_present": data["input_present"],
            })
            self.power_status_at = time.monotonic()
            if data["abnormal_flags"]:
                self.log("warn", f"电源异常标志：0x{data['abnormal_flags']:04X}", "SDK")
        elif key == "device/status/hms/active_snapshot":
            if self.capture_dir:
                self.capture_dir.joinpath("hms_snapshot.bin").write_bytes(payload)
            faults = protocol.decode_hms_snapshot(payload)
            self.state["hms"] = faults
            for waiter in list(self._hms_waiters):
                if not waiter.done():
                    waiter.set_result(faults)
            self._hms_waiters.clear()
            if faults:
                self.log("warn", f"HMS 活跃故障 {len(faults)} 条", "SDK")
        elif key == "device/cmd/mission/request_ack":
            ack = protocol.decode_mission_ack(payload)
            self.log("info", f"模式回执 result={ack['result_code']} → {ack['current_mission_id']}/{ack['current_sub_mode']}", "SDK")
        elif key == "device/data/robot/sdk_sensor_batch":
            batch = protocol.decode_sensor_batch(payload)
            self.latest_pose = (time.monotonic(), batch)
            if self.slam_capture and self.slam_capture.stereo and not self.slam_capture.stopping.is_set():
                self.slam_capture.push_sensor(batch)

    async def set_slam_capture(self, enabled: bool, root: Path, *, stereo=False) -> dict:
        capture = self.slam_capture
        if enabled:
            preview = "stereo_preview" if stereo else "preview"
            if not self.state.get("connected") or not self.state.get(preview):
                raise ValueError("请先连接真机并开启预览")
            if capture and capture.worker.is_alive():
                raise ValueError("已有录制正在运行或保存")
            capture = self.slam_capture = SlamCapture(root, stereo=stereo)
        elif capture:
            capture.stop()
        return capture.status() if capture else {}

    async def _consume_video(self, track) -> None:
        latest = asyncio.Queue(maxsize=1)
        worker = asyncio.create_task(self._encode_preview(latest))
        receiver = asyncio.create_task(self._receive_preview(track, latest))
        try:
            done, _ = await asyncio.wait((worker, receiver), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except asyncio.CancelledError:
            pass
        except MediaStreamError:
            if not self._closed:
                self.log("warn", "视频轨道已结束（MediaStreamError）", "VIDEO")
        finally:
            worker.cancel()
            receiver.cancel()
            await asyncio.gather(worker, receiver, return_exceptions=True)
            if self.slam_capture and not self.slam_capture.stereo:
                self.slam_capture.stop()
            self.state["preview"] = False
            self.state["link"]["video"] = False

    async def _receive_preview(self, track, latest) -> None:
        while not self._closed:
            frame = await track.recv()
            if latest.full():
                latest.get_nowait()
            latest.put_nowait((frame, time.monotonic()))
            await asyncio.sleep(0)

    @staticmethod
    def _preview_jpegs(frame, recording, profile="clear"):
        from PIL import Image

        image = frame.to_image()
        original = None
        if recording:
            with io.BytesIO() as buf:
                image.save(buf, format="JPEG", quality=95, subsampling=0)
                original = buf.getvalue()
        size, quality, subsampling = RealAdapter.PREVIEW_PROFILES[profile]
        if size:
            image.thumbnail(size, Image.Resampling.LANCZOS)
        width, height = image.size
        with io.BytesIO() as buf:
            image.save(buf, format="JPEG", quality=quality, subsampling=subsampling)
            return buf.getvalue(), original, (width, height)

    def set_preview_quality(self, profile: str) -> None:
        if not isinstance(profile, str) or profile not in self.PREVIEW_PROFILES:
            raise ValueError("无效的预览画质")
        self.state["preview_quality"] = profile

    async def _encode_preview(self, latest) -> None:
        last_error = None
        last_error_at = 0.0
        while not self._closed:
            try:
                frame, decoded_at = await latest.get()
                capture = self.slam_capture
                recording = bool(self.state.get("preview") and capture and not capture.stereo
                                 and not capture.stopping.is_set())
                profile = self.state.get("preview_quality", "clear")
                jpeg, original, (width, height) = await asyncio.to_thread(
                    self._preview_jpegs, frame, recording, profile)
                if not self.state.get("preview"):
                    continue
                self.state["video_width"] = frame.width
                self.state["video_height"] = frame.height
                self.state["jpeg_quality"] = self.PREVIEW_PROFILES[profile][1]
                self.state["preview_width"] = width
                self.state["preview_height"] = height
                self.state["preview_processing_ms"] = round((time.monotonic() - decoded_at) * 1000)
                self._push_video("image/jpeg", jpeg)
                if original is not None and capture is self.slam_capture:
                    capture.push(original, frame, decoded_at, {
                        "robot_received_at": self.robot_status_at or None,
                        **{key: self.state.get(key) if self.robot_status_at else None for key in
                           ("velocity", "trip_odom", "pitch", "roll", "gimbal", "height")},
                    })
                self.state["video_frames"] = self.state.get("video_frames", 0) + 1
                if self.state["video_frames"] == 1:
                    self.log("ok", f"首帧视频解码成功：{frame.width}x{frame.height}", "VIDEO")
            except asyncio.CancelledError:
                break
            except ImportError as exc:
                self.log("error", f"视频转码依赖加载失败：{type(exc).__name__}: {exc}。请检查当前 Python 的 Pillow 安装", "VIDEO")
                break
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                now = time.monotonic()
                if error != last_error or now - last_error_at >= 5:
                    self.log("warn", f"视频解码或转码失败：{error}", "VIDEO")
                    last_error, last_error_at = error, now
                await asyncio.sleep(0.2)

    async def _consume_stereo(self, track) -> None:
        try:
            while not self._closed:
                frame = await track.recv()
                if not self.state.get("stereo_preview") or (frame.width, frame.height) != (640, 960):
                    continue
                decoded_at = time.monotonic()
                image = frame.to_image().convert("L")
                with io.BytesIO() as buf:
                    image.save(buf, format="JPEG", quality=92)
                    jpeg = buf.getvalue()
                self.stereo_sequence += 1
                self.stereo_frames.append((self.stereo_sequence, decoded_at, image, jpeg))
                if self.slam_capture and self.slam_capture.stereo:
                    self.slam_capture.push(jpeg, frame, decoded_at, {})
        except (asyncio.CancelledError, MediaStreamError):
            pass
        except Exception as exc:
            self.log("warn", f"双目解码失败：{exc}", "VIDEO")
        finally:
            self.stereo_frames.clear()
            self.state["stereo_preview"] = False
            self.state["stereo_available"] = False
            if self.slam_capture and self.slam_capture.stereo:
                self.slam_capture.stop()

    # ------------------------------------------------------------------
    # 业务请求
    # ------------------------------------------------------------------

    def _publish_business(self, key: str, payload: bytes) -> None:
        if not self.business_session:
            raise RuntimeError("业务 Zenoh 会话未建立")
        publish(
            self.business_session,
            key,
            payload,
            encoding=zenoh.Encoding.APPLICATION_PROTOBUF,
            attachment=self.session_id,
        )

    async def _request(self, req_topic: str, rsp_topic: str, payload: bytes, timeout: float = 5.0) -> bytes:
        seq = protocol.decode_envelope(payload)[0]
        future = self.loop.create_future()
        self._pending[(rsp_topic, seq)] = future
        try:
            self._publish_business(req_topic, payload)
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop((rsp_topic, seq), None)

    # ------------------------------------------------------------------
    # BaseAdapter 接口
    # ------------------------------------------------------------------

    def send_joystick(self, bits: int) -> bool:
        if not self.state.get("connected"):
            return False
        wire = protocol.encode_joystick(int(bits))
        try:
            self._run(self._publish_async(TOPIC_JOYSTICK, wire), timeout=1)
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                error = "TimeoutError（等待摇杆发布超过 1 秒）"
            else:
                error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            now = time.monotonic()
            if error != self._joystick_error or now - self._joystick_error_at >= 5:
                self.log("error", f"摇杆发送失败：{error}", "SDK")
                self._joystick_error, self._joystick_error_at = error, now
            return False
        return True

    async def _publish_async(self, topic: str, payload: bytes) -> None:
        self._publish_business(topic, payload)

    def set_mission(self, mission_id: int, sub_mode: int, mode_params: bytes) -> None:
        self.manual_base_steering = False
        wire = protocol.encode_mission_request(mission_id, sub_mode, mode_params, self._next_seq())
        rsp = self._run(self._request("app/cmd/mission/request", RESPONSE_TOPICS["mission"], wire), timeout=6)
        ack = protocol.decode_mission_ack(rsp)
        if ack["result_code"] != 0:
            raise RuntimeError(f"模式切换失败：result={ack['result_code']} error=0x{ack['error_code']:04X}")
        self.manual_base_steering = (mission_id, sub_mode) == (1, 0) and mode_params[0] == 0

    def set_preview(self, enabled: bool, *, stereo=False) -> None:
        with self.preview_lock:
            available = self.state.get("stereo_available")
            if stereo and not available:
                raise ValueError("请勾选双目实验后重新连接，并确认 Beni 固件已开放双目")
            main = self.state.get("preview", False) if stereo else enabled
            secondary = enabled if stereo else self.state.get("stereo_preview", False)
            mask = int(main) | (int(secondary) << 1)
            wire = protocol.encode_preview_request(
                1, int(bool(mask)), self.session_id, self._next_seq(),
                stream_mask=mask if available else None,
            )
            rsp = self._run(self._request("app/cmd/vt/sdk_preview_req", RESPONSE_TOPICS["preview"], wire), timeout=6)
            result = protocol.decode_preview_rsp(rsp)
            if result["ret_code"]:
                raise ValueError(f"预览设置失败（{result['ret_code']}）。请确认固件已开放所选视频流")
            actual = protocol.decode_preview_stream_mask(rsp) if available else int(result["enabled"])
            # Protobuf may omit the zero-valued mask when both streams are off.
            if actual is None and result["enabled"]:
                raise ValueError("设备没有返回双轨预览状态")
            actual = actual or 0
            self.state["preview"] = bool(actual & 1)
            if not actual & 1:
                with self._video_ready:
                    self._latest_preview = None
            self.state["stereo_preview"] = bool(actual & 2)
            self.state["link"]["video"] = self.state["preview"]
            if not actual & 2:
                self.stereo_frames.clear()
            capture = self.slam_capture
            if capture and not actual & (2 if capture.stereo else 1):
                capture.stop()

    def parameter(self, action: str, param_id: int, value: Optional[float] = None) -> Dict[str, Any]:
        seq = self._next_seq()
        if action == "query":
            wire = protocol.encode_parameter_query(param_id, seq)
            req, rsp = "app/cmd/parameter/query_req", RESPONSE_TOPICS["param_query"]
        elif action == "update":
            if value is None:
                raise ValueError("更新参数需要 value")
            wire = protocol.encode_parameter_update(param_id, value, seq)
            req, rsp = "app/cmd/parameter/update_req", RESPONSE_TOPICS["param_update"]
        else:
            raise ValueError("未知参数操作")
        result = protocol.decode_parameter_rsp(self._run(self._request(req, rsp, wire), timeout=6), action=action)
        if action == "query" and "param_value" in result:
            self.state["parameters"][str(param_id)] = result["param_value"]
        return result

    def query_hms(self) -> list[Dict[str, Any]]:
        request_id = self._next_seq()
        future = asyncio.run_coroutine_threadsafe(self._make_hms_waiter(), self.loop).result(timeout=2)
        self._publish_business("app/status/hms/query_active", protocol.encode_hms_query(request_id))
        try:
            return future.result(timeout=5)
        except Exception:
            return self.state.get("hms", [])

    async def _make_hms_waiter(self) -> asyncio.Future:
        future = self.loop.create_future()
        self._hms_waiters.append(future)
        return future

    def disconnect(self) -> None:
        if self._closed:
            return
        self._run(self._disconnect_async(), timeout=10)
        self.log("warn", "真机会话已断开", "SDK")

    async def _disconnect_async(self) -> None:
        self._closed = True
        self.latest_pose = None
        if self.slam_capture:
            self.slam_capture.stop()
        for task in self.video_tasks + ([self.dispatch_task] if self.dispatch_task else []) + ([self.diag_task] if self.diag_task else []):
            task.cancel()
        for sub in self._subscribers:
            self._undeclare(sub)
        self._subscribers.clear()
        if self.business_session:
            try:
                await asyncio.to_thread(self.business_session.close)
            except Exception:
                pass
            self.business_session = None
        if self.business_bridge:
            await self.business_bridge.close()
            self.business_bridge = None
        if self.pc:
            try:
                await self.pc.close()
            except Exception:
                pass
            self.pc = None
        await self._close_signaling()
        self.state["connected"] = False
        self.state["stereo_available"] = self.state["stereo_preview"] = False
        self.stereo_frames.clear()
        self.state["phase"] = "idle"
        self.state["preview"] = False
        self.state["session_id"] = ""
        self.state["link"] = {"tcp": False, "webrtc": False, "datachannel": False, "video": False}
        self.session_id = b""
        self.psk = None
        for pending in list(self._pending.values()) + self._hms_waiters:
            if not pending.done():
                pending.cancel()
        self._pending.clear()
        self._hms_waiters.clear()
        with self._video_ready:
            self._latest_preview = None
            self._video_ready.notify_all()
