"""本机回归：实际 Zenoh 字节桥、SDP 序列化；不连接机器人。"""
import asyncio
import socket
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import av
from fractions import Fraction
from pathlib import Path

import zenoh
from aiortc import RTCBundlePolicy, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import SessionDescription
from aiortc.jitterbuffer import JitterFrame
from aiortc.mediastreams import MediaStreamError

from core import h265, protocol
from core.real_adapter import RealAdapter
from core.zenoh_bridge import StreamBridge, open_peer_session, subscriber_to_queue, publish, wait_signaling_answer


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_ends_without_retry_when_track_or_dependency_is_gone(self):
        for track, reason in (
            (SimpleNamespace(recv=AsyncMock(side_effect=MediaStreamError)), "MediaStreamError"),
            (SimpleNamespace(recv=AsyncMock(return_value=SimpleNamespace(
                to_image=Mock(side_effect=ModuleNotFoundError("No module named 'PIL'"))))), "Pillow"),
        ):
            with self.subTest(reason=reason):
                adapter = RealAdapter.__new__(RealAdapter)
                adapter._closed = False
                adapter.latest_image = object()
                adapter.slam_capture = None
                adapter.state = {"preview": True, "link": {"video": True}}
                adapter.log = Mock()
                await asyncio.wait_for(adapter._consume_video(track), timeout=1)
                track.recv.assert_awaited_once()
                adapter.log.assert_called_once()
                self.assertIn(reason, adapter.log.call_args.args[1])
                self.assertFalse(adapter.state["preview"])
                self.assertIsNone(adapter.latest_image)

    def test_empty_joystick_timeout_has_context_and_is_rate_limited(self):
        adapter = RealAdapter.__new__(RealAdapter)
        adapter.state = {"connected": True}
        adapter._joystick_error = None
        adapter._joystick_error_at = 0.0
        adapter.log = Mock()

        def timeout(coro, timeout):
            coro.close()
            raise TimeoutError

        adapter._run = timeout
        for _ in range(2):
            self.assertFalse(adapter.send_joystick(1000))
        adapter.log.assert_called_once()
        self.assertIn("TimeoutError", adapter.log.call_args.args[1])

    def test_hms_packed_uint32(self):
        data = protocol.field_varint(2, 1)
        for tag, value in ((3, 0xF008), (4, 0xF0080004), (5, 0), (6, 2)):
            data += protocol.field_bytes(tag, protocol.varint(value))
        result = protocol.decode_hms_snapshot(protocol.encode_envelope(data))
        self.assertEqual(result, [{"module_id": 0xF008, "fault_code": 0xF0080004, "instance_id": 0, "severity": 2}])

    def test_hevc_fu_and_real_decode(self):
        nal = bytes([19 << 1, 1]) + b"abcdef"
        fu = bytes([49 << 1, 1])
        decoded = h265.hevc_depayload(fu + bytes([0x80 | 19]) + b"abc")
        decoded += h265.hevc_depayload(fu + bytes([0x40 | 19]) + b"def")
        self.assertEqual(decoded, h265.START_CODE + nal)
        encoder = av.CodecContext.create("libx265", "w")
        encoder.width = encoder.height = 64
        encoder.pix_fmt = "yuv420p"
        encoder.time_base = Fraction(1, 30)
        encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "x265-params": "log-level=error:pools=1"}
        frame = av.VideoFrame(64, 64, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes([128]) * plane.buffer_size)
        frame.pts = 0
        packets = list(encoder.encode(frame)) + list(encoder.encode(None))
        decoder = h265.H265Decoder()
        frames = []
        for packet in packets:
            frames += decoder.decode(JitterFrame(bytes(packet), 0))
        frames += decoder.codec.decode(None)
        self.assertGreater(len(frames), 0)
        self.assertEqual(frames[0].width, 64)

    async def test_robot_bundle_answer_keeps_ice_transport(self):
        # 设备 answer 只在 BUNDLE 主段给出候选；夹具地址已换为回环地址。
        h265.patch_aiortc_h265()
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[], bundlePolicy=RTCBundlePolicy.BALANCED))
        try:
            pc.createDataChannel("beni", ordered=True)
            video = pc.addTransceiver("video", direction="recvonly")
            video.setCodecPreferences(h265.preferred_h265_codecs())
            await pc.setLocalDescription(await pc.createOffer())
            answer = Path(__file__).with_name("answer_bundle_fixture.sdp").read_text()
            await pc.setRemoteDescription(RTCSessionDescription(answer, "answer"))
            await asyncio.sleep(0.1)
            transport = pc.sctp.transport.transport
            self.assertGreater(len(transport.iceGatherer.getLocalCandidates()), 0)
            self.assertEqual(len(transport.getRemoteCandidates()), 1)
            self.assertEqual(pc.iceConnectionState, "checking")
            self.assertIs(video.receiver.transport, pc.sctp.transport)
        finally:
            await pc.close()

    async def test_eof_does_not_discard_delayed_answer(self):
        q = asyncio.Queue()
        closed = asyncio.Event()
        closed.set()
        async def delayed_decode():
            await asyncio.sleep(1.1)
            q.put_nowait({"payload": b"v=0\r\n"})
        task = asyncio.create_task(delayed_decode())
        try:
            answer = await wait_signaling_answer(q, closed, timeout=2)
            self.assertEqual(answer["payload"], b"v=0\r\n")
        finally:
            await task

    async def test_eof_without_answer_has_bounded_wait(self):
        closed = asyncio.Event()
        closed.set()
        with self.assertRaisesRegex(RuntimeError, "TLS 信令已结束"):
            await wait_signaling_answer(asyncio.Queue(), closed, timeout=0.05)

    async def test_zenoh_bridge_and_remote_origin(self):
        loop = asyncio.get_running_loop()
        remote_writer = None

        async def to_right(data):
            remote_writer.write(data)
            await remote_writer.drain()

        left = StreamBridge("left", to_right, loop)
        await left.start()
        a = b = sub = None
        relay_task = None
        tls_server = None
        tls_relays = set()
        try:
            # 机器人一侧接受 Zenoh 握手，不能将两个主动连接端直接相接。
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            b = await asyncio.to_thread(zenoh.open, zenoh.Config.from_json5(
                '{mode:"peer",listen:{endpoints:["tcp/127.0.0.1:%d"]},scouting:{multicast:{enabled:false}},transport:{link:{tx:{batch_size:2048}}}}' % port
            ))
            psk = bytes(range(32))
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.minimum_version = server_ctx.maximum_version = ssl.TLSVersion.TLSv1_3
            server_ctx.set_psk_server_callback(lambda identity: psk if identity == protocol.PSK_IDENTITY else b"")

            async def tls_peer(reader, writer):
                upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", port)
                async def copy(src, dst):
                    while chunk := await src.read(65536):
                        dst.write(chunk)
                        await dst.drain()
                tasks = [asyncio.create_task(copy(reader, upstream_writer)),
                         asyncio.create_task(copy(upstream_reader, writer))]
                tls_relays.update(tasks)
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    upstream_writer.close()
                    writer.close()

            tls_server = await asyncio.start_server(tls_peer, "127.0.0.1", 0, ssl=server_ctx)
            tls_port = tls_server.sockets[0].getsockname()[1]
            client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            client_ctx.check_hostname = False
            client_ctx.verify_mode = ssl.CERT_NONE
            client_ctx.minimum_version = client_ctx.maximum_version = ssl.TLSVersion.TLSv1_3
            client_ctx.set_psk_client_callback(lambda hint: (protocol.PSK_IDENTITY, psk))
            remote_reader, remote_writer = await asyncio.open_connection("127.0.0.1", tls_port, ssl=client_ctx)
            # 本机 OpenSSL 可协商不同的 SHA256 套件；真机代码仍严格检查 AES128。
            self.assertEqual(remote_writer.get_extra_info("ssl_object").version(), "TLSv1.3")

            async def relay():
                while data := await remote_reader.read(65536):
                    left.push_remote(data)

            relay_task = asyncio.create_task(relay())
            a = await asyncio.wait_for(asyncio.to_thread(open_peer_session, left), timeout=10)
            q = asyncio.Queue()
            sub = subscriber_to_queue(a, "device/sdk/webrtc/answer", q, loop)
            await asyncio.sleep(1)
            a.put("device/sdk/webrtc/answer", b"local")
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(q.get(), timeout=0.2)
            b.put("device/sdk/webrtc/answer", b"remote")
            item = await asyncio.wait_for(q.get(), timeout=3)
            self.assertEqual(item["payload"], b"remote")
            # 模拟机器人协商的 2048 字节 batch，验证大于此上限的 SDP 分片。
            offers = asyncio.Queue()
            offer_sub = subscriber_to_queue(b, "app/sdk/webrtc/offer", offers, loop)
            try:
                await asyncio.sleep(0.2)
                payload = b"v=0\r\n" + b"s=-\r\n" * 800
                publisher = a.declare_publisher("app/sdk/webrtc/offer",
                    encoding=zenoh.Encoding.APPLICATION_OCTET_STREAM,
                    allowed_destination=zenoh.Locality.REMOTE)
                try:
                    async with asyncio.timeout(3):
                        while not publisher.matching_status:
                            await asyncio.sleep(0.05)
                    publisher.put(payload)
                finally:
                    publisher.undeclare()
                received = await asyncio.wait_for(offers.get(), timeout=3)
                self.assertEqual(received["payload"], payload)
                self.assertEqual(received["attachment"], b"")
            finally:
                offer_sub.undeclare()
        finally:
            if sub:
                sub.undeclare()
            await asyncio.gather(*(asyncio.to_thread(s.close) for s in (a, b) if s))
            if relay_task:
                relay_task.cancel()
                await asyncio.gather(relay_task, return_exceptions=True)
            if remote_writer:
                remote_writer.close()
                await remote_writer.wait_closed()
            for task in tls_relays:
                task.cancel()
            await asyncio.gather(*tls_relays, return_exceptions=True)
            if tls_server:
                tls_server.close()
                await tls_server.wait_closed()
            await left.close()

    async def test_offer_crlf_and_bundle(self):
        h265.patch_aiortc_h265()
        pc = RTCPeerConnection(RTCConfiguration(
            iceServers=[], bundlePolicy=RTCBundlePolicy.MAX_BUNDLE,
        ))
        try:
            pc.createDataChannel("beni", ordered=True)
            video = pc.addTransceiver("video", direction="recvonly")
            video.setCodecPreferences(h265.preferred_h265_codecs())
            await pc.setLocalDescription(await pc.createOffer())
            parsed = SessionDescription.parse(pc.localDescription.sdp)
            # 不经手写裁剪，原生 offer 已只包含 H265 且满足 BUNDLE。
            self.assertEqual([c.mimeType.lower() for c in parsed.media[0].rtp.codecs], ["video/h265"])
            self.assertEqual(parsed.media[0].ice_candidates, parsed.media[1].ice_candidates)
            self.assertIn("a=group:BUNDLE", pc.localDescription.sdp)
            cleaned = h265.receive_only_offer(pc.localDescription.sdp)
            received_only = SessionDescription.parse(cleaned)
            self.assertEqual(received_only.media[0].direction, "recvonly")
            for marker in ("a=msid:", "a=msid-semantic:", "a=ssrc:", "a=ssrc-group:"):
                self.assertNotIn(marker, cleaned)
            self.assertEqual(received_only.media[0].ice_candidates, parsed.media[0].ice_candidates)
            self.assertEqual(received_only.media[0].dtls.fingerprints, parsed.media[0].dtls.fingerprints)
            self.assertEqual(str(received_only.media[1]), str(parsed.media[1]))
            self.assertEqual(received_only.media[0].rtp.codecs, parsed.media[0].rtp.codecs)
            with self.assertRaises(ValueError):
                h265.receive_only_offer(pc.localDescription.sdp.replace("a=recvonly", "a=sendrecv"))
            candidate = parsed.media[0].ice_candidates[0]
            normalized = h265.normalize_offer_sdp(pc.localDescription.sdp, candidate.ip)
            self.assertNotIn("\n", normalized.replace("\r\n", ""))
            result = SessionDescription.parse(normalized)
            self.assertEqual(result.media[0].rtp.codecs[0].mimeType.lower(), "video/h265")
            self.assertEqual(result.media[0].ice_candidates, result.media[1].ice_candidates)
            self.assertEqual(result.media[0].ice.usernameFragment, result.media[1].ice.usernameFragment)
        finally:
            await pc.close()

    def test_sdk_public_key_is_not_device_key(self):
        report = protocol.inspect_credentials({"sn": "test", "pair_id": "test", "private_key": "test", "public_key": "test"})
        self.assertIn("device_public_key", report["missing"])

    def test_parameter_reply_layouts_from_guide(self):
        # 查询 tag3、更新 tag1，使用简介 4.1.2 两种回执不能混用。
        query = protocol.encode_envelope(protocol.field_varint(3, 2), 7)
        update = protocol.encode_envelope(protocol.field_varint(1, 3), 8)
        self.assertEqual(protocol.decode_parameter_rsp(query)["ret_code"], 2)
        self.assertEqual(protocol.decode_parameter_rsp(update, action="update")["ret_code"], 3)
        self.assertEqual(protocol.encode_joystick(1000), bytes.fromhex("120308e807"))

    def test_robot_status_sint32_from_guide(self):
        payload = protocol.encode_envelope(protocol.field_varint(2, 199) + protocol.field_varint(5, 246))
        status = protocol.decode_robot_status(payload)
        self.assertEqual(status["velocity"], -1.0)
        self.assertEqual(status["pitch"], 12.3)


if __name__ == "__main__":
    unittest.main()
