#!/usr/bin/env python3
"""Control and inspect the real Xfce desktop through X11 and AT-SPI."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

os.environ.setdefault("DISPLAY", ":99")
os.environ.setdefault("NO_AT_BRIDGE", "0")
os.environ.setdefault("GTK_MODULES", "atk-bridge")

TERMINAL_SESSION_DIR = Path("/tmp/mcp-visible-terminal-session")
TERMINAL_SESSION_TITLE = "MCP Terminal"
DEFAULT_DAEMON_SOCKET = Path(
    os.environ.get("DESKTOP_CONTROL_SOCKET", "/run/user/1000/desktop-control.sock")
)
DAEMON_VERSION = 6
MAX_BATCH_STEPS = 25
ALLOWED_IMAGE_FORMATS = {"png", "webp", "jpeg"}
_DISPATCH_LOCK = threading.Lock()
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_+ -]{1,80}$")


def run(
    *args: str,
    timeout: float = 10,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=os.environ,
    )


def key(*keys: str) -> None:
    run("xdotool", "key", "--clearmodifiers", *keys)


def type_text(value: str, *, delay: int = 2) -> None:
    lines = value.split("\n")
    for index, line in enumerate(lines):
        if line:
            run(
                "xdotool",
                "type",
                "--clearmodifiers",
                "--delay",
                str(delay),
                "--",
                line,
                timeout=max(10, len(line) * max(delay, 1) / 500 + 5),
            )
        if index < len(lines) - 1:
            key("Return")


def window_id_text(value: int) -> str:
    return f"0x{value:08x}"


def list_windows() -> list[dict[str, Any]]:
    active_output = run(
        "xprop", "-root", "_NET_ACTIVE_WINDOW", check=False
    ).stdout
    active_match = re.search(r"0x[0-9a-fA-F]+", active_output)
    active_id = int(active_match.group(0), 16) if active_match else 0
    output = run("wmctrl", "-lGx", check=False).stdout
    windows: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        raw_id, desktop, x, y, width, height, wm_class, title = parts
        numeric_id = int(raw_id, 16)
        state_output = run(
            "xprop", "-id", raw_id, "_NET_WM_STATE", check=False
        ).stdout
        states = [
            state.removeprefix("_NET_WM_STATE_").lower()
            for state in re.findall(r"_NET_WM_STATE_[A-Z_]+", state_output)
        ]
        windows.append(
            {
                "window_id": window_id_text(numeric_id),
                "desktop": int(desktop),
                "x": int(x),
                "y": int(y),
                "width": int(width),
                "height": int(height),
                "wm_class": wm_class,
                "title": title,
                "active": numeric_id == active_id,
                "states": states,
            }
        )
    return windows


def resolve_window(selector: str) -> dict[str, Any]:
    windows = list_windows()
    value = selector.strip()
    try:
        numeric_id = int(value, 0)
    except ValueError:
        numeric_id = -1
    if numeric_id >= 0:
        for window in windows:
            if int(str(window["window_id"]), 16) == numeric_id:
                return window
        raise ValueError(f"Window '{selector}' was not found.")

    folded = value.casefold()
    exact = [
        window
        for window in windows
        if str(window["title"]).casefold() == folded
        or str(window["wm_class"]).casefold() == folded
    ]
    matches = exact or [
        window
        for window in windows
        if folded in str(window["title"]).casefold()
        or folded in str(window["wm_class"]).casefold()
    ]
    if not matches:
        raise ValueError(f"Window '{selector}' was not found.")
    if len(matches) > 1:
        choices = ", ".join(str(window["window_id"]) for window in matches[:8])
        raise ValueError(f"Window selector is ambiguous; use one of: {choices}.")
    return matches[0]


def atspi_desktop() -> Any:
    import pyatspi  # ty: ignore[unresolved-import]

    return pyatspi.Registry.getDesktop(0)


def node_at_ref(ref: str) -> Any:
    if not ref.startswith("atspi:"):
        raise ValueError("Element references must start with 'atspi:'.")
    raw_path = ref.removeprefix("atspi:")
    indices = [int(value) for value in raw_path.split("/") if value != ""]
    node = atspi_desktop()
    for index in indices:
        if index < 0 or index >= node.childCount:
            raise ValueError(f"Accessibility element '{ref}' is no longer available.")
        node = node.getChildAtIndex(index)
    return node


def node_bounds(node: Any) -> dict[str, int] | None:
    try:
        import pyatspi  # ty: ignore[unresolved-import]

        extents = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        if (
            extents.width <= 0
            or extents.height <= 0
            or extents.x + extents.width <= 0
            or extents.y + extents.height <= 0
            or extents.x >= 1280
            or extents.y >= 800
        ):
            return None
        return {
            "x": int(extents.x),
            "y": int(extents.y),
            "width": int(extents.width),
            "height": int(extents.height),
        }
    except Exception:
        return None


def node_actions(node: Any) -> list[str]:
    try:
        actions = node.queryAction()
        return [actions.getName(index) for index in range(actions.nActions)]
    except Exception:
        return []


def accessibility_snapshot(max_nodes: int = 600) -> dict[str, Any]:
    import pyatspi  # ty: ignore[unresolved-import]

    desktop = atspi_desktop()
    flat: list[dict[str, Any]] = []
    lines: list[str] = []
    truncated = False

    meaningful_roles = {
        "application",
        "frame",
        "dialog",
        "alert",
        "terminal",
        "push button",
        "toggle button",
        "check box",
        "radio button",
        "combo box",
        "entry",
        "text",
        "password text",
        "menu",
        "menu item",
        "page tab",
        "list",
        "list item",
        "table",
        "table cell",
        "tree",
        "tree item",
        "link",
        "icon",
        "label",
    }

    def walk(node: Any, path: list[int], depth: int, parent_ref: str | None) -> None:
        nonlocal truncated
        if len(flat) >= max_nodes:
            truncated = True
            return
        try:
            role = node.getRoleName() or "unknown"
            name = (node.name or "").strip()
            states = node.getState()
            showing = states.contains(pyatspi.STATE_SHOWING)
            focused = states.contains(pyatspi.STATE_FOCUSED)
            focusable = states.contains(pyatspi.STATE_FOCUSABLE)
            enabled = states.contains(pyatspi.STATE_ENABLED)
            bounds = node_bounds(node)
            actions = node_actions(node)
            include = (
                depth <= 1
                or role in meaningful_roles
                or bool(name)
                or bool(actions)
                or focused
            ) and (depth <= 1 or showing or focused)
            current_parent = parent_ref
            if include:
                ref = "atspi:" + "/".join(str(index) for index in path)
                item: dict[str, Any] = {
                    "ref": ref,
                    "parent_ref": parent_ref,
                    "role": role,
                    "name": name,
                    "focused": focused,
                    "focusable": focusable,
                    "enabled": enabled,
                }
                if bounds:
                    item["bounds"] = bounds
                if actions:
                    item["actions"] = actions
                flat.append(item)
                current_parent = ref
                attributes = [f"ref={ref}"]
                if bounds:
                    attributes.append(
                        "bounds="
                        f"{bounds['x']},{bounds['y']},{bounds['width']},{bounds['height']}"
                    )
                if focused:
                    attributes.append("focused")
                if actions:
                    attributes.append("actions=" + ",".join(actions))
                quoted_name = f' "{name}"' if name else ""
                lines.append(
                    f"{'  ' * min(depth, 12)}- {role}{quoted_name} "
                    f"[{' '.join(attributes)}]"
                )
            if depth >= 12:
                return
            child_count = min(int(node.childCount), 200)
            for index in range(child_count):
                if len(flat) >= max_nodes:
                    truncated = True
                    return
                try:
                    child = node.getChildAtIndex(index)
                    walk(child, [*path, index], depth + 1, current_parent)
                except Exception:
                    continue
        except Exception:
            return

    for app_index in range(min(int(desktop.childCount), 80)):
        try:
            walk(desktop.getChildAtIndex(app_index), [app_index], 0, None)
        except Exception:
            continue
    return {
        "format": "at-spi-snapshot-v1",
        "generated_at": time.time(),
        "width": 1280,
        "height": 800,
        "truncated": truncated,
        "snapshot": "\n".join(lines),
        "elements": flat,
    }


def point_from_payload(payload: dict[str, Any]) -> tuple[int, int]:
    element = payload.get("element")
    if element:
        node = node_at_ref(str(element))
        bounds = node_bounds(node)
        if bounds is None:
            raise ValueError(f"Element '{element}' has no clickable screen bounds.")
        return (
            bounds["x"] + bounds["width"] // 2,
            bounds["y"] + bounds["height"] // 2,
        )
    if payload.get("x") is None or payload.get("y") is None:
        raise ValueError("Provide either element or both x and y coordinates.")
    return int(payload["x"]), int(payload["y"])


def _grab_root_pixbuf() -> Any:
    import gi  # ty: ignore[unresolved-import]

    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk  # ty: ignore[unresolved-import]

    window = Gdk.get_default_root_window()
    if window is None:
        raise RuntimeError("The X11 root window is unavailable.")
    pixbuf = Gdk.pixbuf_get_from_window(
        window, 0, 0, window.get_width(), window.get_height()
    )
    if pixbuf is None:
        raise RuntimeError("The X11 framebuffer could not be captured.")
    return pixbuf


def _pixbuf_to_pil(pixbuf: Any) -> Any:
    from PIL import Image  # ty: ignore[unresolved-import]

    width = int(pixbuf.get_width())
    height = int(pixbuf.get_height())
    rowstride = int(pixbuf.get_rowstride())
    channels = int(pixbuf.get_n_channels())
    pixels = bytes(pixbuf.get_pixels())
    mode = "RGBA" if channels == 4 else "RGB"
    image = Image.frombuffer(mode, (width, height), pixels, "raw", mode, rowstride, 1)
    if mode == "RGBA":
        image = image.convert("RGB")
    return image


def _frame_hash_from_pixbuf(pixbuf: Any, pil_image: Any | None = None) -> str:
    """Fast perceptual/downsampled SHA-256 fingerprint for visual-stability & delta detection."""
    if pil_image is not None:
        thumb = pil_image.resize((64, 40))
        return hashlib.sha256(thumb.tobytes()).hexdigest()[:24]
    try:
        from gi.repository import GdkPixbuf  # ty: ignore[unresolved-import]

        scaled = pixbuf.scale_simple(64, 40, GdkPixbuf.InterpType.NEAREST)
        if scaled is not None:
            return hashlib.sha256(bytes(scaled.get_pixels())).hexdigest()[:24]
    except Exception:
        pass
    raw = bytes(pixbuf.get_pixels())
    return hashlib.sha256(raw[::64]).hexdigest()[:24]


def _encode_pixbuf(
    pixbuf: Any,
    *,
    fmt: str = "png",
    quality: int = 75,
    max_width: int | None = None,
    max_height: int | None = None,
    hash_only: bool = False,
) -> dict[str, Any]:
    fmt = fmt.lower().strip()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise ValueError("format must be png, webp, or jpeg.")
    quality = max(20, min(100, int(quality)))
    width = int(pixbuf.get_width())
    height = int(pixbuf.get_height())

    pil_image = None
    try:
        pil_image = _pixbuf_to_pil(pixbuf)
    except Exception:
        pil_image = None

    frame_hash = _frame_hash_from_pixbuf(pixbuf, pil_image)
    if hash_only:
        return {
            "width": width,
            "height": height,
            "frame_hash": frame_hash,
        }

    if pil_image is not None:
        target = pil_image
        if max_width or max_height:
            mw = int(max_width or width)
            mh = int(max_height or height)
            if width > mw or height > mh:
                target = pil_image.copy()
                target.thumbnail((mw, mh))
        buf = io.BytesIO()
        if fmt == "webp":
            target.save(buf, format="WEBP", quality=quality, method=1)
            mime_type = "image/webp"
        elif fmt == "jpeg":
            target.save(buf, format="JPEG", quality=quality, optimize=False)
            mime_type = "image/jpeg"
        else:
            target.save(buf, format="PNG", compress_level=3)
            mime_type = "image/png"
        encoded = buf.getvalue()
        return {
            "mime_type": mime_type,
            "width": target.width,
            "height": target.height,
            "source_width": width,
            "source_height": height,
            "frame_hash": frame_hash,
            "image_base64": base64.b64encode(encoded).decode("ascii"),
        }

    # Fallback when Pillow is unavailable: Gdk supports png and jpeg natively.
    gdk_fmt = "jpeg" if fmt in {"jpeg", "webp"} else "png"
    option_keys = ["quality"] if gdk_fmt == "jpeg" else []
    option_vals = [str(quality)] if gdk_fmt == "jpeg" else []
    success, data = pixbuf.save_to_bufferv(gdk_fmt, option_keys, option_vals)
    if not success:
        raise RuntimeError("The X11 framebuffer could not be encoded.")
    return {
        "mime_type": f"image/{gdk_fmt}",
        "width": width,
        "height": height,
        "source_width": width,
        "source_height": height,
        "frame_hash": frame_hash,
        "image_base64": base64.b64encode(bytes(data)).decode("ascii"),
    }


def screenshot(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    opts = payload or {}
    pixbuf = _grab_root_pixbuf()
    return _encode_pixbuf(
        pixbuf,
        fmt=str(opts.get("format", "png")),
        quality=int(opts.get("quality", 75)),
        max_width=int(opts["max_width"]) if opts.get("max_width") else None,
        max_height=int(opts["max_height"]) if opts.get("max_height") else None,
        hash_only=bool(opts.get("hash_only", False)),
    )


def wait_for_settle(
    before_hash: str | None = None,
    *,
    timeout_ms: int = 2500,
    stable_ms: int = 150,
    poll_ms: int = 50,
    min_wait_ms: int = 40,
    no_change_grace_ms: int = 280,
    fmt: str = "webp",
    quality: int = 75,
    max_width: int | None = None,
    max_height: int | None = None,
    capture_fn: Any = None,
) -> dict[str, Any]:
    """Wait until the screen updates and stays visually stable, then return that frame."""
    timeout_s = max(0.05, min(15.0, int(timeout_ms) / 1000.0))
    stable_s = max(0.04, min(2.0, int(stable_ms) / 1000.0))
    poll_s = max(0.02, min(0.25, int(poll_ms) / 1000.0))
    min_wait_s = max(0.0, min(1.0, int(min_wait_ms) / 1000.0))
    grace_s = max(stable_s, min(timeout_s, int(no_change_grace_ms) / 1000.0))

    started = time.monotonic()
    if min_wait_s > 0:
        time.sleep(min_wait_s)

    changed = False
    last_hash: str | None = None
    stable_since = time.monotonic()
    last_pixbuf: Any = None
    last_sample: dict[str, Any] | None = None

    while True:
        now = time.monotonic()
        if capture_fn is not None:
            sample = capture_fn()
            current_hash = str(sample["frame_hash"])
            last_sample = sample
        else:
            last_pixbuf = _grab_root_pixbuf()
            current_hash = _frame_hash_from_pixbuf(last_pixbuf)

        if before_hash is not None and current_hash != before_hash:
            changed = True
        if current_hash != last_hash:
            last_hash = current_hash
            stable_since = now

        elapsed = now - started
        stable_for = now - stable_since
        if changed and stable_for >= stable_s:
            settled = True
            break
        if not changed and elapsed >= grace_s and stable_for >= stable_s:
            settled = True
            break
        if elapsed >= timeout_s:
            settled = False
            break
        time.sleep(min(poll_s, max(0.005, timeout_s - elapsed)))

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if capture_fn is not None:
        frame = dict(last_sample or {})
    else:
        pixbuf = last_pixbuf if last_pixbuf is not None else _grab_root_pixbuf()
        frame = _encode_pixbuf(
            pixbuf,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            max_height=max_height,
        )
    frame.update({"settled": settled, "changed": changed, "elapsed_ms": elapsed_ms})
    return frame


def key_action(payload: dict[str, Any]) -> dict[str, Any]:
    raw_keys = payload.get("keys")
    if isinstance(raw_keys, list):
        tokens = [str(item).strip() for item in raw_keys if str(item).strip()]
    else:
        tokens = [tok for tok in str(raw_keys or "").strip().split() if tok]
    if not tokens:
        raise ValueError("key action requires non-empty keys.")
    for token in tokens:
        if not _SAFE_KEY_RE.match(token):
            raise ValueError(f"Unsupported key token '{token}'.")
    key(*tokens)
    return {"ok": True, "keys": tokens}


def batch_action(payload: dict[str, Any]) -> dict[str, Any]:
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("batch action requires a non-empty steps list.")
    if len(steps) > MAX_BATCH_STEPS:
        raise ValueError(f"batch action allows at most {MAX_BATCH_STEPS} steps.")
    default_delay_ms = max(0, min(1000, int(payload.get("step_delay_ms", 25))))
    results: list[dict[str, Any]] = []
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, dict):
            raise ValueError(f"Batch step {index} must be an object.")
        step_action = str(raw_step.get("action", ""))
        if step_action in {"batch", "terminal_execute"}:
            raise ValueError(f"Action '{step_action}' is not allowed inside batch.")
        if step_action == "sleep":
            ms = max(0, min(5000, int(raw_step.get("ms", 100))))
            time.sleep(ms / 1000.0)
            results.append({"ok": True, "action": "sleep", "ms": ms})
        else:
            step_result = _dispatch_single(raw_step)
            results.append({"action": step_action, **step_result})
        if index < len(steps) - 1 and default_delay_ms > 0:
            time.sleep(default_delay_ms / 1000.0)
    return {"ok": True, "count": len(results), "results": results}


def click(payload: dict[str, Any]) -> dict[str, Any]:
    x, y = point_from_payload(payload)
    button_names = {"left": "1", "middle": "2", "right": "3"}
    button = button_names.get(str(payload.get("button", "left")))
    if button is None:
        raise ValueError("button must be left, middle, or right.")
    clicks = max(1, min(3, int(payload.get("clicks", 1))))
    run("xdotool", "mousemove", str(x), str(y))
    run("xdotool", "click", "--repeat", str(clicks), "--delay", "120", button)
    return {"ok": True, "x": x, "y": y, "button": payload.get("button", "left"), "clicks": clicks}


def type_action(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("element"):
        click({"element": payload["element"], "button": "left", "clicks": 1})
    if payload.get("clear"):
        key("ctrl+a")
    value = str(payload.get("text", ""))
    type_text(value, delay=max(0, min(100, int(payload.get("delay_ms", 2)))))
    if payload.get("press_enter"):
        key("Return")
    return {"ok": True, "characters": len(value), "pressed_enter": bool(payload.get("press_enter"))}


def scroll(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("element") or payload.get("x") is not None:
        x, y = point_from_payload(payload)
        run("xdotool", "mousemove", str(x), str(y))
    direction = str(payload.get("direction", "down"))
    buttons = {"up": "4", "down": "5", "left": "6", "right": "7"}
    if direction not in buttons:
        raise ValueError("direction must be up, down, left, or right.")
    amount = max(1, min(50, int(payload.get("amount", 3))))
    run("xdotool", "click", "--repeat", str(amount), "--delay", "45", buttons[direction])
    return {"ok": True, "direction": direction, "amount": amount}


def window_action(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload["action"])
    window = resolve_window(str(payload["window"]))
    window_id = str(window["window_id"])
    if action == "switch_window":
        run("wmctrl", "-ia", window_id)
    elif action == "move_window":
        width = int(payload.get("width") or window["width"])
        height = int(payload.get("height") or window["height"])
        geometry = f"0,{int(payload['x'])},{int(payload['y'])},{width},{height}"
        run("wmctrl", "-ir", window_id, "-e", geometry)
    elif action == "maximize_window":
        run("wmctrl", "-ir", window_id, "-b", "add,maximized_vert,maximized_horz")
    elif action == "restore_window":
        run("wmctrl", "-ir", window_id, "-b", "remove,maximized_vert,maximized_horz")
        run("wmctrl", "-ia", window_id)
    elif action == "minimize_window":
        run("xdotool", "windowminimize", window_id)
    elif action == "close_window":
        run("wmctrl", "-ic", window_id)
    else:
        raise ValueError(f"Unknown window action '{action}'.")
    time.sleep(0.2)
    return {"ok": True, "action": action, "window": window}


def write_terminal_result(result_path: Path, result: dict[str, Any]) -> None:
    """Publish a terminal result atomically so the caller never reads half JSON."""
    temporary_path = result_path.with_name(f".{result_path.name}.tmp")
    temporary_path.write_text(json.dumps(result), encoding="utf-8")
    os.replace(temporary_path, result_path)


def terminal_runner(payload_path: Path) -> int:
    """Run one process inside the visible terminal and atomically record its result."""
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    command = payload.get("command")
    args = payload.get("args")
    if command is not None:
        command_line = str(command)
        process_args: str | list[str] = command_line
        use_shell = True
    elif isinstance(args, list) and args:
        process_args = [str(value) for value in args]
        command_line = shlex.join(process_args)
        use_shell = False
    else:
        raise ValueError("terminal_execute requires command or args.")

    working_directory = str(payload.get("working_directory") or "/workspace")
    if not Path(working_directory).is_dir():
        raise ValueError(f"Working directory '{working_directory}' does not exist.")
    timeout = max(1, int(payload.get("timeout") or 120))
    output_limit = max(1, int(payload.get("output_limit") or 2 * 1024 * 1024))
    result_path = Path(str(payload["result_path"]))
    stdout_buffer = bytearray()
    stderr_buffer = bytearray()

    get_euid = getattr(os, "geteuid", None)
    is_root = get_euid is not None and get_euid() == 0
    username = "root" if is_root else os.environ.get("USER", "computer")
    prompt_marker = "#" if is_root else "$"
    prompt = f"{username}@{socket.gethostname()}:{working_directory}{prompt_marker} "
    sys.stdout.write("\033[1;32m" + prompt + "\033[0m")
    sys.stdout.flush()
    for character in command_line:
        sys.stdout.write(character)
        sys.stdout.flush()
        time.sleep(0.002)
    sys.stdout.write("\n")
    sys.stdout.flush()

    started = time.monotonic()
    process = subprocess.Popen(
        process_args,
        shell=use_shell,
        executable="/bin/bash" if use_shell else None,
        cwd=working_directory,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def pump(source: Any, destination: Any, capture: bytearray) -> None:
        while True:
            chunk = source.read(4096)
            if not chunk:
                return
            destination.write(chunk)
            destination.flush()
            if len(capture) < output_limit:
                capture.extend(chunk[: output_limit - len(capture)])

    stdout_thread = threading.Thread(
        target=pump,
        args=(process.stdout, sys.stdout.buffer, stdout_buffer),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=pump,
        args=(process.stderr, sys.stderr.buffer, stderr_buffer),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    try:
        stdin_value = payload.get("stdin")
        if process.stdin is not None:
            if stdin_value is not None:
                process.stdin.write(str(stdin_value).encode("utf-8"))
            process.stdin.close()
        try:
            exit_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            getattr(os, "killpg")(process.pid, 15)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                getattr(os, "killpg")(process.pid, 9)
                process.wait(timeout=3)
            exit_code = 124
        stdout_thread.join(timeout=3)
        stderr_thread.join(timeout=3)
        duration_ms = int((time.monotonic() - started) * 1000)
        stdout = bytes(stdout_buffer).decode("utf-8", errors="replace")
        remaining = max(0, output_limit - len(stdout.encode("utf-8")))
        stderr = bytes(stderr_buffer[:remaining]).decode("utf-8", errors="replace")
        truncated = len(stdout_buffer) >= output_limit or len(stderr_buffer) > remaining
        if truncated:
            stderr += "\n[output truncated by MCP output limit]\n"
        if exit_code == 124:
            stderr += f"\nCommand timed out after {timeout} seconds.\n"
        write_terminal_result(
            result_path,
            {
                "stdout": stdout,
                "stderr": stderr,
                "exit_code": exit_code,
                "exec_duration_ms": duration_ms,
            },
        )
        sys.stdout.write(f"\n[exit {exit_code}]\n")
        sys.stdout.flush()
        return exit_code
    except BaseException as error:
        write_terminal_result(
            result_path,
            {
                "stdout": "",
                "stderr": str(error),
                "exit_code": 1,
                "exec_duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return 1


def terminal_session(session_dir: Path) -> int:
    """Own one long-lived Xfce terminal and execute queued MCP requests in it."""
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ready_path = session_dir / "ready"
    ready_temporary = session_dir / ".ready.tmp"
    ready_temporary.write_text(str(os.getpid()), encoding="utf-8")
    os.replace(ready_temporary, ready_path)
    sys.stdout.write("\033[1;36mMCP persistent terminal\033[0m\n")
    sys.stdout.flush()
    try:
        while True:
            # The cross-process control lock permits only one outstanding
            # request, so filename order is sufficient and avoids a stat race
            # if a timed-out caller removes its request concurrently.
            requests = sorted(session_dir.glob("request-*.json"))
            if not requests:
                time.sleep(0.05)
                continue
            for request_path in requests:
                try:
                    terminal_runner(request_path)
                except FileNotFoundError:
                    continue
                except Exception as error:
                    print(f"Terminal request failed: {error}", file=sys.stderr)
                finally:
                    try:
                        request_path.unlink()
                    except FileNotFoundError:
                        pass
    finally:
        try:
            if ready_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                ready_path.unlink()
        except FileNotFoundError:
            pass


def terminal_session_pid(session_dir: Path) -> int | None:
    """Return the live worker PID recorded for the persistent terminal."""
    try:
        pid = int((session_dir / "ready").read_text(encoding="utf-8").strip())
        command_line = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, PermissionError, ValueError):
        return None
    if b"--terminal-session" not in command_line:
        return None
    return pid


def find_terminal_window() -> str | None:
    matches = run(
        "xdotool",
        "search",
        "--name",
        f"^{re.escape(TERMINAL_SESSION_TITLE)}$",
        check=False,
    ).stdout.splitlines()
    return matches[-1] if matches else None


def ensure_terminal_session(session_dir: Path) -> str:
    """Start the MCP terminal once, then return the existing X11 window ID."""
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    process: subprocess.Popen[bytes] | None = None
    if terminal_session_pid(session_dir) is None:
        for stale_path in session_dir.iterdir():
            if stale_path.name == "ready" or stale_path.name.startswith(
                ("request-", "result-", ".request-", ".result-")
            ):
                try:
                    stale_path.unlink()
                except FileNotFoundError:
                    pass
        process = subprocess.Popen(
            [
                "xfce4-terminal",
                "--disable-server",
                f"--title={TERMINAL_SESSION_TITLE}",
                "--working-directory=/workspace",
                "--execute",
                "python3",
                str(Path(__file__).resolve()),
                "--terminal-session",
                str(session_dir),
            ],
            env=os.environ,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    deadline = time.monotonic() + 12
    window_id: str | None = None
    while time.monotonic() < deadline:
        if terminal_session_pid(session_dir) is not None:
            window_id = find_terminal_window()
            if window_id is not None:
                return window_id
        if process is not None and process.poll() is not None:
            raise RuntimeError("The persistent terminal exited before it was ready.")
        time.sleep(0.05)
    raise RuntimeError("The persistent terminal window was not found.")


def queued_terminal_execute(
    payload: dict[str, Any],
    *,
    session_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    """Submit one request while the cross-process terminal lock is held."""
    window_id = ensure_terminal_session(session_dir)
    token = uuid.uuid4().hex
    payload_path = session_dir / f"request-{token}.json"
    temporary_payload_path = session_dir / f".request-{token}.tmp"
    result_path = session_dir / f"result-{token}.json"
    temporary_payload_path.write_text(
        json.dumps({**payload, "result_path": str(result_path)}),
        encoding="utf-8",
    )
    os.replace(temporary_payload_path, payload_path)
    try:
        run("xdotool", "windowactivate", "--sync", window_id)

        deadline = time.monotonic() + timeout + 5
        while time.monotonic() < deadline and not result_path.exists():
            time.sleep(0.05)
        if not result_path.exists():
            raise RuntimeError("The visible terminal did not return a result.")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["window_id"] = window_id_text(int(window_id))
        return result
    finally:
        for path in (temporary_payload_path, payload_path, result_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


def terminal_execute(payload: dict[str, Any]) -> dict[str, Any]:
    command = payload.get("command")
    args = payload.get("args")
    if command is None and not (isinstance(args, list) and args):
        raise ValueError("terminal_execute requires command or args.")
    working_directory = str(payload.get("working_directory") or "/workspace")
    if not Path(working_directory).is_dir():
        raise ValueError(f"Working directory '{working_directory}' does not exist.")
    timeout = max(1, int(payload.get("timeout") or 120))

    # Multiple MCP server processes can attach to the same persistent computer.
    # A Linux file lock makes terminal creation and command dispatch
    # one cross-process critical section, so they still share exactly one window.
    import fcntl

    session_dir = TERMINAL_SESSION_DIR
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    flock = getattr(fcntl, "flock")
    lock_exclusive = getattr(fcntl, "LOCK_EX")
    lock_unlock = getattr(fcntl, "LOCK_UN")
    with (session_dir / "control.lock").open("a+", encoding="utf-8") as lock_file:
        flock(lock_file.fileno(), lock_exclusive)
        try:
            return queued_terminal_execute(
                payload,
                session_dir=session_dir,
                timeout=timeout,
            )
        finally:
            flock(lock_file.fileno(), lock_unlock)


def _dispatch_single(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action", ""))
    if action == "ping":
        return {
            "ok": True,
            "version": DAEMON_VERSION,
            "capabilities": [
                "batch",
                "key",
                "settle",
                "webp",
                "jpeg",
                "snapshot",
                "stream",
            ],
        }
    if action == "screenshot":
        return screenshot(payload)
    if action == "wait_for_settle":
        return wait_for_settle(
            before_hash=str(payload["before_hash"]) if payload.get("before_hash") else None,
            timeout_ms=int(payload.get("timeout_ms", 2500)),
            stable_ms=int(payload.get("stable_ms", 150)),
            poll_ms=int(payload.get("poll_ms", 50)),
            min_wait_ms=int(payload.get("min_wait_ms", 40)),
            no_change_grace_ms=int(payload.get("no_change_grace_ms", 280)),
            fmt=str(payload.get("format", "webp")),
            quality=int(payload.get("quality", 75)),
            max_width=int(payload["max_width"]) if payload.get("max_width") else None,
            max_height=int(payload["max_height"]) if payload.get("max_height") else None,
        )
    if action == "snapshot":
        return accessibility_snapshot(int(payload.get("max_nodes", 600)))
    if action == "click":
        return click(payload)
    if action == "type":
        return type_action(payload)
    if action == "key":
        return key_action(payload)
    if action == "scroll":
        return scroll(payload)
    if action == "batch":
        return batch_action(payload)
    if action == "list_windows":
        return {"windows": list_windows()}
    if action in {
        "switch_window",
        "move_window",
        "maximize_window",
        "restore_window",
        "minimize_window",
        "close_window",
    }:
        return window_action(payload)
    if action == "terminal_execute":
        return terminal_execute(payload)
    raise ValueError(f"Unknown desktop action '{action}'.")


def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
    settle_spec = payload.get("settle")
    action = str(payload.get("action", ""))
    before_hash: str | None = None
    if settle_spec and action not in {"screenshot", "wait_for_settle", "ping", "snapshot", "list_windows"}:
        try:
            before_hash = str(screenshot({"hash_only": True})["frame_hash"])
        except Exception:
            before_hash = None
    result = _dispatch_single(payload)
    if settle_spec and action not in {"screenshot", "wait_for_settle", "ping"}:
        opts = settle_spec if isinstance(settle_spec, dict) else {}
        frame = wait_for_settle(
            before_hash=before_hash,
            timeout_ms=int(opts.get("timeout_ms", 2500)),
            stable_ms=int(opts.get("stable_ms", 150)),
            poll_ms=int(opts.get("poll_ms", 50)),
            min_wait_ms=int(opts.get("min_wait_ms", 40)),
            no_change_grace_ms=int(opts.get("no_change_grace_ms", 280)),
            fmt=str(opts.get("format", "webp")),
            quality=int(opts.get("quality", 75)),
            max_width=int(opts["max_width"]) if opts.get("max_width") else None,
            max_height=int(opts["max_height"]) if opts.get("max_height") else None,
        )
        result = {**result, "screen": frame}
    return result


def _handle_daemon_client(conn: socket.socket) -> None:
    try:
        with conn:
            file_in = conn.makefile("r", encoding="utf-8", errors="replace")
            file_out = conn.makefile("w", encoding="utf-8")
            for raw_line in file_in:
                line = raw_line.strip()
                if not line:
                    continue
                req_id: Any = None
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("Desktop action payload must be an object.")
                    req_id = request.get("id")
                    with _DISPATCH_LOCK:
                        response = dispatch(request)
                    if req_id is not None:
                        response = {"id": req_id, **response}
                except Exception as error:
                    response = {"error": str(error)}
                    if req_id is not None:
                        response["id"] = req_id
                file_out.write(json.dumps(response, ensure_ascii=False) + "\n")
                file_out.flush()
    except OSError:
        pass


def run_daemon(socket_path: Path) -> int:
    """Resident Unix-socket JSON-RPC daemon so actions run in milliseconds without Python cold boot."""
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        try:
            socket_path.unlink()
        except OSError:
            pass
    # Warm up Gdk / PIL imports once at boot.
    try:
        import gi  # ty: ignore[unresolved-import]

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk  # noqa: F401  # ty: ignore[unresolved-import]
    except Exception:
        pass
    try:
        from PIL import Image  # noqa: F401  # ty: ignore[unresolved-import]
    except Exception:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    os.chmod(socket_path, 0o600)
    server.listen(32)
    try:
        while True:
            conn, _ = server.accept()
            thread = threading.Thread(
                target=_handle_daemon_client, args=(conn,), daemon=True
            )
            thread.start()
    finally:
        server.close()
        try:
            socket_path.unlink()
        except OSError:
            pass


def main() -> int:
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--daemon":
            return run_daemon(Path(sys.argv[2]))
        if len(sys.argv) == 2 and sys.argv[1] == "--daemon":
            return run_daemon(DEFAULT_DAEMON_SOCKET)
        if len(sys.argv) == 3 and sys.argv[1] == "--terminal-runner":
            return terminal_runner(Path(sys.argv[2]))
        if len(sys.argv) == 3 and sys.argv[1] == "--terminal-session":
            return terminal_session(Path(sys.argv[2]))
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("Desktop action payload must be an object.")
        print(json.dumps(dispatch(payload), ensure_ascii=False))
        return 0
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
