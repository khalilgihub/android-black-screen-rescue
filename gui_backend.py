"""Testable non-GUI backend for the Phone Bridge desktop GUI.

The Tkinter window lives in phone_bridge_gui.py; keeping USB/MTP orchestration
here lets unit tests exercise every GUI action without creating a Tk window.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import math
import os
import subprocess
import tempfile
import time

import phone_bridge as pb


DEFAULT_OUTPUT_PATH = "latest.png"


@dataclass
class DeviceScan:
    libusb_path: str
    devices: list = field(default_factory=list)


@dataclass
class ProbeResult:
    vid: int
    pid: int
    storages: object = None  # list[int] or None

    @property
    def exposed(self):
        return bool(self.storages)


@dataclass
class ActionResult:
    message: str
    image_path: str = None


@dataclass
class UnlockResult:
    message: str
    wait_status: str = None
    wait_message: str = ""


def format_device_label(vid, pid, dev_class=0):
    """Human-readable USB device label with Android/MTP hints."""
    tags = []
    if vid in pb.ANDROID_VIDS:
        tags.append("Android")
    if dev_class == 0x06:
        tags.append("MTP class")
    suffix = f"  [{', '.join(tags)}]" if tags else ""
    return f"0x{vid:04X}:0x{pid:04X}{suffix}"


def format_tokens_for_log(tokens):
    """Join tokens for display without leaking text: payloads."""
    shown = []
    for tok in tokens:
        if tok.startswith("text:"):
            shown.append("text:***")
        else:
            shown.append(tok)
    return " ".join(shown)


def split_tokens(text):
    if text is None:
        return []
    return str(text).split()


def _parse_finite_float(value, label):
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{label} is required")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def parse_tap_fields(x_text, y_text):
    x = _parse_finite_float(x_text, "Tap X")
    y = _parse_finite_float(y_text, "Tap Y")
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ValueError("Tap coordinates must be between 0 and 1")
    return x, y


def parse_swipe_fields(x0_text, y0_text, x1_text, y1_text, duration_text):
    x0 = _parse_finite_float(x0_text, "Swipe X0")
    y0 = _parse_finite_float(y0_text, "Swipe Y0")
    x1 = _parse_finite_float(x1_text, "Swipe X1")
    y1 = _parse_finite_float(y1_text, "Swipe Y1")
    duration_ms = _parse_finite_float(duration_text, "Swipe duration")
    if not all(0.0 <= v <= 1.0 for v in (x0, y0, x1, y1)):
        raise ValueError("Swipe coordinates must be between 0 and 1")
    if duration_ms < 0:
        raise ValueError("Swipe duration must be non-negative")
    return x0, y0, x1, y1, duration_ms


def parse_grid_fields(x0, y0, x1, y1):
    return pb.parse_grid_bounds((x0, y0, x1, y1))


def parse_bouncer_delay_ms(text):
    if text is None or not str(text).strip():
        return None
    value = _parse_finite_float(text, "Bouncer delay")
    if value < 0:
        raise ValueError("Bouncer delay must be non-negative")
    return value / 1000.0


def parse_wait_timeout(text):
    value = _parse_finite_float(text, "MTP wait timeout")
    if value <= 0:
        raise ValueError("MTP wait timeout must be positive")
    return value


def save_grid_profile(path, bounds):
    grid = pb.parse_grid_bounds(bounds)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"grid": list(grid)}, f, indent=2)
        f.write("\n")
    return grid


def prepare_openable_image(path, cache_dir=None):
    """Return path, or a .jpg cache copy when JPEG bytes hide behind another extension."""
    try:
        with open(path, "rb") as f:
            head = f.read(3)
    except OSError:
        return path
    ext = os.path.splitext(path)[1].lower()
    if head[:3] != b"\xff\xd8\xff" or ext in (".jpg", ".jpeg"):
        return path
    if cache_dir is None:
        cache_dir = os.path.join(tempfile.gettempdir(), "phone_bridge_gui")
    os.makedirs(cache_dir, exist_ok=True)
    dst = os.path.join(cache_dir, f"view_{os.getpid()}.jpg")
    with open(path, "rb") as src, open(dst, "wb") as out:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    return dst


def fit_dimensions(width, height, max_width, max_height):
    """Scale (width, height) down to fit max_width x max_height, keeping aspect."""
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")
    if max_width <= 0 or max_height <= 0:
        raise ValueError("Maximum dimensions must be positive")
    scale = min(max_width / float(width), max_height / float(height), 1.0)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


class GuiService:
    """Run PhoneBridge operations one at a time using fresh USB handles."""

    def __init__(self, libusb_path=None, out_path=DEFAULT_OUTPUT_PATH):
        self.libusb_path = libusb_path
        self.out_path = out_path
        self._lib = None
        self._resolved_libusb_path = None

    def _get_lib(self):
        if self._lib is None:
            path = pb.find_libusb(self.libusb_path)
            self._lib = pb.load_libusb(path)
            self._resolved_libusb_path = path
        return self._lib

    @contextmanager
    def _open_bridge(self, device):
        lib = self._get_lib()
        if device is None:
            vid, pid = pb.auto_detect_device(lib)
            bridge = pb.PhoneBridge(lib, vid, pid)
        else:
            vid, pid = device
            bridge = pb.PhoneBridge(lib, vid, pid, pinned=True)
        try:
            yield bridge, (vid, pid)
        finally:
            try:
                bridge.close()
            except Exception:
                pass

    def refresh_devices(self):
        lib = self._get_lib()
        devices = pb.list_usb_devices(lib)
        return DeviceScan(self._resolved_libusb_path, list(devices))

    def probe_mtp(self, device):
        with self._open_bridge(device) as (bridge, (vid, pid)):
            storages = bridge.probe_mtp_storage()
        return ProbeResult(vid, pid, storages)

    def wake(self, device):
        with self._open_bridge(device) as (bridge, _):
            bridge.send_wake()
        return ActionResult("Wake key sent.")

    def tap(self, device, x, y):
        x, y = parse_tap_fields(x, y)
        with self._open_bridge(device) as (bridge, _):
            bridge.touch_tap(x, y)
        return ActionResult(f"Tap sent: ({x:g}, {y:g}).")

    def swipe(self, device, x0, y0, x1, y1, duration_ms=pb.TOUCH_SWIPE_DURATION_MS):
        x0, y0, x1, y1, duration_ms = parse_swipe_fields(
            x0, y0, x1, y1, duration_ms
        )
        with self._open_bridge(device) as (bridge, _):
            bridge.touch_swipe(x0, y0, x1, y1, duration_ms)
        return ActionResult(
            f"Swipe sent: ({x0:g}, {y0:g}) -> ({x1:g}, {y1:g}) in {duration_ms:g} ms."
        )

    @staticmethod
    def _validate_wait(wait_timeout):
        if not math.isfinite(wait_timeout) or wait_timeout <= 0:
            raise ValueError("MTP wait timeout must be a finite positive number")

    def unlock(
        self,
        device,
        credential,
        enter=True,
        legacy=False,
        bouncer_delay=None,
        wait=False,
        wait_timeout=pb.DEFAULT_WAIT_TIMEOUT,
    ):
        if not credential:
            raise ValueError("Credential must not be empty")
        pb.validate_text(credential)
        self._validate_wait(float(wait_timeout))
        if bouncer_delay is not None:
            if not math.isfinite(bouncer_delay) or bouncer_delay < 0:
                raise ValueError("Unlock bouncer delay must be finite and non-negative")
        wait_timeout = float(wait_timeout)
        with self._open_bridge(device) as (bridge, _):
            if legacy:
                tokens = [
                    "space",
                    "sleep:0.8",
                    "space",
                    "sleep:0.8",
                    "backspace*12",
                    f"text:{credential}",
                ]
                if enter:
                    tokens.append("enter")
                bridge.send_keys(tokens)
                message = "Legacy unlock sequence sent."
            else:
                kwargs = {"enter": bool(enter)}
                if bouncer_delay is not None:
                    kwargs["bouncer_delay"] = bouncer_delay
                bridge.unlock(credential, **kwargs)
                message = "Touch unlock sequence sent."
            wait_status = None
            wait_message = ""
            if wait:
                wait_status = bridge.wait_for_unlock(wait_timeout)
                wait_message = getattr(bridge, "last_wait_message", "")
        return UnlockResult(message, wait_status, wait_message)

    def draw_pattern(
        self,
        device,
        pattern,
        grid_bounds,
        bouncer_delay=None,
        wait=False,
        wait_timeout=pb.DEFAULT_WAIT_TIMEOUT,
    ):
        pb.parse_pattern(pattern)
        grid = pb.parse_grid_bounds(grid_bounds)
        self._validate_wait(float(wait_timeout))
        if bouncer_delay is not None:
            if not math.isfinite(bouncer_delay) or bouncer_delay < 0:
                raise ValueError("Pattern bouncer delay must be finite and non-negative")
        wait_timeout = float(wait_timeout)
        with self._open_bridge(device) as (bridge, _):
            kwargs = {}
            if bouncer_delay is not None:
                kwargs["bouncer_delay"] = bouncer_delay
            bridge.draw_pattern(pattern, grid, **kwargs)
            grid_text = ",".join(f"{v:g}" for v in grid)
            message = f"Pattern sequence sent (grid: {grid_text})."
            wait_status = None
            wait_message = ""
            if wait:
                wait_status = bridge.wait_for_unlock(wait_timeout)
                wait_message = getattr(bridge, "last_wait_message", "")
        return UnlockResult(message, wait_status, wait_message)

    def snap(self, device):
        with self._open_bridge(device) as (bridge, _):
            bridge.do_and_snap([], self.out_path)
        return ActionResult(
            f"Screenshot captured -> {self.out_path}", image_path=self.out_path
        )

    def send_tokens(self, device, tokens, snap=False):
        if isinstance(tokens, str):
            tokens = split_tokens(tokens)
        else:
            tokens = list(tokens)
        if not tokens and not snap:
            raise ValueError("Enter one or more key tokens")
        with self._open_bridge(device) as (bridge, _):
            if snap:
                bridge.do_and_snap(tokens, self.out_path)
                return ActionResult(
                    f"Keys sent and screenshot captured -> {self.out_path}",
                    image_path=self.out_path,
                )
            bridge.send_keys(tokens)
        return ActionResult(f"Keys sent: {format_tokens_for_log(tokens)}")

    def approve_rsa(self, device):
        def run_adb(args):
            try:
                proc = subprocess.run(
                    ["adb", *args],
                    check=False,
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    "adb was not found on PATH. Install scrcpy or Android platform-tools."
                ) from exc
            if proc.stdout.strip():
                print(proc.stdout.rstrip())
            if proc.stderr.strip():
                print(proc.stderr.rstrip())

        print("Step 1: Starting ADB server to trigger the RSA debugging dialog...")
        run_adb(["start-server"])
        time.sleep(3.0)
        print(
            "Step 2: Stopping ADB server so libusb can open the device "
            "(dialog stays on screen)..."
        )
        run_adb(["kill-server"])
        time.sleep(0.5)
        with self._open_bridge(device) as (bridge, _):
            bridge.send_keys(["tab", "up", "space", "down", "right", "enter"])
            print("Step 3: Sent 'Always allow' + 'Allow' keystrokes!")
        time.sleep(2.0)
        run_adb(["devices", "-l"])
        return ActionResult("RSA approval sequence sent. Check adb output in the log.")
