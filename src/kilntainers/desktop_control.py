"""Live Xfce framebuffer, accessibility, input, fast persistent control, and terminal helpers."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import websockets

from kilntainers.backends.base import ExecRequest, ExecResult, Sandbox

SCREEN_IMAGE_URI = "computer://screen/current.png"
SCREEN_ACCESSIBILITY_URI = "computer://screen/accessibility.json"


class DesktopControlError(Exception):
    """Raised when the live desktop cannot complete an interaction."""


def control_ws_url_from_desktop_url(desktop_url: str) -> str:
    """Map ws(s)://host[:port][/token]/websockify -> ws(s)://host[:port][/token]/control."""
    parts = urlsplit(desktop_url)
    path = parts.path.rstrip("/")
    if path.endswith("/websockify"):
        new_path = path[: -len("/websockify")] + "/control"
    else:
        new_path = (path + "/control") if path else "/control"
    return urlunsplit((parts.scheme, parts.netloc, new_path, "", ""))


def stream_ws_url_from_desktop_url(
    desktop_url: str,
    *,
    fps: int = 12,
    fmt: str = "webp",
    quality: int = 72,
) -> str:
    """Map ws(s)://host[:port][/token]/websockify -> ws(s)://host[:port][/token]/stream?..."""
    parts = urlsplit(desktop_url)
    path = parts.path.rstrip("/")
    if path.endswith("/websockify"):
        new_path = path[: -len("/websockify")] + "/stream"
    else:
        new_path = (path + "/stream") if path else "/stream"
    query = f"fps={max(1, min(20, int(fps)))}&format={fmt}&quality={max(30, min(95, int(quality)))}"
    return urlunsplit((parts.scheme, parts.netloc, new_path, query, ""))


