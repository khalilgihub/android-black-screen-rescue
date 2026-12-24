#!/usr/bin/env python3
"""
Android Black-Screen Rescue Bridge (AOA 2.0 HID + Raw MTP over libusb)

Control and SEE an Android phone with a completely dead/black screen when
USB Debugging (ADB) is OFF — with zero third-party Python packages required.

How it works:
  1. Uses USB Control Endpoint 0 (Android Open Accessory 2.0 HID) to register
     a virtual USB keyboard, absolute touchscreen, and System Wake key and
     inject input without the host OS intercepting it.
  2. Uses USB Bulk IN/OUT endpoints (raw MTP over the same libusb handle) to
     diff Screenshot(s) folders before & after PrintScreen and pull the brand-new
     screenshot (PNG or JPG) in ~1 second.

Usage:
  python phone_bridge.py list
  python phone_bridge.py gui
  python phone_bridge.py wake
  python phone_bridge.py tap 0.5 0.5
  python phone_bridge.py swipe 0.5 0.82 0.5 0.22 280
  python phone_bridge.py unlock <password>
  python phone_bridge.py unlock <password> --no-enter
  python phone_bridge.py unlock <password> --wait
  python phone_bridge.py unlock <password> --legacy
  python phone_bridge.py pattern 1235789 --grid-profile pattern_grid.json
  python phone_bridge.py pattern 1235789 --grid 0.10,0.456,0.90,0.83 --wait
  python phone_bridge.py aim
  python phone_bridge.py snap
  python phone_bridge.py do meta+i sleep:1.0 tab enter
  python phone_bridge.py keys tab right enter
  python phone_bridge.py approve-rsa
"""

import argparse
import ctypes
import glob
import json
import math
import os
import platform
import shutil
import struct
import subprocess
import sys
import time

# USB / AOA 2.0 HID constants
REQ_TYPE_OUT = 0x40
ACCESSORY_REGISTER_HID = 54
ACCESSORY_UNREGISTER_HID = 55
ACCESSORY_SET_HID_REPORT_DESC = 56
ACCESSORY_SEND_HID_EVENT = 57

# Fixed HID IDs for this tool (IDs are scoped to a single AOA HID session)
HID_ID_KEYBOARD = 1
HID_ID_TOUCHSCREEN = 2
HID_ID_SYSTEM_CONTROL = 3
HID_ID_MOUSE = 4

HID_STARTUP_DELAY = 1.2  # seconds to wait after registering HIDs (verified live)
WAKE_PRESS_DELAY = 0.05  # seconds to hold System Wake before releasing it
KEY_PRESS_DELAY = 0.05  # seconds to hold a key before releasing it
TEXT_KEY_DELAY = 0.08  # seconds between characters while typing text
UNLOCK_WAKE_DELAY = 0.5  # seconds after System Wake before swiping up
UNLOCK_BOUNCER_DELAY = 0.9  # seconds after swipe-up for the lock bouncer
UNLOCK_TYPE_SETTLE_DELAY = 0.15  # seconds between finishing text and Enter

# Absolute touchscreen report constants (normalized 0..1 -> 0..32767)
TOUCH_RAW_MAX = 32767
TOUCH_FLAGS_UP = 0b00
TOUCH_FLAGS_DOWN = 0b11
TOUCH_CONTACT_ID = 0
TOUCH_CONTACT_COUNT = 1
TOUCH_TAP_HOLD_DELAY = 0.05
TOUCH_SETTLE_DELAY = 0.04
TOUCH_SWIPE_DURATION_MS = 280
TOUCH_SWIPE_STEPS = 12

# Default portrait unlock swipe-up (normalized screen coordinates)
UNLOCK_SWIPE_BOUNDS = (0.50, 0.82, 0.50, 0.22)

# Pattern unlock defaults (portrait normalized screen coordinates)
DEFAULT_PATTERN_GRID_BOUNDS = (0.0, 0.41, 1.0, 0.86)
PATTERN_MIN_DOTS = 4
PATTERN_MAX_DOTS = 9
PATTERN_DOWN_DELAY = 0.03
PATTERN_SEGMENT_STEPS = 4
PATTERN_SEGMENT_DURATION_MS = 60
PATTERN_DOT_HOLD_DELAY = 0.025
PATTERN_POST_UP_DELAY = 0.3
PATTERN_BOUNCER_DELAY = 1.5  # extra settle time for pattern bouncer/grid transition

# MTP unlock confirmation polling
DEFAULT_WAIT_TIMEOUT = 10.0  # seconds to poll for MTP storage after unlock
MTP_WAIT_POLL_INTERVAL = 0.5  # seconds between MTP storage probes
MTP_PROBE_TIMEOUT_MS = 1000  # short timeout so locked/Charging-only polls stay responsive
MTP_DRAIN_TIMEOUT_MS = 20  # brief IN read timeout used to drop stale responses
MTP_DRAIN_MAX_PACKETS = 64
MTP_STALE_PACKET_LIMIT = 32
LIBUSB_ERROR_TIMEOUT = -7

# Standard USB Boot Keyboard HID Report Descriptor (8-byte report)
KEYBOARD_REPORT_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    0x05, 0x07,  #   Usage Page (Key Codes)
    0x19, 0xE0,  #   Usage Minimum (224)
    0x29, 0xE7,  #   Usage Maximum (231)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x08,  #   Report Count (8)
    0x81, 0x02,  #   Input (Data, Var, Abs) - Modifier byte
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x08,  #   Report Size (8)
    0x81, 0x01,  #   Input (Constant) - Reserved byte
    0x95, 0x06,  #   Report Count (6)
    0x75, 0x08,  #   Report Size (8)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x65,  #   Logical Maximum (101)
    0x05, 0x07,  #   Usage Page (Key Codes)
    0x19, 0x00,  #   Usage Minimum (0)
    0x29, 0x65,  #   Usage Maximum (101)
    0x81, 0x00,  #   Input (Data, Array) - 6 keycodes
    0xC0,        # End Collection
])

# Standard USB Boot Mouse HID Report Descriptor (3-byte report: buttons, dx, dy)
MOUSE_REPORT_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x02,  # Usage (Mouse)
    0xA1, 0x01,  # Collection (Application)
    0x09, 0x01,  #   Usage (Pointer)
    0xA1, 0x00,  #   Collection (Physical)
    0x05, 0x09,  #     Usage Page (Buttons)
    0x19, 0x01,  #     Usage Minimum (1)
    0x29, 0x03,  #     Usage Maximum (3)
    0x15, 0x00,  #     Logical Minimum (0)
    0x25, 0x01,  #     Logical Maximum (1)
    0x95, 0x03,  #     Report Count (3)
    0x75, 0x01,  #     Report Size (1)
    0x81, 0x02,  #     Input (Data, Var, Abs) - 3 buttons
    0x95, 0x01,  #     Report Count (1)
    0x75, 0x05,  #     Report Size (5)
    0x81, 0x01,  #     Input (Constant) - 5-bit padding
    0x05, 0x01,  #     Usage Page (Generic Desktop)
    0x09, 0x30,  #     Usage (X)
    0x09, 0x31,  #     Usage (Y)
    0x15, 0x81,  #     Logical Minimum (-127)
    0x25, 0x7F,  #     Logical Maximum (127)
    0x75, 0x08,  #     Report Size (8)
    0x95, 0x02,  #     Report Count (2)
    0x81, 0x06,  #     Input (Data, Var, Rel) - X, Y relative
    0xC0,        #   End Collection
    0xC0,        # End Collection
])

# System Control HID descriptor with the System Wake Up usage (1-byte report)
SYSTEM_REPORT_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x80,  # Usage (System Control)
    0xA1, 0x01,  # Collection (Application)
    0x09, 0x83,  #   Usage (System Wake Up)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x01,  #   Report Count (1)
    0x81, 0x06,  #   Input (Data, Var, Rel)
    0x75, 0x07,  #   Report Size (7)
    0x95, 0x01,  #   Report Count (1)
    0x81, 0x01,  #   Input (Constant) - pad remaining bits of the byte
    0xC0,        # End Collection
])

