"""为 aiortc 增加 H.265/HEVC 接收能力。

aiortc 默认只声明 VP8/H264。这里按 RFC 7798 做 RTP 解包，并用 PyAV 的
hevc 解码器解码；解码后的帧由调用方转成 JPEG 供网页显示。
"""

from __future__ import annotations

from typing import Optional

import av
from aiortc import RTCRtpCodecParameters
from aiortc import codecs as aiortc_codecs
from aiortc.codecs.base import Decoder
from aiortc.jitterbuffer import JitterFrame
from aiortc.mediastreams import VIDEO_TIME_BASE
from aiortc.rtcrtpparameters import RTCRtcpFeedback

START_CODE = b"\x00\x00\x00\x01"
FU_TYPE = 49
AP_TYPE = 48


def _nal_type(data: bytes) -> int:
    if len(data) < 2:
        raise ValueError("HEVC NAL 头不足 2 字节")
    return (data[0] >> 1) & 0x3F


def hevc_depayload(payload: bytes) -> bytes:
    """把一个 HEVC RTP payload 转成 Annex B 字节流。"""
    if not payload:
        return b""
    nal_type = _nal_type(payload)

    if nal_type == FU_TYPE:
        if len(payload) < 4:
            return b""
        # 当前 SDP 未协商 sprop-max-don-diff，因此不存在 DONL。
        fu_header = payload[2]
        fu_payload = payload[3:]
        start = bool(fu_header & 0x80)
        end = bool(fu_header & 0x40)
        original_type = fu_header & 0x3F
        header = bytes([(payload[0] & 0x81) | (original_type << 1), payload[1]])
        if not fu_payload:
            return b""
        # 后续 FU 只能追加载荷，不能重复插入 NAL 头。
        return (START_CODE + header if start else b"") + fu_payload

    if nal_type == AP_TYPE:
        # 聚合包：逐段拆成 Annex B。DONL 场景较少，这里按无 DONL 处理。
        out = b""
        pos = 2
        while pos + 2 <= len(payload):
            size = int.from_bytes(payload[pos:pos + 2], "big")
            pos += 2
            if size <= 0 or pos + size > len(payload):
                break
            out += START_CODE + payload[pos:pos + size]
            pos += size
        return out

    return START_CODE + payload


class H265Depacketizer:
    """跨 RTP 包重组 FU，输出完整 Annex B 访问单元。"""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._in_fu = False

    def push(self, payload: bytes) -> bytes:
        if not payload:
            return b""
        nal_type = _nal_type(payload)
        if nal_type == FU_TYPE:
            if len(payload) < 4:
                return b""
            fu_header = payload[2]
            start = bool(fu_header & 0x80)
            end = bool(fu_header & 0x40)
            original_type = fu_header & 0x3F
            header = bytes([(payload[0] & 0x81) | (original_type << 1), payload[1]])
            fragment = payload[3:]
            if start:
                self._buffer.clear()
                self._in_fu = True
                self._buffer.extend(START_CODE + header)
            if self._in_fu:
                self._buffer.extend(fragment)
            if end:
                self._in_fu = False
                data = bytes(self._buffer)
                self._buffer.clear()
                return data
            return b""
        if self._in_fu:
            self._in_fu = False
            self._buffer.clear()
        return hevc_depayload(payload)


class H265Decoder(Decoder):
    def __init__(self) -> None:
        self.codec = av.CodecContext.create("hevc", "r")
        self.stereo_timestamps = {}

    def decode(self, encoded_frame: JitterFrame) -> list:
        # aiortc 在 jitter buffer 前逐 RTP 包 depayload，再按时间戳拼成帧。
        # 到这里已经是完整 Annex B，不能再次按 RTP 载荷解包。
        annex_b = encoded_frame.data
        if not annex_b:
            return []
        packet = av.Packet(annex_b)
        packet.pts = encoded_frame.timestamp
        packet.time_base = VIDEO_TIME_BASE
        from .stereo import stereo_sei

        metadata = stereo_sei(annex_b)
        if metadata:
            if len(self.stereo_timestamps) >= 32:
                del self.stereo_timestamps[next(iter(self.stereo_timestamps))]
            self.stereo_timestamps[packet.pts] = metadata
        frames = list(self.codec.decode(packet))
        for frame in frames:
            metadata = self.stereo_timestamps.pop(frame.pts, None)
            if metadata:
                frame.opaque = metadata
        return frames


