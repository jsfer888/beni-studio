"""Beni SDK 协议编码辅助。

仅依赖 Python 标准库；PSK 派生在 cryptography 可用时启用。
参考：Mondo SDK 使用简介 3.3 / 4.2 / 4.3 与 protocol-reference.md。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import struct
from typing import Any, Dict, Optional

PSK_INFO = b"Beni LAN TLS 1.3 external PSK v1"
PSK_IDENTITY = "Beni-SDK-v1"
PSK_CIPHERSUITE = "TLS_AES_128_GCM_SHA256"


# ---------------------------------------------------------------------------
# Protobuf 最小编码/解码（只覆盖本协议需要的 wire type）
# ---------------------------------------------------------------------------

def varint(value: int) -> bytes:
    """无符号 varint 编码。"""
    value = int(value)
    if value < 0:
        raise ValueError("varint 不支持负数")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def field_varint(tag: int, value: int) -> bytes:
    return varint((tag << 3) | 0) + varint(value)


def field_bytes(tag: int, value: bytes) -> bytes:
    return varint((tag << 3) | 2) + varint(len(value)) + value


def field_fixed32(tag: int, value: float) -> bytes:
    return varint((tag << 3) | 5) + struct.pack("<f", value)


def encode_envelope(data_payload: bytes, seq_num: Optional[int] = None) -> bytes:
    """外层 Envelope：header(tag1) + data(tag2)。

    RcJoystick 必须传 seq_num=None 以省略整个 header。
    data 即使为空也必须显式编码为空子消息。
    """
    out = b""
    if seq_num is not None:
        if int(seq_num) <= 0:
            raise ValueError("需要回执的请求 seq_num 必须为非零 uint32")
        out += field_bytes(1, field_varint(1, seq_num))
    out += field_bytes(2, data_payload)
    return out


def parse_fields(buf: bytes) -> Dict[int, Any]:
    """解析简单 protobuf 到 {字段编号: 值}；重复字段保留最后一个。"""
    result: Dict[int, Any] = {}
    i = 0
    while i < len(buf):
        key, i = _read_varint(buf, i)
        tag, wire = key >> 3, key & 0x07
        if wire == 0:
            value, i = _read_varint(buf, i)
        elif wire == 2:
            length, i = _read_varint(buf, i)
            value = buf[i:i + length]
            i += length
        elif wire == 5:
            value = buf[i:i + 4]
            i += 4
        elif wire == 1:
            value = buf[i:i + 8]
            i += 8
        else:
            raise ValueError(f"不支持的 protobuf wire type: {wire}")
        result[tag] = value
    return result


def _read_varint(buf: bytes, i: int):
    value = 0
    shift = 0
    while i < len(buf):
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 70:
            raise ValueError("varint 过长")
    raise ValueError("varint 不完整")


def decode_envelope(payload: bytes):
    """返回 (seq_num, data_fields)；无 header 时 seq_num 为 None。"""
    top = parse_fields(payload)
    seq = None
    if 1 in top:
        seq = parse_fields(top[1]).get(1)
    data = parse_fields(top.get(2, b""))
    return seq, data


# ---------------------------------------------------------------------------
# 摇杆 64 位位域
# ---------------------------------------------------------------------------

def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))


def pack_bits(value: int, start: int, width: int, field_value: int) -> int:
    mask = (1 << width) - 1
    return (value & ~(mask << start)) | ((int(field_value) & mask) << start)


def build_joystick(
    *,
    forward: int = 1000,
    turn: int = 1000,
    gimbal_yaw: int = 1000,
    pitch: int = 31,
    roll: int = 31,
    height: int = 16,
    jump: bool = False,
    flip: int = 0,
    max_speed: int = 0,
    nav_flag: int = 0,
    paused: bool = False,
    locked: bool = False,
    pitch_stick: bool = False,
    third_person: bool = False,
    jump_mode: bool = False,
    no_liveview: bool = False,
) -> int:
    """按 protocol-reference.md 的位表组装 RcJoystick.joystick。"""
    bits = 0
    bits = pack_bits(bits, 0, 11, _clamp(forward, 0, 2000))
    bits = pack_bits(bits, 11, 11, _clamp(turn, 0, 2000))
    bits = pack_bits(bits, 22, 11, _clamp(gimbal_yaw, 0, 2000))
    bits = pack_bits(bits, 33, 6, _clamp(pitch, 0, 62))
    bits = pack_bits(bits, 39, 6, _clamp(roll, 0, 62))
    bits = pack_bits(bits, 45, 5, _clamp(height, 0, 31))
    bits = pack_bits(bits, 50, 1, 1 if jump else 0)
    bits = pack_bits(bits, 51, 3, _clamp(flip, 0, 4))
    bits = pack_bits(bits, 54, 2, _clamp(max_speed, 0, 3))
    bits = pack_bits(bits, 56, 2, _clamp(nav_flag, 0, 2))
    bits = pack_bits(bits, 58, 1, 1 if paused else 0)
    bits = pack_bits(bits, 59, 1, 1 if locked else 0)
    bits = pack_bits(bits, 60, 1, 1 if pitch_stick else 0)
    bits = pack_bits(bits, 61, 1, 1 if third_person else 0)
    bits = pack_bits(bits, 62, 1, 1 if jump_mode else 0)
    bits = pack_bits(bits, 63, 1, 1 if no_liveview else 0)
    return bits & 0xFFFFFFFFFFFFFFFF


def unpack_joystick(bits: int) -> Dict[str, int]:
    """便于 UI 与模拟适配器读取各位域。"""
    def get(start, width):
        return (int(bits) >> start) & ((1 << width) - 1)

    return {
        "forward": get(0, 11),
        "turn": get(11, 11),
        "gimbal_yaw": get(22, 11),
        "pitch": get(33, 6),
        "roll": get(39, 6),
        "height": get(45, 5),
        "jump": get(50, 1),
        "flip": get(51, 3),
        "max_speed": get(54, 2),
        "nav_flag": get(56, 2),
        "paused": get(58, 1),
        "locked": get(59, 1),
        "pitch_stick": get(60, 1),
        "third_person": get(61, 1),
        "jump_mode": get(62, 1),
        "no_liveview": get(63, 1),
    }


def encode_joystick(bits: int) -> bytes:
    """RcJoystick：只编码 data.joystick，省略整个 header。"""
    return encode_envelope(field_varint(1, bits), seq_num=None)


# ---------------------------------------------------------------------------
# 常用业务请求
# ---------------------------------------------------------------------------

def encode_mission_request(mission_id: int, sub_mode: int, mode_params: bytes, seq_num: int) -> bytes:
    if len(mode_params) != 9:
        raise ValueError("mode_params 必须恰为 9 字节")
    data = (
        field_varint(1, 1)
        + field_varint(2, mission_id)
        + field_varint(3, sub_mode)
        + field_bytes(4, mode_params)
    )
    return encode_envelope(data, seq_num)


def encode_preview_request(operation: int, enabled: int, session_id: bytes, seq_num: int,
                           *, stream_mask: int | None = None) -> bytes:
    if len(session_id) != 16:
        raise ValueError("session_id 必须恰为 16 字节")
    data = (
        field_varint(1, 1 if stream_mask is None else 2)
        + field_varint(2, operation)
        + field_varint(3, enabled)
        + field_bytes(4, session_id)
    )
    if stream_mask is not None:
        if stream_mask not in (0, 1, 2, 3):
            raise ValueError("无效的视频流掩码")
        data += field_varint(5, stream_mask)
    return encode_envelope(data, seq_num)


def encode_parameter_query(param_id: int, seq_num: int, mode_type: int = 1) -> bytes:
    data = field_varint(1, mode_type) + field_varint(2, param_id) + field_bytes(3, b"\x00\x00")
    return encode_envelope(data, seq_num)


def encode_parameter_update(param_id: int, value: float, seq_num: int, mode_type: int = 1) -> bytes:
    import math

    if not math.isfinite(float(value)):
        raise ValueError("参数值必须是有限数")
    data = (
        field_varint(1, mode_type)
        + field_varint(2, param_id)
        + field_fixed32(3, float(value))
        + field_bytes(4, b"\x00\x00")
    )
    return encode_envelope(data, seq_num)


def decode_parameter_rsp(payload: bytes, *, action: str = "query") -> Dict[str, Any]:
    _, data = decode_envelope(payload)
    # 使用简介 4.1.2：update_rsp 的 ret_code 是 tag 1，query_rsp 才是 tag 3。
    if action == "update":
        if 1 not in data:
            raise ValueError("参数更新回执缺少 ret_code")
        return {"ret_code": int(data[1])}
    if action != "query":
        raise ValueError("未知参数回执类型")
    out: Dict[str, Any] = {}
    if 3 in data:
        out["ret_code"] = int(data[3])
    if 5 in data:
        raw = data[5]
        if isinstance(raw, bytes) and len(raw) == 4:
            out["param_value"] = struct.unpack("<f", raw)[0]
    if 2 in data:
        out["param_id"] = int(data[2])
    return out


# ---------------------------------------------------------------------------
# 凭据检查与 TLS 1.3 外部 PSK 派生
# ---------------------------------------------------------------------------

def _decode_candidates(value: str) -> list[bytes]:
    """列出一种材料所有可能的解码结果，按可信度排序。"""
    raw = str(value).strip()
    if not raw:
        return []
    out: list[bytes] = []
    if "BEGIN" in raw:
        out.append(raw.encode("utf-8"))
    compact = raw.replace(" ", "").replace(":", "").replace("\n", "")
    # 1) 纯 hex（偶数长度且只含 hex 字符）
    if len(compact) % 2 == 0 and compact and all(c in "0123456789abcdefABCDEF" for c in compact):
        try:
            out.append(bytes.fromhex(compact))
        except ValueError:
            pass
    # 2) base64 / base64url
    cleaned = raw.replace("-", "+").replace("_", "/").replace(" ", "")
    try:
        padded = cleaned + "=" * (-len(cleaned) % 4)
        out.append(base64.b64decode(padded, validate=True))
    except (binascii.Error, ValueError):
        pass
    # 3) utf-8 原文兜底
    out.append(raw.encode("utf-8"))
    return out


def _pick_material(value: str, expected_len: int, label: str) -> bytes:
    """按期望字节长度挑选解码结果；PEM 直接返回；失败时给出可读错误。"""
    candidates = _decode_candidates(value)
    if not candidates:
        raise ValueError(f"{label} 为空")
    for candidate in candidates:
        if b"BEGIN" in candidate:
            return candidate
    for candidate in candidates:
        if len(candidate) == expected_len:
            return candidate
    lengths = "/".join(str(len(c)) for c in candidates)
    raise ValueError(
        f"{label} 解码后应为 {expected_len} 字节，实际候选长度为 {lengths}；"
        "请确认凭据字段是标准 base64 或 hex 编码"
    )


def derive_external_psk(private_key: str, device_public_key: str, pair_id: str) -> bytes:
    """用 X25519 + HKDF-SHA256 派生 32 字节外部 PSK。"""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from cryptography.hazmat.primitives.hashes import SHA256
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("需要安装 cryptography 才能派生 PSK：pip install cryptography") from exc

    priv_raw = _pick_material(private_key, 32, "private_key")
    pub_raw = _pick_material(device_public_key, 32, "device_public_key")
    pair_raw = _pick_material(pair_id, 16, "pair_id")

    if b"BEGIN" in priv_raw:
        priv = serialization.load_pem_private_key(priv_raw, password=None)
    else:
        priv = X25519PrivateKey.from_private_bytes(priv_raw[:32])

    if b"BEGIN" in pub_raw:
        pub = serialization.load_pem_public_key(pub_raw)
    else:
        pub = X25519PublicKey.from_public_bytes(pub_raw[:32])

    shared = priv.exchange(pub)
    return HKDF(algorithm=SHA256(), length=32, salt=pair_raw, info=PSK_INFO).derive(shared)


def inspect_credentials(credentials: Dict[str, Any]) -> Dict[str, Any]:
    """检查凭据字段并给出脱敏摘要；不会回传私钥或 PSK 本体。"""
    sn = credentials.get("sn") or credentials.get("SN") or ""
    pair_id = credentials.get("pair_id") or ""
    private_key = credentials.get("private_key") or ""
    device_public_key = credentials.get("device_public_key") or ""
    local_ip = credentials.get("local_ip") or ""

    result: Dict[str, Any] = {
        "sn": str(sn),
        "local_ip": str(local_ip),
        "pair_id_preview": str(pair_id)[:8] + "…" if pair_id else "",
        "has_private_key": bool(private_key),
        "has_device_public_key": bool(device_public_key),
        "psk_ready": False,
        "psk_fingerprint": None,
        "missing": [],
        "warning": None,
    }
    for name, value in (
        ("sn", sn),
        ("pair_id", pair_id),
        ("private_key", private_key),
        ("device_public_key", device_public_key),
    ):
        if not value:
            result["missing"].append(name)
    if result["missing"]:
        result["warning"] = "缺少字段：" + "、".join(result["missing"])
        return result

    try:
        psk = derive_external_psk(str(private_key), str(device_public_key), str(pair_id))
        result["psk_ready"] = True
        result["psk_fingerprint"] = hashlib.sha256(psk).hexdigest()[:16]
    except Exception as exc:
        result["warning"] = f"PSK 派生失败：{exc}"
    return result


MODE_PARAMS_MANUAL_GIMBAL_FOLLOW = bytes([1, 0, 0, 0, 2, 0, 0, 0, 0])
MODE_PARAMS_MANUAL_BODY_TURN = bytes([0, 0, 0, 0, 2, 0, 0, 0, 0])

PARAM_NAMES = {
    1: "最大速度 (m/s)",
    2: "最大转向角速度 (°/s)",
    3: "动力响应 (1/2/3)",
    16: "车身/底盘协同权重",
    17: "滤波参数",
    18: "最小转弯设置 (0/1)",
}


# ---------------------------------------------------------------------------
# 状态消息解码（重复字段保留全部实例）
# ---------------------------------------------------------------------------

def parse_fields_multi(buf: bytes) -> Dict[int, list]:
    result: Dict[int, list] = {}
    i = 0
    while i < len(buf):
        key, i = _read_varint(buf, i)
        tag, wire = key >> 3, key & 0x07
        if wire == 0:
            value, i = _read_varint(buf, i)
            entry = (wire, value)
        elif wire == 2:
            length, i = _read_varint(buf, i)
            value = buf[i:i + length]
            i += length
            entry = (wire, value)
        elif wire == 5:
            value = buf[i:i + 4]
            i += 4
            entry = (wire, value)
        elif wire == 1:
            value = buf[i:i + 8]
            i += 8
            entry = (wire, value)
        else:
            raise ValueError(f"不支持的 protobuf wire type: {wire}")
        result.setdefault(tag, []).append(entry)
    return result


def _last(fields: Dict[int, list], tag: int, default=None):
    values = fields.get(tag)
    return values[-1][1] if values else default


def _signed(value: int, bits: int) -> int:
    value = int(value) & ((1 << bits) - 1)
    if value & (1 << (bits - 1)):
        value -= 1 << bits
    return value


def _zigzag(value: int) -> int:
    """Protobuf sint32（使用简介机身状态字段表），不是补码 int32。"""
    value = int(value)
    return (value >> 1) ^ -(value & 1)


def _f32(value) -> float:
    if isinstance(value, (bytes, bytearray)) and len(value) == 4:
        return struct.unpack("<f", bytes(value))[0]
    return float(value or 0)


def _repeated_int(fields: Dict[int, list], tag: int, width: int = 0) -> list[int]:
    out: list[int] = []
    for wire, value in fields.get(tag, []):
        if wire == 2:
            data = bytes(value)
            if width:
                for i in range(0, len(data) - width + 1, width):
                    out.append(int.from_bytes(data[i:i + width], "little"))
            else:
                pos = 0
                while pos < len(data):
                    item, pos = _read_varint(data, pos)
                    out.append(item)
        elif wire == 0:
            out.append(int(value))
        elif wire == 5 and width == 4:
            out.append(struct.unpack("<I", bytes(value))[0])
        elif wire == 1 and width == 8:
            out.append(struct.unpack("<Q", bytes(value))[0])
    return out


def decode_envelope_data(payload: bytes) -> Dict[int, list]:
    top = parse_fields_multi(payload)
    data_chunks = [value for wire, value in top.get(2, []) if wire == 2]
    return parse_fields_multi(b"".join(data_chunks))


def decode_robot_status(payload: bytes) -> Dict[str, Any]:
    fields = decode_envelope_data(payload)
    obstacle = _last(fields, 4)
    return {
        "robot_state_code": _last(fields, 1, 0),
        "robot_state": {0: "Released", 1: "起身中", 2: "收纳中", 3: "Active"}.get(_last(fields, 1, 0), "未知"),
        "velocity": _zigzag(_last(fields, 2, 0)) / 100.0,
        "trip_odom": _f32(_last(fields, 3, b"\x00\x00\x00\x00")),
        "obstacle_distance": None if obstacle in (None, 0xFFFF) else int(obstacle),
        "pitch": _zigzag(_last(fields, 5, 0)) / 10.0,
        "gimbal": _zigzag(_last(fields, 6, 0)) / 10.0,
        "roll": _zigzag(_last(fields, 7, 0)) / 10.0,
        "height": _last(fields, 8, 0) / 10.0,
        "sport_mode": _last(fields, 9, 0),
        "abnormal_flags": _last(fields, 10, 0),
        "session_odom": _f32(_last(fields, 11, b"\x00\x00\x00\x00")),
    }


def decode_scheduler_status(payload: bytes) -> Dict[str, Any]:
    fields = decode_envelope_data(payload)
    mode = _last(fields, 1, 0)
    sub = _last(fields, 2, 0)
    labels = {
        (1, 0): "相机 · 手动", (1, 1): "相机 · 聚焦", (1, 2): "相机 · 跟随",
        (3, 0): "宠物 · 待机", (3, 2): "宠物 · 回基站",
    }
    return {
        "mode": mode,
        "sub_mode": sub,
        "label": labels.get((mode, sub), f"任务 {mode} / 子模式 {sub}"),
        "request_source": _last(fields, 3, 0),
        "locked": bool(_last(fields, 4, 0)),
        "paused": bool(_last(fields, 5, 0)),
        "ego_active": bool(_last(fields, 8, 0)),
        "obstacle_avoidance_flags": _last(fields, 9, 0),
    }


def decode_pmu_status(payload: bytes) -> Dict[str, Any]:
    fields = decode_envelope_data(payload)
    bits = _last(fields, 2, 0)
    return {
        "battery": _last(fields, 1, 0),
        "input_present": bool(bits & 0x01),
        "charging": bool(bits & 0x02),
        "abnormal_flags": _last(fields, 3, 0),
    }


def decode_hms_snapshot(payload: bytes) -> list[Dict[str, Any]]:
    fields = decode_envelope_data(payload)
    count = int(_last(fields, 2, 0))
    modules = _repeated_int(fields, 3)
    codes = _repeated_int(fields, 4)
    instances = _repeated_int(fields, 5)
    severities = _repeated_int(fields, 6)
    if not 0 <= count <= 256 or any(len(a) != count for a in (modules, codes, instances, severities)):
        raise ValueError("HMS 快照数组长度与 count 不符")
    return [
        {
            "module_id": modules[i] if i < len(modules) else 0,
            "fault_code": codes[i] if i < len(codes) else 0,
            "instance_id": instances[i] if i < len(instances) else 0,
            "severity": severities[i] if i < len(severities) else 0,
        }
        for i in range(min(count, 256))
    ]


def encode_hms_query(request_id: int, filter_kind: int = 0, module_id: int = 0) -> bytes:
    """app/status/hms/query_active：省略 header，request_id 非零。"""
    data = (
        field_varint(1, filter_kind)
        + field_varint(2, 0)
        + field_varint(3, module_id)
        + field_varint(4, request_id)
    )
    return encode_envelope(data, seq_num=None)


def decode_preview_rsp(payload: bytes) -> Dict[str, Any]:
    fields = decode_envelope_data(payload)
    return {"ret_code": _last(fields, 1, 0), "enabled": bool(_last(fields, 2, 0))}


def decode_preview_stream_mask(payload: bytes) -> int | None:
    return _last(decode_envelope_data(payload), 3)


def decode_sensor_batch(payload: bytes) -> dict:
    fields = decode_envelope_data(payload)
    if _last(fields, 1) != 1:
        raise ValueError("未知传感器批次版本")

    def vector(sample, tag, length):
        raw = b"".join(value for wire, value in sample.get(tag, []) if wire in (2, 5))
        if len(raw) != length * 4:
            raise ValueError("传感器向量长度无效")
        return struct.unpack(f"<{length}f", raw)

    result = {"batch_seq": _last(fields, 2)}
    for tag, name in ((3, "body_imu"), (4, "gimbal_imu"), (5, "joints")):
        samples = []
        for wire, raw in fields.get(tag, []):
            if wire != 2:
                raise ValueError("传感器样本格式无效")
            sample = parse_fields_multi(raw)
            row = {"sample_ts_ns": _last(sample, 1)}
            if tag == 5:
                row.update(position=vector(sample, 2, 7), velocity=vector(sample, 3, 7),
                           online_mask=_last(sample, 4, 0))
            else:
                row.update(gyro=vector(sample, 2, 3), accel=vector(sample, 3, 3),
                           euler=vector(sample, 4, 3), online=bool(_last(sample, 5, 0)))
            samples.append(row)
        result[name] = samples
    return result


def decode_mission_ack(payload: bytes) -> Dict[str, Any]:
    fields = decode_envelope_data(payload)
    return {
        "result_code": _last(fields, 1, 0),
        "current_mission_id": _last(fields, 2, 0),
        "current_sub_mode": _last(fields, 3, 0),
        "error_code": (_last(fields, 5, 0) << 8) | _last(fields, 4, 0),
    }
