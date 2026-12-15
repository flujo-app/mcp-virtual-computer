"""Tests for live Xfce desktop helper requests, persistent control proxy, and visual settle."""

import asyncio
import base64
import importlib.util
import json
import struct
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets

from kilntainers.backends.base import ExecResult
from kilntainers.backends.test_utils import MockSandbox
from kilntainers.desktop_control import (
    DesktopControlClient,
    DesktopControlError,
    capture_screen,
    control_ws_url_from_desktop_url,
    desktop_action,
    desktop_batch,
    stream_ws_url_from_desktop_url,
    visible_terminal_execute,
)

DESKTOP_IMAGE_DIR = Path(__file__).parent / "desktop_image"


def _load_script_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, DESKTOP_IMAGE_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DesktopSandbox(MockSandbox):
    """Mock sandbox that advertises a live desktop endpoint."""

    @property
    def desktop_url(self) -> str:
        return "ws://127.0.0.1:49153/websockify"


async def test_desktop_action_serializes_payload() -> None:
    sandbox = DesktopSandbox(
        exec_results=[
            ExecResult(
                stdout=json.dumps({"ok": True, "x": 12, "y": 34}),
                stderr="",
                exit_code=0,
                exec_duration_ms=1,
            )
        ]
    )

    response = await desktop_action(sandbox, "click", {"x": 12, "y": 34})

    assert response["ok"] is True
    request = sandbox.exec_calls[0]
    assert request.args == ["python3", "/usr/local/bin/desktop-control"]
    assert json.loads(request.stdin or "{}") == {
        "action": "click",
        "x": 12,
        "y": 34,
    }


async def test_capture_screen_decodes_png() -> None:
    image = b"\x89PNG\r\n\x1a\nmock"
    sandbox = DesktopSandbox(
        exec_results=[
            ExecResult(
                stdout=json.dumps(
                    {
                        "mime_type": "image/png",
                        "image_base64": base64.b64encode(image).decode("ascii"),
                    }
                ),
                stderr="",
                exit_code=0,
                exec_duration_ms=1,
            )
        ]
    )

    assert await capture_screen(sandbox) == image


async def test_visible_terminal_maps_captured_result() -> None:
    sandbox = DesktopSandbox(
        exec_results=[
            ExecResult(
                stdout=json.dumps(
                    {
                        "stdout": "visible\n",
                        "stderr": "",
                        "exit_code": 0,
                        "exec_duration_ms": 22,
                    }
                ),
                stderr="",
                exit_code=0,
                exec_duration_ms=23,
            )
        ]
    )

    result = await visible_terminal_execute(
        sandbox,
        command="echo visible",
        args=None,
        stdin=None,
        working_directory="/workspace",
        timeout=30,
        output_limit=131_072,
    )

    assert result.stdout == "visible\n"
    assert result.exit_code == 0
    request = json.loads(sandbox.exec_calls[0].stdin or "{}")
    assert request["action"] == "terminal_execute"
    assert request["command"] == "echo visible"


async def test_desktop_action_rejects_headless_sandbox() -> None:
    with pytest.raises(DesktopControlError, match="DESKTOP_ENVIRONMENT=true"):
        await desktop_action(MockSandbox(), "snapshot")


def test_url_mapping_preserves_token_and_scheme() -> None:
    assert (
        control_ws_url_from_desktop_url("wss://vm.internal:6080/sec-tok/websockify")
        == "wss://vm.internal:6080/sec-tok/control"
    )
    assert (
        control_ws_url_from_desktop_url("ws://127.0.0.1:6080/websockify")
        == "ws://127.0.0.1:6080/control"
    )
    assert (
        stream_ws_url_from_desktop_url(
            "ws://127.0.0.1:6080/tok/websockify", fps=15, fmt="webp", quality=70
        )
        == "ws://127.0.0.1:6080/tok/stream?fps=15&format=webp&quality=70"
    )