_PATCHED = False
_ORIGINAL_DEPAYLOAD = None
_ORIGINAL_GET_DECODER = None
H265_CAPABILITY = None


def patch_aiortc_h265() -> None:
    """全局注册 H.265 编解码偏好与解码器；重复调用安全。"""
    global _PATCHED, _ORIGINAL_DEPAYLOAD, _ORIGINAL_GET_DECODER, H265_CAPABILITY
    if _PATCHED:
        return

    h265 = RTCRtpCodecParameters(
        mimeType="video/H265",
        clockRate=90000,
        payloadType=112,
        parameters={"profile-id": "1", "level-id": "93"},
        rtcpFeedback=[
            RTCRtcpFeedback(type="nack"),
            RTCRtcpFeedback(type="nack", parameter="pli"),
        ],
    )
    rtx = RTCRtpCodecParameters(
        mimeType="video/rtx",
        clockRate=90000,
        payloadType=113,
        parameters={"apt": 112},
    )
    aiortc_codecs.CODECS["video"] = [h265, rtx] + aiortc_codecs.CODECS["video"]

    _ORIGINAL_DEPAYLOAD = aiortc_codecs.depayload
    _ORIGINAL_GET_DECODER = aiortc_codecs.get_decoder

    def depayload(codec, payload: bytes) -> bytes:
        if codec.name.upper() == "H265":
            return hevc_depayload(payload)
        return _ORIGINAL_DEPAYLOAD(codec, payload)

    def get_decoder(codec):
        if codec.mimeType.lower() == "video/h265":
            return H265Decoder()
        return _ORIGINAL_GET_DECODER(codec)

    aiortc_codecs.depayload = depayload
    aiortc_codecs.get_decoder = get_decoder

    # rtcrtpreceiver 在 import 时已绑定这两个函数，必须同步替换引用
    from aiortc import rtcrtpreceiver
    rtcrtpreceiver.depayload = depayload
    rtcrtpreceiver.get_decoder = get_decoder

    caps = aiortc_codecs.get_capabilities("video")
    H265_CAPABILITY = next((c for c in caps.codecs if c.name.upper() == "H265"), None)
    _PATCHED = True


def preferred_h265_codecs():
    """返回 H265 优先的 codec preferences。"""
    patch_aiortc_h265()
    caps = aiortc_codecs.get_capabilities("video")
    if H265_CAPABILITY is None:
        return caps.codecs
    # 接收轨道只声明本协议要求的 H.265；不要在 SDP 生成后硬编码 payload 编号。
    return [H265_CAPABILITY]


def receive_only_offer(sdp: str, video_tracks: int = 1) -> str:
    """移除 recvonly 视频中 aiortc 自动产生的本地发送源描述。"""
    lines = sdp.splitlines()
    video = False
    directions = []
    output = []
    for line in lines:
        if line.startswith("m="):
            video = line.startswith("m=video ")
        if video and line in ("a=sendrecv", "a=sendonly", "a=inactive", "a=recvonly"):
            directions.append(line)
        if line.startswith("a=msid-semantic:"):
            continue
        if video and line.startswith(("a=msid:", "a=ssrc:", "a=ssrc-group:", "a=rid:", "a=simulcast:")):
            continue
        output.append(line)
    if directions != ["a=recvonly"] * video_tracks:
        raise ValueError("SDK offer 的视频段数量或接收方向不符")
    return "\r\n".join(output) + "\r\n"