# Fixed-slot single-finger touchscreen descriptor (7-byte report).
# Contact Identifier is required for Linux to bind hid-multitouch and expose
# ABS_MT_POSITION_X/Y, which Android requires to classify a touchscreen.
TOUCHSCREEN_REPORT_DESC = bytes([
    0x05, 0x0D,        # Usage Page (Digitizers)
    0x09, 0x04,        # Usage (Touch Screen)
    0xA1, 0x01,        # Collection (Application)
    0x09, 0x22,        #   Usage (Finger)
    0xA1, 0x02,        #   Collection (Logical)
    0x09, 0x42,        #     Usage (Tip Switch)
    0x09, 0x32,        #     Usage (In Range)
    0x15, 0x00,        #     Logical Minimum (0)
    0x25, 0x01,        #     Logical Maximum (1)
    0x75, 0x01,        #     Report Size (1)
    0x95, 0x02,        #     Report Count (2)
    0x81, 0x02,        #     Input (Data, Var, Abs) - flags byte, 2 bits used
    0x75, 0x06,        #     Report Size (6)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x01,        #     Input (Constant) - pad flags byte to 8 bits
    0x09, 0x51,        #     Usage (Contact Identifier)
    0x15, 0x00,        #     Logical Minimum (0)
    0x25, 0x0F,        #     Logical Maximum (15)
    0x75, 0x08,        #     Report Size (8)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0x05, 0x01,        #     Usage Page (Generic Desktop)
    0x09, 0x30,        #     Usage (X)
    0x15, 0x00,        #     Logical Minimum (0)
    0x26, 0xFF, 0x7F,  #     Logical Maximum (32767)
    0x75, 0x10,        #     Report Size (16)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0x09, 0x31,        #     Usage (Y)
    0x15, 0x00,        #     Logical Minimum (0)
    0x26, 0xFF, 0x7F,  #     Logical Maximum (32767)
    0x75, 0x10,        #     Report Size (16)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0xC0,              #   End Collection (Logical)
    0x05, 0x0D,        #   Usage Page (Digitizers)
    0x09, 0x54,        #   Usage (Contact Count)
    0x15, 0x00,        #   Logical Minimum (0)
    0x25, 0x01,        #   Logical Maximum (1)
    0x75, 0x08,        #   Report Size (8)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x02,        #   Input (Data, Var, Abs)
    0xC0,              # End Collection (Application)
])


def build_wake_report(pressed):
    """Return the 1-byte HID System Wake report (press or release)."""
    return b"\x01" if pressed else b"\x00"


def normalize_to_raw(value):
    """Clamp a normalized 0.0..1.0 screen coordinate and scale to 0..32767."""
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Touch coordinate must be a finite number")
    value = max(0.0, min(1.0, value))
    return int(round(value * TOUCH_RAW_MAX))


def build_touch_report(down, x, y):
    """Build a 7-byte touch report: flags, contact ID, X, Y (LE16), count."""
    flags = TOUCH_FLAGS_DOWN if down else TOUCH_FLAGS_UP
    return struct.pack(
        "<BBHHB",
        flags,
        TOUCH_CONTACT_ID,
        normalize_to_raw(x),
        normalize_to_raw(y),
        TOUCH_CONTACT_COUNT,
    )


def interpolate_line(x0, y0, x1, y1, steps, duration_ms):
    """Return steps+1 evenly timed touch points as (x, y, delay_s).

    The first delay is zero. Each following delay is equal and together they
    sum to duration_ms / 1000 seconds.
    """
    if steps < 1:
        raise ValueError("Touch interpolation needs at least 1 step")
    if duration_ms < 0:
        raise ValueError("Touch duration must be non-negative")
    x0, y0, x1, y1, duration_ms = map(float, (x0, y0, x1, y1, duration_ms))
    delay_s = duration_ms / 1000.0 / steps
    return [
        (
            x0 + (x1 - x0) * i / steps,
            y0 + (y1 - y0) * i / steps,
            0.0 if i == 0 else delay_s,
        )
        for i in range(steps + 1)
    ]


def prepare_touch_swipe(
    x0,
    y0,
    x1,
    y1,
    duration_ms=TOUCH_SWIPE_DURATION_MS,
    steps=TOUCH_SWIPE_STEPS,
):
    """Pre-validate a swipe and return its points, down report, and final up report."""
    points = interpolate_line(x0, y0, x1, y1, steps, duration_ms)
    first_x, first_y, _ = points[0]
    last_x, last_y, _ = points[-1]
    down_report = build_touch_report(True, first_x, first_y)
    final_up_report = build_touch_report(False, last_x, last_y)
    return points, down_report, final_up_report


def parse_pattern(pattern):
    """Validate an Android 3x3 pattern and return its digits in order."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("Pattern must be a non-empty string of digits 1-9")
    if not all(ch in "123456789" for ch in pattern):
        raise ValueError("Invalid pattern: use only digits 1-9")
    if not (PATTERN_MIN_DOTS <= len(pattern) <= PATTERN_MAX_DOTS):
        raise ValueError(
            f"Invalid pattern length {len(pattern)}: "
            f"Android patterns must use {PATTERN_MIN_DOTS}-{PATTERN_MAX_DOTS} dots"
        )
    if len(set(pattern)) != len(pattern):
        raise ValueError("Invalid pattern: a dot cannot be used more than once")
    return tuple(int(ch) for ch in pattern)


def parse_grid_bounds(value):
    """Validate normalized pattern grid bounds x0,y0,x1,y1."""
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (tuple, list)):
        parts = list(value)
    else:
        raise ValueError("Pattern grid must be x0,y0,x1,y1")
    if len(parts) != 4:
        raise ValueError("Pattern grid must contain exactly four values: x0,y0,x1,y1")
    try:
        x0, y0, x1, y1 = (float(v) for v in parts)
    except (TypeError, ValueError) as exc:
        raise ValueError("Pattern grid values must be numbers") from exc
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        raise ValueError("Pattern grid values must be finite numbers")
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError(
            "Pattern grid must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1"
        )
    return (x0, y0, x1, y1)


def load_grid_profile(path):
    """Load normalized pattern grid bounds from a JSON profile with a 'grid' field."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            profile = json.load(f)
    except OSError as exc:
        raise ValueError(f"Could not read pattern profile {path!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in pattern profile {path!r}: {exc}") from exc
    if not isinstance(profile, dict) or "grid" not in profile:
        raise ValueError(
            f"Pattern profile {path!r} must be a JSON object with a 'grid' field"
        )
    return parse_grid_bounds(profile["grid"])


def grid_centers(grid_bounds=DEFAULT_PATTERN_GRID_BOUNDS):
    """Return {digit: (x, y)} dot centers for the 3x3 pattern grid."""
    x0, y0, x1, y1 = parse_grid_bounds(grid_bounds)
    centers = {}
    for digit in range(1, 10):
        row, col = divmod(digit - 1, 3)
        x = x0 + (col + 0.5) / 3.0 * (x1 - x0)
        y = y0 + (row + 0.5) / 3.0 * (y1 - y0)
        centers[digit] = (x, y)
    return centers


def pattern_centers(pattern, grid_bounds=DEFAULT_PATTERN_GRID_BOUNDS):
    """Return the ordered normalized (x, y) centers for a pattern string."""
    digits = parse_pattern(pattern)
    centers = grid_centers(grid_bounds)
    return [centers[digit] for digit in digits]


def prepare_pattern_drag(
    pattern,
    grid_bounds=DEFAULT_PATTERN_GRID_BOUNDS,
    steps=PATTERN_SEGMENT_STEPS,
    segment_duration_ms=PATTERN_SEGMENT_DURATION_MS,
):
    """Build touch reports and move timing for one continuous pattern drag."""
    points = pattern_centers(pattern, grid_bounds)
    down_report = build_touch_report(True, *points[0])
    segments = []
    for (sx, sy), (ex, ey) in zip(points, points[1:]):
        line = interpolate_line(sx, sy, ex, ey, steps, segment_duration_ms)
        segments.append([
            (build_touch_report(True, x, y), delay_s, x, y)
            for x, y, delay_s in line[1:]
        ])
    up_report = build_touch_report(False, *points[-1])
    return (points[0], down_report, segments, points[-1], up_report)


MOD_CTRL = 0x01
MOD_SHIFT = 0x02
MOD_ALT = 0x04
MOD_META = 0x08

KEY_MAP = {
    "enter": 0x28,
    "esc": 0x29,
    "backspace": 0x2A,
    "tab": 0x2B,
    "space": 0x2C,
    "minus": 0x2D,
    "equal": 0x2E,
    "slash": 0x38,
    "prtsc": 0x46,
    "printscreen": 0x46,
    "home": 0x4A,
    "pgup": 0x4B,
    "delete": 0x4C,
    "end": 0x4D,
    "pgdn": 0x4E,
    "right": 0x4F,
    "left": 0x50,
    "down": 0x51,
    "up": 0x52,
}
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    KEY_MAP[_ch] = 0x04 + _i
for _i, _ch in enumerate("123456789"):
    KEY_MAP[_ch] = 0x1E + _i
