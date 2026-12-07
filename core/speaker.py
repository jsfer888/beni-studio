"""Render short speech locally and stream Opus over the Beni SDK."""

import asyncio
import base64
import io
import subprocess

from . import protocol

PCM_FRAME_BYTES = 960 * 2


class AudioTimeout(TimeoutError):
    pass


class OpusEncoder:
    def __init__(self):
        import av

        self.codec = av.CodecContext.create("libopus", "w")
        self.codec.sample_rate = 48000
        self.codec.layout = "mono"
        self.codec.format = "s16"
        self.codec.bit_rate = 32000
        self.codec.options = {"application": "voip", "frame_duration": "20"}
        self.codec.open()
        self.frame = av.AudioFrame(format="s16", layout="mono", samples=960)
        self.frame.sample_rate = 48000

    def encode(self, pcm):
        self.frame.planes[0].update(pcm)
        return [bytes(packet) for packet in self.codec.encode(self.frame)]


class Playback:
    def __init__(self, adapter):
        self.adapter = adapter
        self.session = adapter.business_session
        self.index = 0

    def connected(self):
        return (self.session is not None and self.session is self.adapter.business_session
                and self.adapter.state.get("connected"))

    async def set_open(self, enabled):
        if not self.connected():
            if enabled:
                raise ConnectionError("Beni 已断开")
            return
        adapter = self.adapter
        wire = protocol.encode_envelope(protocol.field_varint(1, int(not enabled)), adapter._next_seq())
        try:
            reply = await adapter._request("app/cmd/audio/op_req", "device/cmd/audio/op_rsp", wire)
        except TimeoutError as exc:
            action = "开启" if enabled else "关闭"
            raise AudioTimeout(f"Beni 未在 5 秒内确认{action}通话") from exc
        _, fields = protocol.decode_envelope(reply)
        if fields.get(1, 0) != 0:
            raise ValueError(f"Beni 通话操作失败，返回码 {fields[1]}")

    async def send(self, audio):
        if not self.connected():
            raise ConnectionError("Beni 已断开")
        if not 1 <= len(audio) <= 960:
            raise ValueError("Opus 音频帧无效")
        values = (0, 48000, 1, 20, self.index * 20, self.index + 1, len(audio))
        data = b"".join(protocol.field_varint(tag, value) for tag, value in enumerate(values, 1))
        payload = protocol.encode_envelope(data + protocol.field_bytes(8, audio))
        self.adapter._publish_business("app/data/audio/playback_data", payload)
        self.index += 1


def synthesize(text):
    script = """
Add-Type -AssemblyName System.Speech
$ErrorActionPreference = 'Stop'
$speech = New-Object System.Speech.Synthesis.SpeechSynthesizer
$stream = New-Object System.IO.MemoryStream
try {
    $voice = $speech.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'zh'
    } | Select-Object -First 1
    if ($voice) { $speech.SelectVoice($voice.VoiceInfo.Name) }
    $speech.SetOutputToWaveStream($stream)
    $bytes = [Convert]::FromBase64String([Console]::ReadLine())
    $speech.Speak([Text.Encoding]::UTF8.GetString($bytes))
    $speech.SetOutputToNull()
    $result = $stream.ToArray()
    [Console]::OpenStandardOutput().Write($result, 0, $result.Length)
} finally {
    $speech.Dispose()
    $stream.Dispose()
}
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    wave = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        input=base64.b64encode(text.encode("utf-8")) + b"\n",
        capture_output=True, check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
    ).stdout
    return encode_recording(wave)


def encode_recording(recording):
    import av

    ogg = subprocess.run(
        ["ffmpeg", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0",
         "-map", "0:a:0", "-t", "15", "-ar", "48000", "-ac", "1",
         "-c:a", "libopus", "-frame_duration", "20", "-f", "opus", "pipe:1"],
        input=recording, capture_output=True, check=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ).stdout
    with av.open(io.BytesIO(ogg)) as audio:
        return [bytes(packet) for packet in audio.demux(audio=0) if packet.size]


async def play(adapter, packets):
    if not packets or any(not 1 <= len(packet) <= 960 for packet in packets):
        raise ValueError("Opus 音频帧无效")

    playback = Playback(adapter)
    await playback.set_open(True)
    try:
        for audio in packets:
            await playback.send(audio)
            await asyncio.sleep(0.02)
    except BaseException:
        try:
            await playback.set_open(False)
        except Exception as exc:
            adapter.log("warn", f"播报中断后关闭通话失败：{exc}", "AUDIO")
        raise
    else:
        try:
            await playback.set_open(False)
        except AudioTimeout as exc:
            adapter.log("warn", f"音频已发送。{exc}", "AUDIO")
            return "音频已发送，Beni 未确认关闭通话"
    return "音频已发送，请以 Beni 实际外放为准"


def stream_microphone(ws, connection, reader, adapter, current_session):
    from wsproto.connection import ConnectionState
    from wsproto.events import BytesMessage, CloseConnection, Ping, TextMessage

    playback = Playback(adapter)
    opened = False
    frame = bytearray()

    def send(event):
        connection.sendall(ws.send(event))

    try:
        encoder = OpusEncoder()
        adapter._run(playback.set_open(True), timeout=6)
        opened = True
        send(TextMessage(data="ready"))
        while current_session() and playback.connected():
            data = reader.read1(4096)
            if not data:
                return
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, CloseConnection):
                    send(event.response())
                    return
                if isinstance(event, Ping):
                    send(event.response())
                    continue
                if not isinstance(event, BytesMessage) or len(frame) + len(event.data) > PCM_FRAME_BYTES:
                    send(CloseConnection(code=1003, reason="录音格式无效"))
                    return
                frame.extend(event.data)
                if not event.message_finished:
                    continue
                if len(frame) != PCM_FRAME_BYTES:
                    send(CloseConnection(code=1003, reason="录音帧长度无效"))
                    return
                if not current_session():
                    raise ConnectionError("Beni 已断开")
                for packet in encoder.encode(frame):
                    adapter._run(playback.send(packet), timeout=1)
                frame.clear()
        raise ConnectionError("Beni 已断开")
    except Exception as exc:
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            adapter.log("warn", f"Beni 对讲结束：{type(exc).__name__}: {exc}", "AUDIO")
        if ws.state is ConnectionState.OPEN:
            reason = "录音连接超时" if isinstance(exc, TimeoutError) else "Beni 对讲中断"
            try:
                send(CloseConnection(code=1011, reason=reason))
            except OSError:
                pass
    finally:
        if opened and current_session() and playback.connected():
            try:
                adapter._run(playback.set_open(False), timeout=6)
            except Exception as exc:
                adapter.log("warn", f"Beni 对讲关闭失败：{type(exc).__name__}: {exc}", "AUDIO")