class DesktopControlClient:
    """Persistent WebSocket JSON-RPC client for sub-10ms desktop control (no per-click exec)."""

    def __init__(self, control_ws_url: str, *, connect_timeout: float = 5.0) -> None:
        self.control_ws_url = control_ws_url
        self._connect_timeout = connect_timeout
        self._ws: Any = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_desktop_url(
        cls, desktop_url: str, *, connect_timeout: float = 5.0
    ) -> DesktopControlClient:
        return cls(
            control_ws_url_from_desktop_url(desktop_url),
            connect_timeout=connect_timeout,
        )

    async def _ensure_connected(self) -> Any:
        if self._ws is not None and getattr(self._ws, "state", None) is not None:
            if str(self._ws.state.name).upper() == "OPEN":
                return self._ws
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._ws = await asyncio.wait_for(
            websockets.connect(self.control_ws_url, max_size=16 * 1024 * 1024),
            timeout=self._connect_timeout,
        )
        return self._ws

    async def call(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        req_id = uuid.uuid4().hex[:12]
        body = {"id": req_id, "action": action, **(payload or {})}
        async with self._lock:
            ws = await self._ensure_connected()
            try:
                await asyncio.wait_for(
                    ws.send(json.dumps(body, ensure_ascii=False)),
                    timeout=timeout,
                )
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except Exception:
                await self.close()
                raise
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise DesktopControlError(f"Desktop action '{action}' returned invalid JSON.")
        if response.get("error"):
            raise DesktopControlError(str(response["error"]))
        return response

    async def batch(
        self,
        steps: list[dict[str, Any]],
        *,
        step_delay_ms: int = 25,
        settle: bool | dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"steps": steps, "step_delay_ms": step_delay_ms}
        if settle is not None:
            payload["settle"] = settle
        return await self.call("batch", payload, timeout=timeout)

    async def screenshot(
        self,
        *,
        fmt: str = "webp",
        quality: int = 75,
        max_width: int | None = None,
        max_height: int | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"format": fmt, "quality": quality}
        if max_width is not None:
            payload["max_width"] = max_width
        if max_height is not None:
            payload["max_height"] = max_height
        return await self.call("screenshot", payload, timeout=timeout)

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass


async def desktop_action(
    sandbox: Sandbox,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    working_directory: str = "/workspace",
    timeout: int = 30,
    output_limit: int = 2 * 1024 * 1024,
    client: DesktopControlClient | None = None,
) -> dict[str, Any]:
    """Run one bundled desktop action (over fast persistent WS if provided, else exec) and decode JSON."""
    if sandbox.desktop_url is None:
        raise DesktopControlError("This tool requires DESKTOP_ENVIRONMENT=true.")
    if client is not None:
        try:
            return await client.call(action, payload, timeout=float(timeout))
        except DesktopControlError:
            raise
        except Exception:
            # Older desktop images without /control fall back transparently to sandbox.exec.
            pass
    request_payload = {"action": action, **(payload or {})}
    result = await sandbox.exec(
        ExecRequest(
            args=["python3", "/usr/local/bin/desktop-control"],
            stdin=json.dumps(request_payload),
            working_directory=working_directory,
            timeout=timeout,
            output_limit=output_limit,
        )
    )
    if result.exit_code != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise DesktopControlError(message or f"Desktop action '{action}' failed.")
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DesktopControlError(
            f"Desktop action '{action}' returned invalid JSON."
        ) from error
    if not isinstance(response, dict):
        raise DesktopControlError(
            f"Desktop action '{action}' returned an invalid response."
        )
    if response.get("error"):
        raise DesktopControlError(str(response["error"]))
    return response


async def desktop_batch(
    sandbox: Sandbox,
    steps: list[dict[str, Any]],
    *,
    step_delay_ms: int = 25,
    settle: bool | dict[str, Any] | None = None,
    timeout: int = 45,
    client: DesktopControlClient | None = None,
) -> dict[str, Any]:
    """Execute a batched sequence of micro-actions in one round-trip with optional visual settle."""
    payload: dict[str, Any] = {"steps": steps, "step_delay_ms": step_delay_ms}
    if settle is not None:
        payload["settle"] = settle
    return await desktop_action(sandbox, "batch", payload, timeout=timeout, client=client)


async def capture_screen(
    sandbox: Sandbox,
    *,
    fmt: str = "png",
    quality: int = 75,
    client: DesktopControlClient | None = None,
) -> bytes:
    """Capture the current X11 framebuffer as PNG, WebP, or JPEG bytes."""
    payload = None if fmt == "png" and quality == 75 else {"format": fmt, "quality": quality}
    response = await desktop_action(
        sandbox, "screenshot", payload, timeout=15, client=client
    )
    encoded = response.get("image_base64")
    if not isinstance(encoded, str):
        raise DesktopControlError("Desktop screenshot returned no image.")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as error:
        raise DesktopControlError("Desktop screenshot returned invalid image data.") from error


async def accessibility_snapshot(
    sandbox: Sandbox, *, client: DesktopControlClient | None = None
) -> dict[str, Any]:
    """Return a model-friendly AT-SPI snapshot of the visible desktop."""
    return await desktop_action(sandbox, "snapshot", timeout=20, client=client)


async def visible_terminal_execute(
    sandbox: Sandbox,
    *,
    command: str | None,
    args: list[str] | None,
    stdin: str | None,
    working_directory: str,
    timeout: int,
    output_limit: int,
    client: DesktopControlClient | None = None,
) -> ExecResult:
    """Execute exactly once in a visible Xfce terminal and capture the result."""
    response = await desktop_action(
        sandbox,
        "terminal_execute",
        {
            "command": command,
            "args": args,
            "stdin": stdin,
            "working_directory": working_directory,
            "timeout": timeout,
            "output_limit": output_limit,
        },
        working_directory=working_directory,
        timeout=timeout + 15,
        output_limit=max(262_144, output_limit * 3),
        client=client,
    )
    return ExecResult(
        stdout=str(response.get("stdout", "")),
        stderr=str(response.get("stderr", "")),
        exit_code=int(response.get("exit_code", 1)),
        exec_duration_ms=int(response.get("exec_duration_ms", 0)),
    )