def normalize_offer_sdp(sdp: str, robot_ip: str) -> str:
    """按真机约束裁剪 SDP offer，避免 beni 因多网卡候选/多余编解码而拒绝。

    beni 只推送 H.265 视频、不接收视频，也不需要 rtx 重传。SDP 里任何多余的
    codec、fingerprint 算法或多网卡候选都可能被其精简 WebRTC 栈判定为不兼容而
    直接断开。这里把 offer 收敛到最简：每个 media 段只留同网段单候选、
    C= 与 m= 端口对齐、视频只留纯 H265 一个 payload、fingerprint 只留 sha-256。
    """
    lines = sdp.replace("\r\n", "\n").split("\n")
    robot_prefix = ".".join(robot_ip.split(".")[:3])

    # 先把 SDP 拆成「会话级头部」和「若干 media 段」
    header: list[str] = []
    media_blocks: list[list[str]] = []
    for line in lines:
        if line.startswith("m="):
            media_blocks.append([line])
        elif media_blocks:
            media_blocks[-1].append(line)
        else:
            header.append(line)

    def clean(line: str) -> bool:
        """所有段通用的清理：只留 sha-256 指纹。"""
        if line.startswith("a=fingerprint:sha-384") or line.startswith("a=fingerprint:sha-512"):
            return False
        return True

    header = [l for l in header if clean(l)]

    final_blocks: list[str] = []
    video_ip = ""
    for block in media_blocks:
        is_video = block[0].startswith("m=video")
        m_head = block[0].split()

        # 1) 只保留与机器人同网段的候选，记录该段的 IP 与端口
        cand_ip, cand_port = "", ""
        kept: list[str] = []
        for line in block[1:]:
            if line.startswith("a=candidate:"):
                parts = line.split()
                if len(parts) < 6:
                    continue
                ip, port = parts[4], parts[5]
                if robot_prefix and not ip.startswith(robot_prefix + "."):
                    continue
                if not cand_ip:
                    cand_ip, cand_port = ip, port
                kept.append(line)
                continue
            if not clean(line):
                continue
            kept.append(line)

        # 2) 视频段：只留纯 H265(112)，去掉 rtx、其它 codec 及其 rtcp-fb
        if is_video:
            filtered: list[str] = []
            for line in kept:
                if line.startswith("a=rtpmap:") or line.startswith("a=fmtp:"):
                    pt = line.split(":", 1)[1].split()[0].rstrip("/")
                    if pt != "112":
                        continue
                if line.startswith("a=rtcp-fb:"):
                    pt = line.split(":", 1)[1].split()[0]
                    if pt != "112":
                        continue
                if line.startswith("a=ssrc-group:FID"):  # rtx 的 SSRC 组
                    continue
                filtered.append(line)
            kept = filtered
            if len(m_head) >= 4:
                m_head = m_head[:3] + ["112"]

        # 3) c= 行与 m= 端口对齐到保留下来的候选
        if cand_ip:
            kept = [("c=IN IP4 " + cand_ip) if l.startswith("c=IN IP4 ") else l for l in kept]
        if cand_port and len(m_head) >= 2:
            m_head[1] = cand_port
        if is_video and cand_ip:
            video_ip = cand_ip

        final_blocks.append(" ".join(m_head) + "\n" + "\n".join(l for l in kept if l.strip()))

    # 会话级 o=/c= 的 0.0.0.0 改成同网段地址，部分嵌入式栈会校验
    if video_ip:
        header = [("o=- 0 0 IN IP4 " + video_ip) if l.startswith("o=") else l for l in header]

    # SDP 的每一行都必须使用 CRLF，不能只给最后一行补 CRLF。
    output = "\n".join(l for l in header if l.strip()) + "\n" + "\n".join(final_blocks)
    return "\r\n".join(output.splitlines()) + "\r\n"