KEY_MAP["0"] = 0x27
KEY_MAP[" "] = 0x2C
KEY_MAP["-"] = 0x2D
KEY_MAP["="] = 0x2E
KEY_MAP["."] = 0x37
KEY_MAP["/"] = 0x38

# US-QWERTY printable ASCII map: character -> (HID usage, modifier).
TEXT_CHAR_MAP = {}
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    TEXT_CHAR_MAP[_ch] = (0x04 + _i, 0)
    TEXT_CHAR_MAP[_ch.upper()] = (0x04 + _i, MOD_SHIFT)
for _i, _ch in enumerate("123456789"):
    TEXT_CHAR_MAP[_ch] = (0x1E + _i, 0)
TEXT_CHAR_MAP["0"] = (0x27, 0)
for _ch, _digit in zip("!@#$%^&*()", "1234567890"):
    TEXT_CHAR_MAP[_ch] = (TEXT_CHAR_MAP[_digit][0], MOD_SHIFT)
for _ch, _usage in {
    " ": 0x2C,
    "-": 0x2D,
    "=": 0x2E,
    "[": 0x2F,
    "]": 0x30,
    "\\": 0x31,
    ";": 0x33,
    "'": 0x34,
    "`": 0x35,
    ",": 0x36,
    ".": 0x37,
    "/": 0x38,
}.items():
    TEXT_CHAR_MAP[_ch] = (_usage, 0)
for _ch, _base in {
    "_": "-",
    "+": "=",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "~": "`",
    "<": ",",
    ">": ".",
    "?": "/",
}.items():
    TEXT_CHAR_MAP[_ch] = (TEXT_CHAR_MAP[_base][0], MOD_SHIFT)


def lookup_text_char(ch):
    """Return (HID usage, modifier) for one printable US-ASCII character."""
    if not isinstance(ch, str) or len(ch) != 1 or ch not in TEXT_CHAR_MAP:
        raise ValueError(
            f"Unsupported character {ascii(ch)}: only printable US-ASCII characters "
            "on a US-QWERTY keyboard layout are supported"
        )
    return TEXT_CHAR_MAP[ch]


def validate_text(text):
    """Validate that every character in text can be typed as printable US-ASCII."""
    for ch in text:
        lookup_text_char(ch)

# Known Android USB Vendor IDs for auto-detection fallback
ANDROID_VIDS = {
    0x18D1,  # Google / AOA
    0x04E8,  # Samsung
    0x0E8D,  # MediaTek (Nothing, CMF, Infinix, Oppo, etc.)
    0x2717,  # Xiaomi
    0x2A70,  # OnePlus
    0x22D9,  # OPPO / Realme
    0x2D95,  # Vivo
    0x12D1,  # Huawei
    0x22B8,  # Motorola
    0x0FCE,  # Sony
    0x0B05,  # ASUS
    0x05C6,  # Qualcomm
    0x2E04,  # Nothing
}


class DeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


def find_libusb(explicit_path=None):
    """Locate libusb-1.0 shared library automatically (reuses scrcpy's DLL on Windows)."""
    if explicit_path:
        return explicit_path

    candidates = []
    system = platform.system()
    if system == "Windows":
        scrcpy_exe = shutil.which("scrcpy")
        if scrcpy_exe:
            scrcpy_dir = os.path.dirname(os.path.realpath(scrcpy_exe))
            candidates.append(os.path.join(scrcpy_dir, "libusb-1.0.dll"))
        # Also search WinGet packages for scrcpy
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.extend(
                glob.glob(
                    os.path.join(
                        local_app,
                        "Microsoft",
                        "WinGet",
                        "Packages",
                        "Genymobile.scrcpy*",
                        "*",
                        "libusb-1.0.dll",
                    )
                )
            )
        candidates.append("libusb-1.0.dll")
    elif system == "Darwin":
        candidates.extend([
            "/opt/homebrew/lib/libusb-1.0.dylib",
            "/usr/local/lib/libusb-1.0.dylib",
            "libusb-1.0.dylib",
        ])
    else:
        candidates.extend([
            "libusb-1.0.so.0",
            "libusb-1.0.so",
            "/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
            "/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0",
        ])

    for path in candidates:
        try:
            ctypes.CDLL(path)
            return path
        except OSError:
            continue

    raise RuntimeError(
        "Could not find libusb-1.0. Install scrcpy (which bundles libusb-1.0.dll on Windows) "
        "or pass --libusb /path/to/libusb-1.0"
    )