def test_desktop_control_wait_for_settle_and_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_script_module("desktop_control_script", "desktop-control.py")

    # Simulate frame changing from h0 -> h1 -> h2 -> h2 -> h2 (stabilizes on h2)
    frames = iter(
        [
            {"frame_hash": "h1", "mime_type": "image/webp", "image_base64": "MQ=="},
            {"frame_hash": "h2", "mime_type": "image/webp", "image_base64": "Mg=="},
            {"frame_hash": "h2", "mime_type": "image/webp", "image_base64": "Mg=="},
            {"frame_hash": "h2", "mime_type": "image/webp", "image_base64": "Mg=="},
            {"frame_hash": "h2", "mime_type": "image/webp", "image_base64": "Mg=="},
        ]
    )
    last_f = {"frame_hash": "h2", "mime_type": "image/webp", "image_base64": "Mg=="}

    def fake_capture() -> dict[str, Any]:
        nonlocal last_f
        try:
            last_f = next(frames)
        except StopIteration:
            pass
        return last_f

    settled = mod.wait_for_settle(
        before_hash="h0",
        timeout_ms=1000,
        stable_ms=60,
        poll_ms=20,
        min_wait_ms=0,
        capture_fn=fake_capture,
    )
    assert settled["settled"] is True
    assert settled["changed"] is True
    assert settled["frame_hash"] == "h2"

    # Batch action execution + validation
    executed: list[tuple[str, dict[str, Any]]] = []

    def fake_single(payload: dict[str, Any]) -> dict[str, Any]:
        executed.append((payload["action"], payload))
        return {"ok": True}

    monkeypatch.setattr(mod, "_dispatch_single", fake_single)
    batch_res = mod.batch_action(
        {
            "steps": [
                {"action": "click", "x": 10, "y": 20},
                {"action": "sleep", "ms": 1},
                {"action": "type", "text": "hello"},
                {"action": "key", "keys": "Return"},
            ],
            "step_delay_ms": 0,
        }
    )
    assert batch_res["ok"] is True
    assert batch_res["count"] == 4
    assert [name for name, _ in executed] == ["click", "type", "key"]

    with pytest.raises(ValueError, match="not allowed inside batch"):
        mod.batch_action({"steps": [{"action": "batch", "steps": []}]})

    with pytest.raises(ValueError, match="Unsupported key token"):
        mod.key_action({"keys": "Return; rm -rf /"})


async def test_wsproxy_http_ws_control_and_stream_end_to_end() -> None:
    wsproxy = _load_script_module("wsproxy_script", "wsproxy.py")
    wsproxy.VNC_PATH_TOKEN = "secret-token-123"

    assert wsproxy.authorized_channel("/secret-token-123/control") == "control"
    assert wsproxy.authorized_channel("/secret-token-123/stream") == "stream"
    assert wsproxy.authorized_channel("/wrong-token/control") is None
    assert wsproxy.authorized_channel("/control") is None

    calls: list[dict[str, Any]] = []
    frame_counter = 0

    async def fake_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal frame_counter
        calls.append(payload)
        action = payload.get("action")
        if action == "ping":
            return {"ok": True, "version": 6}
        if action == "batch":
            return {"ok": True, "count": len(payload.get("steps", []))}
        if action == "screenshot":
            frame_counter += 1
            if payload.get("hash_only"):
                return {"frame_hash": f"fh-{frame_counter}", "width": 1280, "height": 800}
            return {
                "width": 1280,
                "height": 800,
                "mime_type": "image/webp",
                "frame_hash": f"fh-{frame_counter}",
                "image_base64": base64.b64encode(b"RIFFmockwebp").decode("ascii"),
            }
        if action == "fail":
            return {"error": "boom"}
        return {"ok": True, "action": action}

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await wsproxy.proxy(reader, writer, dispatch_fn=fake_dispatch)

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        # 1. HTTP POST /<token>/control (keep-alive + auth check)
        async with httpx.AsyncClient() as http:
            bad = await http.post(
                f"http://127.0.0.1:{port}/wrong/control",
                json={"action": "ping"},
            )
            assert bad.status_code == 403

            ok = await http.post(
                f"http://127.0.0.1:{port}/secret-token-123/control",
                json={"action": "ping"},
            )
            assert ok.status_code == 200
            assert ok.json() == {"ok": True, "version": 6}

        # 2. Persistent WebSocket /<token>/control via DesktopControlClient
        client = DesktopControlClient.from_desktop_url(
            f"ws://127.0.0.1:{port}/secret-token-123/websockify"
        )
        try:
            sandbox = DesktopSandbox()
            ping_res = await desktop_action(sandbox, "ping", client=client)
            assert ping_res["version"] == 6
            assert len(sandbox.exec_calls) == 0  # Zero exec calls!

            batch_res = await desktop_batch(
                sandbox,
                [{"action": "click", "x": 5, "y": 5}, {"action": "key", "keys": "Return"}],
                settle={"format": "webp"},
                client=client,
            )
            assert batch_res["count"] == 2
            assert len(sandbox.exec_calls) == 0

            with pytest.raises(DesktopControlError, match="boom"):
                await desktop_action(sandbox, "fail", client=client)
        finally:
            await client.close()

        # 3. High-FPS binary frame stream /<token>/stream
        stream_url = stream_ws_url_from_desktop_url(
            f"ws://127.0.0.1:{port}/secret-token-123/websockify",
            fps=20,
            fmt="webp",
            quality=70,
        )
        async with websockets.connect(stream_url) as ws:
            packet = await asyncio.wait_for(ws.recv(), timeout=3.0)
            assert isinstance(packet, bytes)
            header_len = struct.unpack("!I", packet[:4])[0]
            header = json.loads(packet[4 : 4 + header_len].decode("utf-8"))
            image_bytes = packet[4 + header_len :]
            assert header["mime_type"] == "image/webp"
            assert header["width"] == 1280
            assert image_bytes == b"RIFFmockwebp"
    finally:
        server.close()
        await server.wait_closed()

