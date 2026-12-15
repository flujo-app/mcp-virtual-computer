#!/usr/bin/env python3
"""Tiny binary WebSocket + HTTP proxy for VNC, audio, fast control, and frame streaming."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import struct
import time
from urllib.parse import parse_qs, urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HTTP_HEADER = 16_384
MAX_HTTP_BODY = 4 * 1024 * 1024
MAX_FRAME = 16 * 1024 * 1024
VNC_PATH_TOKEN = os.getenv("VNC_PATH_TOKEN", "").strip()
CONTROL_SOCKET = os.getenv("DESKTOP_CONTROL_SOCKET", "/run/user/1000/desktop-control.sock")
ALLOWED_CHANNELS = {"websockify", "audio", "control", "stream"}


async def read_http_request(
    reader: asyncio.StreamReader,
) -> tuple[str, str, str, dict[str, str]]:
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > MAX_HTTP_HEADER:
        raise ValueError("HTTP headers are too large")
    lines = raw.decode("latin-1").split("\r\n")
    request_parts = lines[0].split()
    if len(request_parts) < 2:
        raise ValueError("invalid HTTP request line")
    method = request_parts[0].upper()
    target = request_parts[1]
    split = urlsplit(target)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    return method, split.path, split.query, headers


async def send_http_json(
    writer: asyncio.StreamWriter,
    status: int,
    reason: str,
    payload: dict,
    *,
    keep_alive: bool = False,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        f"HTTP/1.1 {status} {reason}".encode("ascii"),
        b"Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}".encode("ascii"),
        b"Cache-Control: no-store",
        b"Connection: keep-alive" if keep_alive else b"Connection: close",
    ]
    writer.write(b"\r\n".join(headers) + b"\r\n\r\n" + body)
    await writer.drain()


async def upgrade_websocket(
    writer: asyncio.StreamWriter,
    headers: dict[str, str],
) -> None:
    key = headers.get("sec-websocket-key")
    if not key or headers.get("upgrade", "").lower() != "websocket":
        raise ValueError("not a WebSocket upgrade")
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest())
    response = [
        b"HTTP/1.1 101 Switching Protocols",
        b"Upgrade: websocket",
        b"Connection: Upgrade",
        b"Sec-WebSocket-Accept: " + accept,
    ]
    protocols = {
        item.strip()
        for item in headers.get("sec-websocket-protocol", "").split(",")
        if item.strip()
    }
    if "binary" in protocols:
        response.append(b"Sec-WebSocket-Protocol: binary")
    writer.write(b"\r\n".join(response) + b"\r\n\r\n")
    await writer.drain()


def authorized_channel(path: str) -> str | None:
    """Return the requested channel only when its optional path token matches."""
    pieces = [piece for piece in path.split("/") if piece]
    if VNC_PATH_TOKEN:
        if len(pieces) != 2 or not hmac.compare_digest(pieces[0], VNC_PATH_TOKEN):
            return None
        channel = pieces[1]
    else:
        if len(pieces) != 1:
            return None
        channel = pieces[0]
    return channel if channel in ALLOWED_CHANNELS else None


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first, second = await reader.readexactly(2)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    if length > MAX_FRAME:
        raise ValueError("WebSocket frame is too large")
    masked = bool(second & 0x80)
    mask = await reader.readexactly(4) if masked else b""
    payload = bytearray(await reader.readexactly(length))
    if masked:
        for index in range(length):
            payload[index] ^= mask[index % 4]
    return opcode, bytes(payload)


async def send_frame(writer: asyncio.StreamWriter, opcode: int, payload: bytes) -> None:
    length = len(payload)
    header = bytearray([0x80 | opcode])
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    writer.write(header + payload)
    await writer.drain()


async def call_control_daemon(
    payload: dict,
    *,
    socket_path: str = CONTROL_SOCKET,
    timeout: float = 90.0,
) -> dict:
    """Send one JSON command to the warm resident desktop-control Unix socket (or fallback exec)."""
    raw_line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    if hasattr(asyncio, "open_unix_connection") and os.path.exists(socket_path):
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(socket_path),
            timeout=5.0,
        )
        try:
            writer.write(raw_line)
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not reply:
                raise ConnectionError("desktop-control daemon closed connection")
            parsed = json.loads(reply.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("desktop-control daemon returned non-object JSON")
            return parsed
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    # Fallback when Unix socket daemon is not running yet.
    process = await asyncio.create_subprocess_exec(
        "python3",
        "/usr/local/bin/desktop-control",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(
        process.communicate(raw_line),
        timeout=timeout,
    )
    if process.returncode != 0:
        msg = (stderr or stdout).decode("utf-8", errors="replace").strip()
        return {"error": msg or "desktop-control failed"}
    parsed = json.loads(stdout.decode("utf-8"))
    if not isinstance(parsed, dict):
        return {"error": "desktop-control returned invalid JSON"}
    return parsed


def pack_stream_frame(header: dict, image_bytes: bytes) -> bytes:
    """Binary frame packet: [4-byte BE header length][UTF-8 JSON header][image bytes]."""
    raw_header = json.dumps(header, ensure_ascii=False).encode("utf-8")
    return struct.pack("!I", len(raw_header)) + raw_header + image_bytes


async def control_websocket_proxy(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
    *,
    dispatch_fn=call_control_daemon,
) -> None:
    """Full-duplex JSON-RPC control over one persistent WebSocket."""
    while True:
        opcode, payload = await read_frame(websocket_reader)
        if opcode == 0x8:
            return
        if opcode == 0x9:
            await send_frame(websocket_writer, 0xA, payload)
            continue
        if opcode not in {0x1, 0x2}:
            continue
        req_id = None
        try:
            request = json.loads(payload.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("Control payload must be a JSON object.")
            req_id = request.get("id")
            response = await dispatch_fn(request)
            if req_id is not None and "id" not in response:
                response = {"id": req_id, **response}
        except Exception as error:
            response = {"error": str(error)}
            if req_id is not None:
                response["id"] = req_id
        await send_frame(
            websocket_writer,
            0x1,
            json.dumps(response, ensure_ascii=False).encode("utf-8"),
        )


async def control_http_handler(
    method: str,
    headers: dict[str, str],
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    dispatch_fn=call_control_daemon,
) -> bool:
    """Handle one HTTP POST /<token>/control JSON-RPC call. Returns True if keep-alive."""
    keep_alive = headers.get("connection", "").lower() != "close"
    if method != "POST":
        await send_http_json(
            writer,
            405,
            "Method Not Allowed",
            {"error": "Use POST with a JSON body."},
            keep_alive=False,
        )
        return False
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        await send_http_json(
            writer, 400, "Bad Request", {"error": "Invalid Content-Length."}, keep_alive=False
        )
        return False
    if length <= 0 or length > MAX_HTTP_BODY:
        await send_http_json(
            writer, 413, "Payload Too Large", {"error": "Body size out of range."}, keep_alive=False
        )
        return False
    raw_body = await reader.readexactly(length)
    try:
        request = json.loads(raw_body.decode("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("Control payload must be a JSON object.")
    except Exception as error:
        await send_http_json(
            writer, 400, "Bad Request", {"error": str(error)}, keep_alive=keep_alive
        )
        return keep_alive
    try:
        response = await dispatch_fn(request)
    except Exception as error:
        await send_http_json(
            writer, 500, "Internal Server Error", {"error": str(error)}, keep_alive=keep_alive
        )
        return keep_alive
    status = 400 if response.get("error") else 200
    reason = "Bad Request" if status == 400 else "OK"
    await send_http_json(writer, status, reason, response, keep_alive=keep_alive)
    return keep_alive


async def stream_websocket_proxy(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
    query: str,
    *,
    dispatch_fn=call_control_daemon,
) -> None:
    """Stream delta-only WebP/JPEG desktop frames at up to 20 fps over WebSocket."""
    params = parse_qs(query, keep_blank_values=False)
    fps = max(1, min(20, int((params.get("fps") or ["12"])[0])))
    fmt = (params.get("format") or ["webp"])[0].lower()
    if fmt not in {"webp", "jpeg", "png"}:
        fmt = "webp"
    quality = max(30, min(95, int((params.get("quality") or ["72"])[0])))
    interval = 1.0 / fps

    async def pump_frames() -> None:
        last_hash: str | None = None
        last_sent = 0.0
        while True:
            tick = time.monotonic()
            probe = await dispatch_fn({"action": "screenshot", "hash_only": True})
            current_hash = str(probe.get("frame_hash") or "")
            force_keyframe = last_hash is None or (tick - last_sent) >= 2.0
            if current_hash != last_hash or force_keyframe:
                shot = await dispatch_fn(
                    {"action": "screenshot", "format": fmt, "quality": quality}
                )
                b64 = shot.get("image_base64")
                if isinstance(b64, str):
                    raw_img = base64.b64decode(b64)
                    last_hash = str(shot.get("frame_hash") or current_hash)
                    last_sent = tick
                    header = {
                        "width": int(shot.get("width") or 1280),
                        "height": int(shot.get("height") or 800),
                        "mime_type": str(shot.get("mime_type") or f"image/{fmt}"),
                        "frame_hash": last_hash,
                        "changed": True,
                        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    await send_frame(websocket_writer, 0x2, pack_stream_frame(header, raw_img))
            sleep_for = max(0.01, interval - (time.monotonic() - tick))
            await asyncio.sleep(sleep_for)

    tasks = {
        asyncio.create_task(websocket_control(websocket_reader, websocket_writer)),
        asyncio.create_task(pump_frames()),
    }
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def websocket_to_tcp(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
    tcp_writer: asyncio.StreamWriter,
) -> None:
    while True:
        opcode, payload = await read_frame(websocket_reader)
        if opcode == 0x8:
            return
        if opcode == 0x9:
            await send_frame(websocket_writer, 0xA, payload)
            continue
        if opcode in {0x0, 0x1, 0x2}:
            tcp_writer.write(payload)
            await tcp_writer.drain()


async def tcp_to_websocket(
    tcp_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
) -> None:
    while payload := await tcp_reader.read(65_536):
        await send_frame(websocket_writer, 0x2, payload)


async def websocket_control(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
) -> None:
    while True:
        opcode, payload = await read_frame(websocket_reader)
        if opcode == 0x8:
            return
        if opcode == 0x9:
            await send_frame(websocket_writer, 0xA, payload)


async def pulse_to_websocket(websocket_writer: asyncio.StreamWriter) -> None:
    process = await asyncio.create_subprocess_exec(
        "parec",
        "--raw",
        "--device=mcp_output.monitor",
        "--format=s16le",
        "--rate=48000",
        "--channels=2",
        "--latency-msec=40",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdout is not None
    try:
        while payload := await process.stdout.read(3840):
            await send_frame(websocket_writer, 0x2, payload)
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


async def audio_proxy(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
) -> None:
    tasks = {
        asyncio.create_task(websocket_control(websocket_reader, websocket_writer)),
        asyncio.create_task(pulse_to_websocket(websocket_writer)),
    }
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def proxy(
    websocket_reader: asyncio.StreamReader,
    websocket_writer: asyncio.StreamWriter,
    *,
    dispatch_fn=call_control_daemon,
) -> None:
    tcp_writer: asyncio.StreamWriter | None = None
    try:
        while True:
            method, path, query, headers = await read_http_request(websocket_reader)
            channel = authorized_channel(path)
            if channel is None:
                await send_http_json(
                    websocket_writer,
                    403,
                    "Forbidden",
                    {"error": "invalid channel or token"},
                    keep_alive=False,
                )
                return
            is_ws = headers.get("upgrade", "").lower() == "websocket"
            if channel == "control" and not is_ws:
                keep_alive = await control_http_handler(
                    method,
                    headers,
                    websocket_reader,
                    websocket_writer,
                    dispatch_fn=dispatch_fn,
                )
                if not keep_alive:
                    return
                continue
            await upgrade_websocket(websocket_writer, headers)
            if channel == "audio":
                await audio_proxy(websocket_reader, websocket_writer)
                return
            if channel == "control":
                await control_websocket_proxy(
                    websocket_reader, websocket_writer, dispatch_fn=dispatch_fn
                )
                return
            if channel == "stream":
                await stream_websocket_proxy(
                    websocket_reader,
                    websocket_writer,
                    query,
                    dispatch_fn=dispatch_fn,
                )
                return
            tcp_reader, tcp_writer = await asyncio.open_connection("127.0.0.1", 5900)
            tasks = {
                asyncio.create_task(
                    websocket_to_tcp(websocket_reader, websocket_writer, tcp_writer)
                ),
                asyncio.create_task(tcp_to_websocket(tcp_reader, websocket_writer)),
            }
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return
    except (asyncio.IncompleteReadError, ConnectionError, ValueError):
        pass
    finally:
        if tcp_writer is not None:
            tcp_writer.close()
            try:
                await tcp_writer.wait_closed()
            except ConnectionError:
                pass
        websocket_writer.close()
        try:
            await websocket_writer.wait_closed()
        except ConnectionError:
            pass


async def main() -> None:
    server = await asyncio.start_server(proxy, "0.0.0.0", 6080)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