def load_libusb(path):
    lib = ctypes.CDLL(path)
    lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_init.restype = ctypes.c_int
    lib.libusb_exit.argtypes = [ctypes.c_void_p]
    lib.libusb_get_device_list.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))]
    lib.libusb_get_device_list.restype = ctypes.c_ssize_t
    lib.libusb_free_device_list.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
    lib.libusb_get_device_descriptor.argtypes = [ctypes.c_void_p, ctypes.POINTER(DeviceDescriptor)]
    lib.libusb_get_device_descriptor.restype = ctypes.c_int
    lib.libusb_open.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_open.restype = ctypes.c_int
    lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
    lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
    lib.libusb_close.argtypes = [ctypes.c_void_p]
    lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_claim_interface.restype = ctypes.c_int
    lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_release_interface.restype = ctypes.c_int
    lib.libusb_bulk_transfer.argtypes = [
        ctypes.c_void_p, ctypes.c_uint8, ctypes.c_char_p, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
    ]
    lib.libusb_bulk_transfer.restype = ctypes.c_int
    lib.libusb_control_transfer.argtypes = [
        ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint16,
        ctypes.c_uint16, ctypes.c_char_p, ctypes.c_uint16, ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int
    return lib


def list_usb_devices(lib):
    ctx = ctypes.c_void_p()
    lib.libusb_init(ctypes.byref(ctx))
    devs = ctypes.POINTER(ctypes.c_void_p)()
    count = lib.libusb_get_device_list(ctx, ctypes.byref(devs))
    results = []
    for i in range(max(count, 0)):
        desc = DeviceDescriptor()
        if lib.libusb_get_device_descriptor(devs[i], ctypes.byref(desc)) == 0:
            results.append((desc.idVendor, desc.idProduct, desc.bDeviceClass))
    lib.libusb_free_device_list(devs, 1)
    lib.libusb_exit(ctx)
    return results


def auto_detect_device(lib):
    devices = list_usb_devices(lib)
    for vid, pid, _ in devices:
        if vid in ANDROID_VIDS:
            return vid, pid
    raise RuntimeError(
        "No known Android USB device auto-detected. Run `python phone_bridge.py list` "
        "and pass --vid 0xXXXX --pid 0xYYYY explicitly."
    )


class HidSession:
    """Manage registered AOA HID devices and always clean them up."""

    def __init__(self, ctrl):
        self._ctrl = ctrl
        self._hid_ids = []
        self._last_report_size = {}
        self._ready = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def register(self, hid_id, descriptor):
        """Register a report descriptor under hid_id, clearing any stale ID first."""
        if hid_id in self._hid_ids:
            raise RuntimeError(f"HID {hid_id} is already registered in this session")
        try:
            self._ctrl(ACCESSORY_UNREGISTER_HID, hid_id, 0)
        except Exception:
            pass
        self._ctrl(ACCESSORY_REGISTER_HID, hid_id, len(descriptor))
        # Track before setting the descriptor so close() cleans up partial setup.
        self._hid_ids.append(hid_id)
        self._ready = False
        self._ctrl(ACCESSORY_SET_HID_REPORT_DESC, hid_id, 0, descriptor)

    def wait_ready(self):
        """Wait once after registration for Android to finish setting up the HIDs."""
        if self._hid_ids and not self._ready:
            time.sleep(HID_STARTUP_DELAY)
            self._ready = True

    def send(self, hid_id, report):
        """Send one HID report, remembering its size for neutral cleanup."""
        if hid_id not in self._hid_ids:
            raise RuntimeError(f"HID {hid_id} is not registered in this session")
        report = bytes(report)
        self._last_report_size[hid_id] = len(report)
        self._ctrl(ACCESSORY_SEND_HID_EVENT, hid_id, 0, report)

    def close(self):
        """Best-effort neutral report and unregister for every registered HID."""
        for hid_id in list(self._hid_ids):
            size = self._last_report_size.get(hid_id)
            if size is not None:
                try:
                    self._ctrl(ACCESSORY_SEND_HID_EVENT, hid_id, 0, bytes(size))
                except Exception:
                    pass
            try:
                self._ctrl(ACCESSORY_UNREGISTER_HID, hid_id, 0)
            except Exception:
                pass
        self._hid_ids.clear()
        self._last_report_size.clear()
        self._ready = False


class MtpTransportError(RuntimeError):
    """USB transport failure during MTP I/O, carrying the libusb status code."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class PhoneBridge:
    def __init__(self, lib, vid, pid, pinned=False):
        self.lib = lib
        self.pinned = pinned
        self._handle_open = False
        self.ctx = ctypes.c_void_p()
        self.h = None
        self.claimed = False
        self.mtp_iface = 0
        self.ep_in = None
        self.ep_out = None
        self.last_wait_status = None
        self.last_wait_message = ""
        self.last_wait_storages = None
        self._open_device(vid, pid)

    def _open_device(self, vid, pid):
        ctx = ctypes.c_void_p()
        if self.lib.libusb_init(ctypes.byref(ctx)) != 0:
            raise RuntimeError("libusb_init failed")
        h = self.lib.libusb_open_device_with_vid_pid(ctx, vid, pid)
        if not h:
            self.lib.libusb_exit(ctx)
            raise RuntimeError(
                f"Could not open USB device {vid:04x}:{pid:04x}. "
                "On Windows, bind the device to WinUSB via Zadig (and stop adb if running)."
            )
        self.vid = vid
        self.pid = pid
        self.ctx = ctx
        self.h = h
        self._handle_open = True
        self.txid = 1
        self.claimed = False
        self.mtp_iface = 0
        self.ep_in = None
        self.ep_out = None
        try:
            self._discover_mtp_endpoints()
        except Exception:
            self._close_device()
            raise

    def _close_device(self):
        """Best-effort release and close of the current USB handle (idempotent)."""
        if not self._handle_open:
            return
        if self.claimed:
            try:
                self.lib.libusb_release_interface(self.h, self.mtp_iface)
            except Exception:
                pass
            self.claimed = False
        h = self.h
        ctx = self.ctx
        self._handle_open = False
        self.h = None
        self.ctx = ctypes.c_void_p()
        try:
            if h:
                self.lib.libusb_close(h)
        finally:
            try:
                self.lib.libusb_exit(ctx)
            except Exception:
                pass

    def _discover_mtp_endpoints(self):
        buf = ctypes.create_string_buffer(512)
        r = self.lib.libusb_control_transfer(self.h, 0x80, 6, 0x0200, 0, buf, 512, 1000)
        if r <= 0:
            return
        data = buf.raw[:r]
        i = 0
        cur_iface = 0
        cur_is_mtp = False
        while i < len(data):
            length = data[i]
            if length == 0 or i + length > len(data):
                break
            dtype = data[i + 1]
            if dtype == 4 and length >= 9:  # Interface descriptor
                cur_iface = data[i + 2]
                cur_is_mtp = (data[i + 5] == 0x06)  # Still Image / MTP class
                if cur_is_mtp:
                    self.mtp_iface = cur_iface
            elif dtype == 5 and length >= 7 and cur_is_mtp:  # Endpoint descriptor
                addr = data[i + 2]
                attr = data[i + 3] & 3
                if attr == 2:  # BULK
                    if addr & 0x80:
                        self.ep_in = addr
                    else:
                        self.ep_out = addr
            i += length

    def close(self):
        self._close_device()

    # --- AOA 2.0 HID Keyboard, Touchscreen & System Control ---
    def _ctrl(self, req, val, idx, data=b""):
        buf = ctypes.create_string_buffer(data, len(data)) if data else None
        r = self.lib.libusb_control_transfer(self.h, REQ_TYPE_OUT, req, val, idx, buf, len(data), 1000)
        if r < 0:
            raise RuntimeError(f"AOA control_transfer req={req} failed: {r}")
        return r

    @staticmethod
    def _keyboard_report(key_code, mod=0):
        return bytes([mod, 0, key_code, 0, 0, 0, 0, 0])

    def _tap_key_code(self, hid, key_code, mod=0, delay=0.15):
        hid.send(HID_ID_KEYBOARD, self._keyboard_report(key_code, mod))
        time.sleep(KEY_PRESS_DELAY)
        hid.send(HID_ID_KEYBOARD, bytes(8))
        time.sleep(delay)

    def _type_text_in_session(self, hid, text, delay=TEXT_KEY_DELAY):
        # Validate the whole string before sending any key to avoid partial input.
        chars = [lookup_text_char(ch) for ch in text]
        for key_code, mod in chars:
            self._tap_key_code(hid, key_code, mod=mod, delay=delay)

    def send_keys(self, tokens):
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_KEYBOARD, KEYBOARD_REPORT_DESC)
            hid.wait_ready()

            def tap(key_name, mod=0, delay=0.15):
                self._tap_key_code(
                    hid, KEY_MAP[key_name.lower()], mod=mod, delay=delay
                )

            for tok in tokens:
                if tok.startswith("sleep:"):
                    time.sleep(float(tok.split(":", 1)[1]))
                elif tok.startswith("text:"):
                    self._type_text_in_session(hid, tok.split(":", 1)[1])
                elif "+" in tok:
                    parts = tok.lower().split("+")
                    mod = 0
                    for p in parts[:-1]:
                        if p == "meta":
                            mod |= MOD_META
                        elif p == "ctrl":
                            mod |= MOD_CTRL
                        elif p == "alt":
                            mod |= MOD_ALT
                        elif p == "shift":
                            mod |= MOD_SHIFT
                    tap(parts[-1], mod=mod, delay=0.45)
                elif "*" in tok:
                    k, n = tok.split("*", 1)
                    for _ in range(int(n)):
                        tap(k, delay=0.06)
                else:
                    tap(tok, delay=0.35)

    def _send_wake_in_session(self, hid):
        hid.send(HID_ID_SYSTEM_CONTROL, build_wake_report(True))
        time.sleep(WAKE_PRESS_DELAY)
        hid.send(HID_ID_SYSTEM_CONTROL, build_wake_report(False))

    def send_wake(self):
        """Send the System Wake Up HID usage (KEYCODE_WAKEUP) without toggling power."""
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_SYSTEM_CONTROL, SYSTEM_REPORT_DESC)
            hid.wait_ready()
            self._send_wake_in_session(hid)

    def touch_tap(self, x, y):
        """Tap normalized screen coordinate (x, y) with an absolute touch report."""
        down_report = build_touch_report(True, x, y)
        up_report = build_touch_report(False, x, y)
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_TOUCHSCREEN, TOUCHSCREEN_REPORT_DESC)
            hid.wait_ready()
            touching = False
            try:
                touching = True
                hid.send(HID_ID_TOUCHSCREEN, down_report)
                time.sleep(TOUCH_TAP_HOLD_DELAY)
                hid.send(HID_ID_TOUCHSCREEN, up_report)
                touching = False
            finally:
                if touching:
                    try:
                        hid.send(HID_ID_TOUCHSCREEN, up_report)
                    except Exception:
                        pass

    def _perform_touch_swipe(self, hid, swipe_plan):
        points, down_report, final_up_report = swipe_plan
        current_x, current_y = points[0][0], points[0][1]
        touching = False
        try:
            touching = True
            hid.send(HID_ID_TOUCHSCREEN, down_report)
            time.sleep(TOUCH_SETTLE_DELAY)
            for px, py, delay_s in points[1:]:
                time.sleep(delay_s)
                hid.send(HID_ID_TOUCHSCREEN, build_touch_report(True, px, py))
                current_x, current_y = px, py
            hid.send(HID_ID_TOUCHSCREEN, final_up_report)
            touching = False
        finally:
            if touching:
                try:
                    hid.send(
                        HID_ID_TOUCHSCREEN,
                        build_touch_report(False, current_x, current_y),
                    )
                except Exception:
                    pass

    def touch_swipe(
        self,
        x0,
        y0,
        x1,
        y1,
        duration_ms=TOUCH_SWIPE_DURATION_MS,
        steps=TOUCH_SWIPE_STEPS,
    ):
        """Drag from (x0, y0) to (x1, y1) with normalized absolute touch reports."""
        swipe_plan = prepare_touch_swipe(
            x0, y0, x1, y1, duration_ms=duration_ms, steps=steps
        )
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_TOUCHSCREEN, TOUCHSCREEN_REPORT_DESC)
            hid.wait_ready()
            self._perform_touch_swipe(hid, swipe_plan)

    def _draw_pattern_in_session(self, hid, drag_plan):
        start_point, down_report, segments, last_point, up_report = drag_plan
        current_x, current_y = start_point
        touching = False
        try:
            touching = True
            hid.send(HID_ID_TOUCHSCREEN, down_report)
            time.sleep(PATTERN_DOWN_DELAY)
            for segment in segments:
                for move_report, delay_s, x, y in segment:
                    time.sleep(delay_s)
                    hid.send(HID_ID_TOUCHSCREEN, move_report)
                    current_x, current_y = x, y
                time.sleep(PATTERN_DOT_HOLD_DELAY)
            hid.send(HID_ID_TOUCHSCREEN, up_report)
            touching = False
        finally:
            if touching:
                try:
                    hid.send(
                        HID_ID_TOUCHSCREEN,
                        build_touch_report(False, current_x, current_y),
                    )
                except Exception:
                    pass
        time.sleep(PATTERN_POST_UP_DELAY)

    def draw_pattern(
        self,
        pattern,
        grid_bounds=DEFAULT_PATTERN_GRID_BOUNDS,
        bouncer_delay=PATTERN_BOUNCER_DELAY,
    ):
        """Wake, swipe up, and draw one 3x3 pattern as a continuous touch drag."""
        drag_plan = prepare_pattern_drag(pattern, grid_bounds)
        if not math.isfinite(bouncer_delay) or bouncer_delay < 0:
            raise ValueError("Pattern bouncer delay must be a finite non-negative number")
        swipe_plan = prepare_touch_swipe(
            *UNLOCK_SWIPE_BOUNDS,
            duration_ms=TOUCH_SWIPE_DURATION_MS,
            steps=TOUCH_SWIPE_STEPS,
        )
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_TOUCHSCREEN, TOUCHSCREEN_REPORT_DESC)
            hid.register(HID_ID_SYSTEM_CONTROL, SYSTEM_REPORT_DESC)
            hid.wait_ready()
            self._send_wake_in_session(hid)
            time.sleep(UNLOCK_WAKE_DELAY)
            self._perform_touch_swipe(hid, swipe_plan)
            time.sleep(bouncer_delay)
            self._draw_pattern_in_session(hid, drag_plan)

    def unlock(self, credential, enter=True, bouncer_delay=UNLOCK_BOUNCER_DELAY):
        """Wake, swipe up, type credential, and optionally press Enter in one session."""
        if not credential:
            raise ValueError("Credential must not be empty")
        validate_text(credential)
        if not math.isfinite(bouncer_delay) or bouncer_delay < 0:
            raise ValueError("Unlock bouncer delay must be a finite non-negative number")
        swipe_plan = prepare_touch_swipe(
            *UNLOCK_SWIPE_BOUNDS,
            duration_ms=TOUCH_SWIPE_DURATION_MS,
            steps=TOUCH_SWIPE_STEPS,
        )
        with HidSession(self._ctrl) as hid:
            hid.register(HID_ID_KEYBOARD, KEYBOARD_REPORT_DESC)
            hid.register(HID_ID_TOUCHSCREEN, TOUCHSCREEN_REPORT_DESC)
            hid.register(HID_ID_SYSTEM_CONTROL, SYSTEM_REPORT_DESC)
            hid.wait_ready()
            self._send_wake_in_session(hid)
            time.sleep(UNLOCK_WAKE_DELAY)
            self._perform_touch_swipe(hid, swipe_plan)
            time.sleep(bouncer_delay)
            self._type_text_in_session(hid, credential)
            time.sleep(UNLOCK_TYPE_SETTLE_DELAY)
            if enter:
                self._tap_key_code(hid, KEY_MAP["enter"])

    def run_aim_mode(self, step=25):
        """Interactive AOA HID Mouse + Keyboard mode for pattern unlock (inspired by u/InsaneNutter)."""
        kb_id = 1
        mouse_id = 2
        for hid_id, desc in ((kb_id, KEYBOARD_REPORT_DESC), (mouse_id, MOUSE_REPORT_DESC)):
            try:
                self._ctrl(ACCESSORY_UNREGISTER_HID, hid_id, 0)
            except Exception:
                pass
            self._ctrl(ACCESSORY_REGISTER_HID, hid_id, len(desc))
            self._ctrl(ACCESSORY_SET_HID_REPORT_DESC, hid_id, 0, desc)
        time.sleep(1.2)

        def send_mouse(buttons, dx, dy):
            dx = max(-127, min(127, int(dx)))
            dy = max(-127, min(127, int(dy)))
            self._ctrl(ACCESSORY_SEND_HID_EVENT, mouse_id, 0, struct.pack("<Bbb", buttons, dx, dy))

        def tap_key(code):
            self._ctrl(ACCESSORY_SEND_HID_EVENT, kb_id, 0, bytes([0, 0, code, 0, 0, 0, 0, 0]))
            time.sleep(0.05)
            self._ctrl(ACCESSORY_SEND_HID_EVENT, kb_id, 0, bytes(8))

        def read_char():
            if platform.system() == "Windows":
                import msvcrt
                ch = msvcrt.getch()
                return ch.decode("utf-8", errors="ignore").lower()
            import termios
            import tty
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                return sys.stdin.read(1).lower()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

        holding = False
        print(
            "\n=== Interactive AOA Mouse / Pattern Unlock Mode ===\n"
            "  w/a/s/d : move up / left / down / right\n"
            "  q/e/z/c : move diagonally (UL / UR / DL / DR)\n"
            "  space   : press / release left mouse button (for dragging pattern)\n"
            "  u       : swipe up (to reveal lock screen pattern grid)\n"
            "  k       : wake screen (sends Space keypress)\n"
            "  + / -   : increase / decrease step size (current: %dpx)\n"
            "  x       : quit\n" % step
        )

        dirs = {
            "w": (0, -1), "s": (0, 1), "a": (-1, 0), "d": (1, 0),
            "q": (-1, -1), "e": (1, -1), "z": (-1, 1), "c": (1, 1),
        }

        try:
            while True:
                ch = read_char()
                if ch in ("x", "\x03"):  # x or Ctrl+C
                    break
                elif ch in dirs:
                    mx, my = dirs[ch]
                    send_mouse(1 if holding else 0, mx * step, my * step)
                elif ch == " ":
                    holding = not holding
                    send_mouse(1 if holding else 0, 0, 0)
                    print(f"Mouse button: {'[HOLDING]' if holding else '[RELEASED]'}")
                elif ch == "k":
                    tap_key(KEY_MAP["space"])
                    print("Sent wake keypress (Space).")
                elif ch == "u":
                    # Swipe up from lower area to reveal pattern grid
                    send_mouse(0, 0, 0)
                    send_mouse(1, 0, 0)
                    for _ in range(12):
                        send_mouse(1, 0, -40)
                        time.sleep(0.015)
                    send_mouse(0, 0, 0)
                    holding = False
                    print("Sent swipe-up gesture.")
                elif ch in ("+", "="):
                    step = min(100, step + 5)
                    print(f"Step size: {step}px")
                elif ch == "-":
                    step = max(5, step - 5)
                    print(f"Step size: {step}px")
        finally:
            try:
                send_mouse(0, 0, 0)
            except Exception:
                pass
            for hid_id in (kb_id, mouse_id):
                try:
                    self._ctrl(ACCESSORY_UNREGISTER_HID, hid_id, 0)
                except Exception:
                    pass
            print("Exited aim mode cleanly.")

    # --- Raw MTP over Bulk Endpoints ---
    def _bulk_out(self, data, timeout_ms=5000):
        tx = ctypes.c_int(0)
        r = self.lib.libusb_bulk_transfer(self.h, self.ep_out, data, len(data), ctypes.byref(tx), timeout_ms)
        if r != 0:
            raise MtpTransportError(f"MTP bulk_out failed: {r}", r)

    def _bulk_read_packet(self, timeout_ms=10000):
        chunk_size = 65536
        buf = ctypes.create_string_buffer(chunk_size)
        rx = ctypes.c_int(0)
        r = self.lib.libusb_bulk_transfer(self.h, self.ep_in, buf, chunk_size, ctypes.byref(rx), timeout_ms)
        if r != 0:
            raise MtpTransportError(f"MTP bulk_in header failed: {r}", r)
        data = bytearray(buf.raw[: rx.value])
        if len(data) < 12:
            raise MtpTransportError(f"Short MTP packet: {len(data)} bytes", None)
        plen, ptype, pcode, ptx = struct.unpack_from("<IHHI", data, 0)
        while len(data) < plen:
            r = self.lib.libusb_bulk_transfer(self.h, self.ep_in, buf, chunk_size, ctypes.byref(rx), timeout_ms)
            if r != 0:
                raise MtpTransportError(f"MTP bulk_in continuation failed: {r}", r)
            data.extend(buf.raw[: rx.value])
        return ptype, pcode, ptx, bytes(data[12:plen])

    def _drain_mtp_stale_packets(
        self,
        max_packets=MTP_DRAIN_MAX_PACKETS,
        timeout_ms=MTP_DRAIN_TIMEOUT_MS,
    ):
        """Drop stale MTP IN packets left behind by an earlier timed-out transfer.

        A timeout closes the session without consuming the device's late reply;
        without draining it, the next session reads shifted responses from the
        endpoint and reports a healthy unlocked phone as having no storage.
        """
        if not getattr(self, "ep_in", None):
            return 0
        buf = ctypes.create_string_buffer(65536)
        drained = 0
        while drained < max_packets:
            rx = ctypes.c_int(0)
            r = self.lib.libusb_bulk_transfer(
                self.h, self.ep_in, buf, len(buf), ctypes.byref(rx), timeout_ms
            )
            if r == LIBUSB_ERROR_TIMEOUT:
                break
            if r != 0:
                raise MtpTransportError(f"MTP bulk_in drain failed: {r}", r)
            drained += 1
        return drained

    def _read_mtp_packet_for_txid(self, txid, timeout_ms):
        """Read packets until the reply matching this transaction ID arrives."""
        ptype = pcode = ptx = None
        for _ in range(MTP_STALE_PACKET_LIMIT + 1):
            ptype, pcode, ptx, payload = self._bulk_read_packet(timeout_ms=timeout_ms)
            if ptx == txid:
                return ptype, pcode, ptx, payload
        raise RuntimeError(
            f"Unexpected MTP transaction id 0x{ptx:08x} (expected 0x{txid:08x})"
        )

    def mtp_cmd(self, code, params=(), timeout_ms=None):
        out_timeout_ms = 5000 if timeout_ms is None else timeout_ms
        in_timeout_ms = 10000 if timeout_ms is None else timeout_ms
        txid = self.txid
        self.txid += 1
        plen = 12 + 4 * len(params)
        pkt = struct.pack("<IHHI" + "I" * len(params), plen, 1, code, txid, *params)
        self._bulk_out(pkt, timeout_ms=out_timeout_ms)
        ptype, pcode, ptx, payload = self._read_mtp_packet_for_txid(
            txid, timeout_ms=in_timeout_ms
        )
        data = b""
        if ptype == 2:  # DATA phase
            data = payload
            ptype, pcode, ptx, payload = self._read_mtp_packet_for_txid(
                txid, timeout_ms=in_timeout_ms
            )
        if ptype != 3:
            raise RuntimeError(f"Unexpected MTP packet type {ptype}, code 0x{pcode:04x}")
        return pcode, data

    @staticmethod
    def _parse_u32_array(data):
        if len(data) < 4:
            return []
        n = struct.unpack_from("<I", data, 0)[0]
        return list(struct.unpack_from("<" + "I" * n, data, 4))

    @staticmethod
    def _parse_mtp_string(data, offset):
        nchars = data[offset]
        if nchars == 0:
            return "", offset + 1
        raw = data[offset + 1 : offset + 1 + nchars * 2]
        return raw.decode("utf-16le", errors="ignore").rstrip("\x00"), offset + 1 + nchars * 2

    def _get_object_filename(self, handle):
        code, data = self.mtp_cmd(0x9803, (handle, 0xDC07))
        if code == 0x2001 and len(data) > 0:
            name, _ = self._parse_mtp_string(data, 0)
            return name
        code, data = self.mtp_cmd(0x1008, (handle,))
        if code == 0x2001 and len(data) > 52:
            name, _ = self._parse_mtp_string(data, 52)
            return name
        return ""

    def _open_mtp_screenshots(self):
        if not self.ep_in or not self.ep_out:
            raise RuntimeError("No MTP Bulk IN/OUT endpoints found on this USB device.")
        if not self.claimed:
            r = self.lib.libusb_claim_interface(self.h, self.mtp_iface)
            if r != 0:
                raise RuntimeError(
                    f"claim_interface({self.mtp_iface}) failed: {r}. "
                    "Ensure WinUSB is bound via Zadig."
                )
            self.claimed = True
        self._drain_mtp_stale_packets()
        code, _ = self.mtp_cmd(0x1002, (1,))
        if code not in (0x2001, 0x201E):
            raise RuntimeError(f"MTP OpenSession failed: 0x{code:04x}")

        code, data = self.mtp_cmd(0x1004)
        storages = self._parse_u32_array(data)
        if not storages:
            raise RuntimeError(
                "No MTP storage exposed — the phone may still be locked or in Charging Only mode."
            )
        sid = storages[0]

        code, data = self.mtp_cmd(0x1007, (sid, 0x0000, 0xFFFFFFFF))
        root_handles = self._parse_u32_array(data)
        # Locate all Screenshot(s) folders under Pictures/DCIM. Some phones
        # keep creating files in the singular "Screenshot" folder while a stale
        # legacy "Screenshots" folder also exists (or vice versa), so scan both.
        root_map = {self._get_object_filename(h): h for h in root_handles}
        screenshot_handles = []
        found_folder = False
        seen_folders = set()
        for parent_name in ("Pictures", "DCIM"):
            if parent_name not in root_map:
                continue
            code, data = self.mtp_cmd(0x1007, (sid, 0x0000, root_map[parent_name]))
            for h in self._parse_u32_array(data):
                if h in seen_folders:
                    continue
                folder_name = self._get_object_filename(h)
                if folder_name.lower() not in ("screenshots", "screenshot"):
                    continue
                seen_folders.add(h)
                found_folder = True
                code, data = self.mtp_cmd(0x1007, (sid, 0x0000, h))
                screenshot_handles.extend(self._parse_u32_array(data))

        if not found_folder:
            raise RuntimeError(
                "Could not find a Screenshots/Screenshot folder under Pictures or DCIM."
            )
        return screenshot_handles

    def _close_mtp(self):
        try:
            self.mtp_cmd(0x1003)
        except Exception:
            pass
        if self.claimed:
            self.lib.libusb_release_interface(self.h, self.mtp_iface)
            self.claimed = False

    # --- MTP unlock confirmation ---
    def _probe_mtp_storage_strict(self):
        """Return MTP storage IDs, None if none exposed, or raise on USB errors.

        Leaf MTP-level refusals (locked / no session) and libusb timeouts return
        None; transport failures propagate as MtpTransportError so the wait loop
        can attempt a reconnect after USB re-enumeration.
        """
        if not getattr(self, "_handle_open", False):
            return None
        if not self.ep_in or not self.ep_out:
            return None
        session_open = False
        try:
            if not self.claimed:
                r = self.lib.libusb_claim_interface(self.h, self.mtp_iface)
                if r != 0:
                    raise MtpTransportError(
                        f"claim_interface({self.mtp_iface}) failed: {r}. "
                        "Ensure WinUSB is bound via Zadig.",
                        r,
                    )
                self.claimed = True
            self._drain_mtp_stale_packets()
            try:
                code, _ = self.mtp_cmd(
                    0x1002, (1,), timeout_ms=MTP_PROBE_TIMEOUT_MS
                )
                if code not in (0x2001, 0x201E):  # OK or Session Already Open
                    return None
                session_open = True
                code, data = self.mtp_cmd(0x1004, timeout_ms=MTP_PROBE_TIMEOUT_MS)
            except MtpTransportError as exc:
                if exc.code == LIBUSB_ERROR_TIMEOUT:
                    return None
                raise
            if code != 0x2001:
                return None
            storages = self._parse_u32_array(data)
            return storages or None
        finally:
            if self.claimed:
                if session_open:
                    try:
                        self.mtp_cmd(0x1003, timeout_ms=MTP_PROBE_TIMEOUT_MS)
                    except Exception:
                        pass
                try:
                    self.lib.libusb_release_interface(self.h, self.mtp_iface)
                except Exception:
                    pass
                self.claimed = False

    def probe_mtp_storage(self):
        """Return exposed MTP storage IDs, or None if unavailable (locked/Charging only)."""
        try:
            return self._probe_mtp_storage_strict()
        except Exception:
            return None

    def _find_android_mtp_candidates(self):
        """Return known Android (VID, PID) pairs that expose MTP bulk endpoints."""
        candidates = []
        seen = set()
        try:
            devices = list_usb_devices(self.lib)
        except Exception:
            return candidates
        for vid, pid, _ in devices:
            if vid not in ANDROID_VIDS or (vid, pid) in seen:
                continue
            seen.add((vid, pid))
            other = None
            try:
                other = PhoneBridge(self.lib, vid, pid)
                if other.ep_in and other.ep_out:
                    candidates.append((vid, pid))
            except Exception:
                continue
            finally:
                if other is not None:
                    try:
                        other.close()
                    except Exception:
                        pass
        return candidates

    def _attempt_reconnect(self):
        """Reopen the device after re-enumeration.

        Returns (ok, error_message, ambiguous). An unpinned device may follow a
        changed VID/PID only when exactly one known Android MTP device is found.
        """
        self._close_device()
        original_vid, original_pid = self.vid, self.pid
        try:
            self._open_device(original_vid, original_pid)
            return True, None, False
        except Exception as exc:
            same_error = str(exc)
        if getattr(self, "pinned", False):
            return (
                False,
                f"could not reopen pinned device "
                f"{original_vid:04x}:{original_pid:04x}: {same_error}",
                False,
            )
        try:
            candidates = self._find_android_mtp_candidates()
        except Exception as exc:
            return False, f"could not scan for Android MTP devices: {exc}", False
        if len(candidates) == 1:
            vid, pid = candidates[0]
            try:
                self._open_device(vid, pid)
                return True, None, False
            except Exception as exc:
                return (
                    False,
                    f"could not open detected Android MTP device "
                    f"{vid:04x}:{pid:04x}: {exc}",
                    False,
                )
        if len(candidates) > 1:
            listing = ", ".join(f"{vid:04x}:{pid:04x}" for vid, pid in candidates)
            return (
                False,
                f"multiple Android devices with MTP endpoints found ({listing}); "
                "refusing to guess — reconnect it or pass explicit --vid/--pid",
                True,
            )
        return (
            False,
            f"could not reopen {original_vid:04x}:{original_pid:04x} "
            f"({same_error}); no known Android device with MTP endpoints was found",
            False,
        )

    def _set_wait_result(self, status, message, storages=None):
        self.last_wait_status = status
        self.last_wait_message = message
        self.last_wait_storages = storages
        return status

    def wait_for_unlock(self, timeout=DEFAULT_WAIT_TIMEOUT):
        """Poll MTP until storage is exposed; returns confirmed, timeout, or error.

        A timeout is only "unconfirmed": locked screens, wrong credentials,
        Charging-only USB mode, and OEM USB restrictions can all prevent MTP.
        """
        timeout = float(timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Wait timeout must be a finite positive number of seconds")
        deadline = time.monotonic() + timeout
        last_error = None
        while True:
            if not getattr(self, "_handle_open", False):
                ok, err, ambiguous = self._attempt_reconnect()
                if ok:
                    last_error = None
                else:
                    last_error = err
                    if ambiguous:
                        return self._set_wait_result(
                            "error",
                            f"Unlock unconfirmed: USB/device error: {err}",
                        )
            storages = None
            if getattr(self, "_handle_open", False):
                try:
                    storages = self._probe_mtp_storage_strict()
                except MtpTransportError as exc:
                    if exc.code == LIBUSB_ERROR_TIMEOUT:
                        # Normal while locked or Charging-only; keep polling.
                        last_error = None
                        storages = None
                    else:
                        ok, err, ambiguous = self._attempt_reconnect()
                        if ok:
                            last_error = None
                            try:
                                storages = self._probe_mtp_storage_strict()
                            except MtpTransportError as retry_exc:
                                if retry_exc.code == LIBUSB_ERROR_TIMEOUT:
                                    last_error = None
                                else:
                                    last_error = str(retry_exc)
                                    self._close_device()
                            except Exception as retry_exc:
                                return self._set_wait_result(
                                    "error",
                                    f"Unlock unconfirmed: MTP probe error: {retry_exc}",
                                )
                        else:
                            last_error = err
                            if ambiguous:
                                return self._set_wait_result(
                                    "error",
                                    f"Unlock unconfirmed: USB/device error: {err}",
                                )
                except Exception as exc:
                    return self._set_wait_result(
                        "error",
                        f"Unlock unconfirmed: MTP probe error: {exc}",
                    )
                else:
                    last_error = None
            if storages:
                return self._set_wait_result(
                    "confirmed",
                    f"Unlock confirmed: MTP storage is exposed ({len(storages)} storage(s)).",
                    list(storages),
                )
            now = time.monotonic()
            if now >= deadline:
                break
            time.sleep(min(MTP_WAIT_POLL_INTERVAL, deadline - now))
        if last_error is not None:
            return self._set_wait_result(
                "error",
                f"Unlock unconfirmed: USB/device error: {last_error}",
            )
        return self._set_wait_result(
            "timeout",
            f"Unlock unconfirmed: no MTP storage appeared within {timeout:g} s. "
            "This does not prove the credential was wrong: the phone may still be "
            "locked, the screen may be asleep, or USB may be in Charging only mode "
            "or blocked by the device/OEM.",
        )

    def pull_handle(self, handle, out_path):
        name = self._get_object_filename(handle)
        code, img_bytes = self.mtp_cmd(0x1009, (handle,))
        if code != 0x2001:
            raise RuntimeError(f"MTP GetObject failed: 0x{code:04x}")
        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(img_bytes)
        print(f"Pulled {name} (handle=0x{handle:x}, {len(img_bytes)} bytes) -> {out_path}")

    def do_and_snap(self, tokens, out_path):
        try:
            before_set = set(self._open_mtp_screenshots())
            print(f"Screenshots before: {len(before_set)}")
        finally:
            self._close_mtp()

        self.send_keys(tokens + ["sleep:0.8", "prtsc", "sleep:2.5"])

        try:
            after_set = set(self._open_mtp_screenshots())
            new_handles = sorted(after_set - before_set)
            print(f"Screenshots after:  {len(after_set)} (new: {[hex(x) for x in new_handles]})")
            if not new_handles:
                raise RuntimeError(
                    "No new screenshot saved! The phone may be asleep or showing a FLAG_SECURE "
                    "(password/lock) screen. Try `keys left` or `do meta+enter meta+i`."
                )
            self.pull_handle(new_handles[-1], out_path)
        finally:
            self._close_mtp()


def parse_hex_or_int(val):
    return int(val, 0)


def main():
    parser = argparse.ArgumentParser(
        description="Android Black-Screen Rescue Bridge (AOA 2.0 HID + Raw MTP)"
    )
    parser.add_argument("--vid", type=parse_hex_or_int, help="USB Vendor ID (e.g. 0x0E8D)")
    parser.add_argument("--pid", type=parse_hex_or_int, help="USB Product ID (e.g. 0x2008)")
    parser.add_argument("--libusb", help="Explicit path to libusb-1.0.dll / .so / .dylib")
    parser.add_argument("--out", default="latest.png", help="Output PNG path (default: latest.png)")
    parser.add_argument(
        "--legacy",
        action="store_true",
        help="Use the legacy Space/Backspace/type unlock sequence",
    )
    parser.add_argument(
        "--no-enter",
        action="store_true",
        help="Do not press Enter after typing the unlock credential",
    )
    parser.add_argument(
        "--grid",
        help="Pattern grid bounds x0,y0,x1,y1 in normalized screen coordinates",
    )
    parser.add_argument(
        "--grid-profile",
        help='JSON profile file containing {"grid": [x0,y0,x1,y1]}',
    )
    parser.add_argument(
        "--bouncer-delay-ms",
        type=float,
        help=(
            "Override wait after swipe-up for the lock bouncer in milliseconds "
            "(default: 900 unlock, 1500 pattern)"
        ),
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Poll MTP after unlock/pattern to confirm storage is exposed",
    )
    parser.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help=(
            "Seconds to poll MTP for unlock confirmation with --wait "
            f"(default: {DEFAULT_WAIT_TIMEOUT:g})"
        ),
    )
    parser.add_argument(
        "command",
        choices=[
            "list", "gui", "wake", "tap", "swipe", "unlock", "pattern", "aim", "snap",
            "do", "keys", "approve-rsa",
        ],
        help="Action to perform",
    )
    parser.add_argument("args", nargs="*", help="Command arguments (e.g. key tokens or password)")
    ns = parser.parse_args()

    if ns.command == "gui":
        try:
            import phone_bridge_gui
        except ImportError as exc:
            parser.error(f"GUI requires tkinter: {exc}")
        phone_bridge_gui.main(libusb_path=ns.libusb, out_path=ns.out)
        return

    tap_args = None
    swipe_args = None
    if ns.command == "tap":
        if len(ns.args) != 2:
            parser.error("tap requires: tap <x> <y> (normalized coordinates 0..1)")
        try:
            tap_args = tuple(float(v) for v in ns.args)
        except ValueError:
            parser.error("tap coordinates must be numbers")
        if not all(math.isfinite(v) for v in tap_args):
            parser.error("tap coordinates must be finite numbers")
    elif ns.command == "swipe":
        if len(ns.args) not in (4, 5):
            parser.error("swipe requires: swipe <x0> <y0> <x1> <y1> [duration_ms]")
        try:
            swipe_args = tuple(float(v) for v in ns.args)
        except ValueError:
            parser.error("swipe arguments must be numbers")
        if not all(math.isfinite(v) for v in swipe_args):
            parser.error("swipe arguments must be finite numbers")
        if len(swipe_args) == 4:
            swipe_args += (float(TOUCH_SWIPE_DURATION_MS),)
        if swipe_args[4] < 0:
            parser.error("swipe duration_ms must be non-negative")

    unlock_password = None
    if ns.command == "unlock":
        if len(ns.args) != 1:
            parser.error(
                "unlock requires exactly one credential: "
                "unlock [--legacy] [--no-enter] <password_or_pin>"
            )
        unlock_password = ns.args[0]
        if not unlock_password:
            parser.error("unlock credential must not be empty")
        try:
            validate_text(unlock_password)
        except ValueError as exc:
            parser.error(str(exc))

    pattern_value = None
    pattern_grid = None
    using_default_pattern_grid = False
    if ns.command == "pattern":
        if len(ns.args) != 1:
            parser.error(
                "pattern requires exactly one pattern: pattern <digits 1-9> "
                "[--grid x0,y0,x1,y1 | --grid-profile FILE]"
            )
        pattern_value = ns.args[0]
        try:
            parse_pattern(pattern_value)
        except ValueError as exc:
            parser.error(str(exc))
        if ns.grid is not None and ns.grid_profile is not None:
            parser.error("use either --grid or --grid-profile, not both")
        try:
            if ns.grid is not None:
                pattern_grid = parse_grid_bounds(ns.grid)
            elif ns.grid_profile is not None:
                pattern_grid = load_grid_profile(ns.grid_profile)
            else:
                pattern_grid = DEFAULT_PATTERN_GRID_BOUNDS
                using_default_pattern_grid = True
        except ValueError as exc:
            parser.error(str(exc))

    bouncer_delay_override = None
    if ns.bouncer_delay_ms is not None:
        if not math.isfinite(ns.bouncer_delay_ms) or ns.bouncer_delay_ms < 0:
            parser.error("--bouncer-delay-ms must be a finite non-negative number")
        bouncer_delay_override = ns.bouncer_delay_ms / 1000.0
    if not math.isfinite(ns.wait_timeout) or ns.wait_timeout <= 0:
        parser.error("--wait-timeout must be a finite positive number of seconds")

    if using_default_pattern_grid:
        default_grid_text = ",".join(f"{v:g}" for v in DEFAULT_PATTERN_GRID_BOUNDS)
        print(
            "WARNING: pattern grid is uncalibrated; using default portrait bounds "
            f"{default_grid_text}. Verify or calibrate on a visible screen, or pass "
            "--grid x0,y0,x1,y1 or --grid-profile FILE.",
            file=sys.stderr,
        )

    lib_path = find_libusb(ns.libusb)
    lib = load_libusb(lib_path)

    if ns.command == "list":
        print(f"Using libusb: {lib_path}")
        for vid, pid, cls in list_usb_devices(lib):
            tag = "  <-- likely Android" if vid in ANDROID_VIDS else ""
            print(f"  VID=0x{vid:04X}  PID=0x{pid:04X}  class=0x{cls:02X}{tag}")
        return

    if ns.command == "approve-rsa":
        print("Step 1: Starting ADB server to trigger the RSA debugging dialog...")
        subprocess.run(["adb", "start-server"], check=False)
        time.sleep(3.0)
        print("Step 2: Stopping ADB server so libusb can open the device (dialog stays on screen)...")
        subprocess.run(["adb", "kill-server"], check=False)
        time.sleep(0.5)
        vid, pid = (ns.vid, ns.pid) if (ns.vid and ns.pid) else auto_detect_device(lib)
        bridge = PhoneBridge(lib, vid, pid)
        try:
            # Tab -> Cancel, Up -> Always allow checkbox, Space -> check, Down -> Cancel, Right -> Allow, Enter
            bridge.send_keys(["tab", "up", "space", "down", "right", "enter"])
            print("Step 3: Sent 'Always allow' + 'Allow' keystrokes!")
        finally:
            bridge.close()
        time.sleep(2.0)
        subprocess.run(["adb", "devices", "-l"], check=False)
        return

    explicit_device = bool(ns.vid and ns.pid)
    vid, pid = (ns.vid, ns.pid) if explicit_device else auto_detect_device(lib)
    bridge = (
        PhoneBridge(lib, vid, pid, pinned=True)
        if explicit_device
        else PhoneBridge(lib, vid, pid)
    )
    try:
        if ns.command == "wake":
            bridge.send_wake()
            print("Wake key sent.")
        elif ns.command == "tap":
            bridge.touch_tap(*tap_args)
            print(f"Tap sent: ({tap_args[0]:g}, {tap_args[1]:g})")
        elif ns.command == "swipe":
            bridge.touch_swipe(*swipe_args)
            print(
                f"Swipe sent: ({swipe_args[0]:g}, {swipe_args[1]:g}) -> "
                f"({swipe_args[2]:g}, {swipe_args[3]:g}) in {swipe_args[4]:g} ms"
            )
        elif ns.command == "unlock":
            if ns.legacy:
                tokens = [
                    "space",
                    "sleep:0.8",
                    "space",
                    "sleep:0.8",
                    "backspace*12",
                    f"text:{unlock_password}",
                ]
                if not ns.no_enter:
                    tokens.append("enter")
                bridge.send_keys(tokens)
                print("Legacy unlock sequence sent.")
            else:
                unlock_kwargs = {"enter": not ns.no_enter}
                if bouncer_delay_override is not None:
                    unlock_kwargs["bouncer_delay"] = bouncer_delay_override
                bridge.unlock(unlock_password, **unlock_kwargs)
                print("Touch unlock sequence sent.")
            if ns.wait:
                wait_status = bridge.wait_for_unlock(ns.wait_timeout)
                print(
                    bridge.last_wait_message,
                    file=sys.stderr if wait_status == "error" else sys.stdout,
                )
        elif ns.command == "pattern":
            pattern_kwargs = {}
            if bouncer_delay_override is not None:
                pattern_kwargs["bouncer_delay"] = bouncer_delay_override
            bridge.draw_pattern(pattern_value, pattern_grid, **pattern_kwargs)
            grid_text = ",".join(f"{v:g}" for v in pattern_grid)
            print(f"Pattern sequence sent (grid: {grid_text}).")
            if ns.wait:
                wait_status = bridge.wait_for_unlock(ns.wait_timeout)
                print(
                    bridge.last_wait_message,
                    file=sys.stderr if wait_status == "error" else sys.stdout,
                )
        elif ns.command == "aim":
            step = int(ns.args[0]) if ns.args else 25
            bridge.run_aim_mode(step=step)
        elif ns.command == "keys":
            bridge.send_keys(ns.args)
            print("Keys sent:", ns.args)
        elif ns.command == "snap":
            bridge.do_and_snap([], ns.out)
        elif ns.command == "do":
            bridge.do_and_snap(ns.args, ns.out)
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
