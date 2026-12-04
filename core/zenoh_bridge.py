"""把 Zenoh 会话桥接到任意字节通道（TLS socket 或 WebRTC DataChannel）。

Zenoh 本身只认识 TCP/UDP 等 link；Beni 把 Zenoh 字节流放进 DataChannel。
因此在本机开一个 TCP 监听口给 Zenoh 连接，再把字节双向转发到实际通道。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from typing import Any, Awaitable, Callable, Optional

import zenoh


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return int(port)


class StreamBridge:
    def __init__(self, name: str, remote_send: Callable[[bytes], Awaitable[None]], loop: asyncio.AbstractEventLoop):
        self.name = name
        self.remote_send = remote_send
        self.loop = loop
        self.port = _free_port()
        self.server: Optional[asyncio.AbstractServer] = None
        self.writers: set[asyncio.StreamWriter] = set()
        self.pending: list[bytes] = []

    @property
    def endpoint(self) -> str:
        return f"tcp/127.0.0.1:{self.port}"

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._on_local, "127.0.0.1", self.port)

    async def _on_local(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.add(writer)
        for chunk in list(self.pending):
            try:
                writer.write(chunk)
            except Exception:
                pass
        self.pending.clear()
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await self.remote_send(data)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception:
            pass
        finally:
            self.writers.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    def push_remote(self, data: bytes) -> None:
        """来自 TLS/DataChannel 的字节写回本地 Zenoh TCP 连接。"""
        if not data:
            return
        if not self.writers:
            self.pending.append(data)
            return
        for writer in list(self.writers):
            try:
                writer.write(data)
            except Exception:
                self.writers.discard(writer)

    async def close(self) -> None:
        if self.server:
            self.server.close()
            try:
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None
        for writer in list(self.writers):
            try:
                writer.close()
            except Exception:
                pass
        self.writers.clear()
        self.pending.clear()

    async def drain_remote(self) -> None:
        """等待已接收的下行字节写入本机 Zenoh socket，不关闭解析链路。"""
        for writer in list(self.writers):
            await writer.drain()


async def wait_signaling_answer(queue: asyncio.Queue, closed: asyncio.Event, timeout: float = 20) -> dict:
    """EOF 不缩短 answer 的原始期限，让已入桥的字节继续解码。"""
    try:
        return await asyncio.wait_for(queue.get(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        if closed.is_set():
            raise RuntimeError("TLS 信令已结束，原始等待期限内未解码出 SDP answer；请核对下行抓包") from exc
        raise RuntimeError("等待 SDP answer 超时；未自动重复发送 offer") from exc


def open_peer_session(bridge: StreamBridge) -> Any:
    """打开一个只连接本地桥接端口的 Zenoh peer 会话。"""
    config = {
        "mode": "peer",
        "connect": {"endpoints": [bridge.endpoint]},
        "scouting": {"multicast": {"enabled": False}},
    }
    # 字节桥没有直接访问对端共享内存或拓扑监听端口的能力。
    # 保留旧配置供对比；minimal 是兼容性实验，不能当作设备端要求。
    if os.environ.get("BENI_ZENOH_MODE", "minimal") == "minimal":
        config["listen"] = {"endpoints": []}
        config["scouting"]["gossip"] = {"enabled": False}
        config["transport"] = {
            "shared_memory": {"enabled": False},
            "unicast": {"qos": {"enabled": False}},
        }
    conf = zenoh.Config.from_json5(json.dumps(config))
    return zenoh.open(conf)


def subscriber_to_queue(session: Any, key: str, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> Any:
    def handler(sample: Any) -> None:
        try:
            attachment = bytes(sample.attachment) if sample.attachment is not None else b""
        except Exception:
            attachment = b""
        item = {
            "key": str(sample.key_expr),
            "payload": bytes(sample.payload),
            "attachment": attachment,
        }
        loop.call_soon_threadsafe(queue.put_nowait, item)

    # 排除本机会话自己的 PUT；否则 offer 会被误报为机器人下行。
    return session.declare_subscriber(key, handler, allowed_origin=zenoh.Locality.REMOTE)


def publish(
    session: Any,
    key: str,
    payload: bytes,
    *,
    encoding: Any = None,
    attachment: Optional[bytes] = None,
) -> None:
    kwargs: dict[str, Any] = {}
    if encoding is not None:
        kwargs["encoding"] = encoding
    if attachment is not None:
        kwargs["attachment"] = zenoh.ZBytes(attachment)
    session.put(key, payload, **kwargs)
