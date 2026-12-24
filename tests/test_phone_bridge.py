"""Unit tests for AOA HID sessions, touch primitives, unlock, MTP confirmation, and CLI."""

import io
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import phone_bridge as pb


class RecordingCtrl:
    """Fake PhoneBridge._ctrl that records control transfers."""

    def __init__(self, fail_when=None):
        self.calls = []
        self.fail_when = fail_when or (lambda call: False)

    def __call__(self, req, val, idx, data=b""):
        call = (req, val, idx, bytes(data))
        self.calls.append(call)
        if self.fail_when(call):
            raise RuntimeError(f"simulated control transfer failure: {call[:3]}")
        return len(data)


def make_bridge(ctrl):
    bridge = pb.PhoneBridge.__new__(pb.PhoneBridge)
    bridge._ctrl = ctrl
    return bridge


class FakeUsbLib:
    def __init__(self, claim_result=0, bulk_results=None):
        self.claim_result = claim_result
        self.bulk_results = list(bulk_results or [])
        self.bulk_calls = []
        self.claims = []
        self.releases = []
        self.closed = []
        self.exited = []

    def libusb_claim_interface(self, h, iface):
        self.claims.append((h, iface))
        return self.claim_result

    def libusb_release_interface(self, h, iface):
        self.releases.append((h, iface))
        return 0

    def libusb_bulk_transfer(self, h, ep, buf, length, transferred, timeout_ms):
        r = (
            self.bulk_results.pop(0)
            if self.bulk_results
            else pb.LIBUSB_ERROR_TIMEOUT
        )
        self.bulk_calls.append((h, ep, timeout_ms, r))
        return r

    def libusb_close(self, h):
        self.closed.append(h)

    def libusb_exit(self, ctx):
        self.exited.append(ctx)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay


def make_mtp_bridge(pinned=False, lib=None):
    bridge = pb.PhoneBridge.__new__(pb.PhoneBridge)
    bridge.lib = FakeUsbLib() if lib is None else lib
    bridge.h = 0x1234
    bridge.ctx = "fake-ctx"
    bridge.vid = 0x0E8D
    bridge.pid = 0x2008
    bridge._handle_open = True
    bridge.txid = 1
    bridge.claimed = False
    bridge.mtp_iface = 0
    bridge.ep_in = 0x81
    bridge.ep_out = 0x01
    bridge.pinned = pinned
    bridge.last_wait_status = None
    bridge.last_wait_message = ""
    bridge.last_wait_storages = None
    return bridge


class HidSessionTests(unittest.TestCase):
    def test_context_manager_registers_sends_neutral_and_unregisters(self):
        ctrl = RecordingCtrl()
        with pb.HidSession(ctrl) as hid:
            hid.register(pb.HID_ID_SYSTEM_CONTROL, pb.SYSTEM_REPORT_DESC)
            hid.send(pb.HID_ID_SYSTEM_CONTROL, b"\x01")

        self.assertEqual(
            ctrl.calls,
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, len(pb.SYSTEM_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_SYSTEM_CONTROL, 0, pb.SYSTEM_REPORT_DESC),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x01"),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )

    def test_wait_ready_sleeps_once_after_registration(self):
        ctrl = RecordingCtrl()
        with mock.patch.object(pb.time, "sleep") as sleep:
            with pb.HidSession(ctrl) as hid:
                hid.register(pb.HID_ID_KEYBOARD, pb.KEYBOARD_REPORT_DESC)
                hid.register(pb.HID_ID_SYSTEM_CONTROL, pb.SYSTEM_REPORT_DESC)
                self.assertEqual(sleep.call_count, 0)
                hid.wait_ready()
                hid.wait_ready()

        sleep.assert_called_once_with(pb.HID_STARTUP_DELAY)

    def test_close_on_exception_cleans_up(self):
        ctrl = RecordingCtrl()
        keyboard_down = bytes([0, 0, pb.KEY_MAP["a"], 0, 0, 0, 0, 0])

        with self.assertRaisesRegex(RuntimeError, "boom"):
            with pb.HidSession(ctrl) as hid:
                hid.register(pb.HID_ID_KEYBOARD, pb.KEYBOARD_REPORT_DESC)
                hid.send(pb.HID_ID_KEYBOARD, keyboard_down)
                raise RuntimeError("boom")

        self.assertEqual(
            ctrl.calls[-2:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
            ],
        )

    def test_partial_registration_is_unregistered(self):
        ctrl = RecordingCtrl(
            fail_when=lambda call: call[0] == pb.ACCESSORY_SET_HID_REPORT_DESC
        )
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            with pb.HidSession(ctrl) as hid:
                hid.register(pb.HID_ID_KEYBOARD, pb.KEYBOARD_REPORT_DESC)

        self.assertEqual(
            ctrl.calls,
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_KEYBOARD, len(pb.KEYBOARD_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_KEYBOARD, 0, pb.KEYBOARD_REPORT_DESC),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
            ],
        )

    def test_close_is_best_effort_and_idempotent(self):
        ctrl = RecordingCtrl()
        hid = pb.HidSession(ctrl)
        hid.register(pb.HID_ID_KEYBOARD, pb.KEYBOARD_REPORT_DESC)
        hid.send(pb.HID_ID_KEYBOARD, b"\x01")
        ctrl.fail_when = lambda call: call[0] == pb.ACCESSORY_SEND_HID_EVENT

        hid.close()
        self.assertEqual(
            ctrl.calls[-2:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(1)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
            ],
        )
        calls_after_close = list(ctrl.calls)
        hid.close()
        self.assertEqual(ctrl.calls, calls_after_close)

    def test_send_requires_registration(self):
        hid = pb.HidSession(RecordingCtrl())
        with self.assertRaisesRegex(RuntimeError, "not registered"):
            hid.send(pb.HID_ID_KEYBOARD, bytes(8))


class WakeTests(unittest.TestCase):
    def test_system_report_descriptor_and_wake_reports(self):
        self.assertEqual(
            pb.SYSTEM_REPORT_DESC,
            bytes([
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
                0x81, 0x01,  #   Input (Constant)
                0xC0,        # End Collection
            ]),
        )
        self.assertEqual(pb.build_wake_report(True), b"\x01")
        self.assertEqual(pb.build_wake_report(False), b"\x00")

    def test_send_wake_registers_presses_releases_and_cleans_up(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.send_wake()

        self.assertEqual(
            ctrl.calls,
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, len(pb.SYSTEM_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_SYSTEM_CONTROL, 0, pb.SYSTEM_REPORT_DESC),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x01"),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )
        self.assertEqual(
            sleep.call_args_list,
            [mock.call(pb.HID_STARTUP_DELAY), mock.call(pb.WAKE_PRESS_DELAY)],
        )

    def test_send_wake_cleans_up_if_press_fails(self):
        ctrl = RecordingCtrl(
            fail_when=lambda call: call[0] == pb.ACCESSORY_SEND_HID_EVENT and call[3] == b"\x01"
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.send_wake()

        self.assertEqual(
            ctrl.calls[-2:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )
        sleep.assert_called_once_with(pb.HID_STARTUP_DELAY)


class SendKeysRegressionTests(unittest.TestCase):
    def test_send_keys_uses_shared_hid_session_and_preserves_tokens(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.send_keys(["text:A", "meta+i"])

        self.assertEqual(
            ctrl.calls[:3],
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_KEYBOARD, len(pb.KEYBOARD_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_KEYBOARD, 0, pb.KEYBOARD_REPORT_DESC),
            ],
        )
        sends = [call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT]
        self.assertEqual(
            sends,
            [
                bytes([pb.MOD_SHIFT, 0, pb.KEY_MAP["a"], 0, 0, 0, 0, 0]),
                bytes(8),
                bytes([pb.MOD_META, 0, pb.KEY_MAP["i"], 0, 0, 0, 0, 0]),
                bytes(8),
                bytes(8),  # neutral report on close
            ],
        )
        self.assertEqual(ctrl.calls[-1], (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""))
        self.assertEqual(sleep.call_args_list[0], mock.call(pb.HID_STARTUP_DELAY))
        self.assertEqual(sleep.call_args_list.count(mock.call(pb.HID_STARTUP_DELAY)), 1)

    def test_send_keys_cleans_up_on_invalid_token(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaises(KeyError):
                bridge.send_keys(["space", "not_a_key"])

        self.assertEqual(
            ctrl.calls[-2:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
            ],
        )


class TextCharMapTests(unittest.TestCase):
    def test_printable_ascii_map_is_complete_and_us_qwerty(self):
        self.assertEqual(
            set(pb.TEXT_CHAR_MAP),
            {chr(i) for i in range(0x20, 0x7F)},
        )
        expected = {
            "a": (0x04, 0),
            "A": (0x04, pb.MOD_SHIFT),
            "1": (0x1E, 0),
            "!": (0x1E, pb.MOD_SHIFT),
            "0": (0x27, 0),
            "@": (0x1F, pb.MOD_SHIFT),
            "_": (0x2D, pb.MOD_SHIFT),
            "~": (0x35, pb.MOD_SHIFT),
            "{": (0x2F, pb.MOD_SHIFT),
            "}": (0x30, pb.MOD_SHIFT),
            "|": (0x31, pb.MOD_SHIFT),
            ":": (0x33, pb.MOD_SHIFT),
            '"': (0x34, pb.MOD_SHIFT),
            "<": (0x36, pb.MOD_SHIFT),
            ">": (0x37, pb.MOD_SHIFT),
            "?": (0x38, pb.MOD_SHIFT),
            " ": (0x2C, 0),
            "[": (0x2F, 0),
            "\\": (0x31, 0),
            "`": (0x35, 0),
        }
        for ch, expected_key in expected.items():
            with self.subTest(ch=ch):
                self.assertEqual(pb.lookup_text_char(ch), expected_key)
                self.assertEqual(pb.TEXT_CHAR_MAP[ch], expected_key)

    def test_lookup_text_char_rejects_unsupported_characters_clearly(self):
        for bad in ("é", "\n", "\t", "", "ab"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "Unsupported character"):
                    pb.lookup_text_char(bad)

    def test_send_keys_text_types_uppercase_and_symbols(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)
        text = "@_!~{}A"

        with mock.patch.object(pb.time, "sleep"):
            bridge.send_keys([f"text:{text}"])

        expected_sends = []
        for ch in text:
            usage, mod = pb.lookup_text_char(ch)
            expected_sends.append(bytes([mod, 0, usage, 0, 0, 0, 0, 0]))
            expected_sends.append(bytes(8))
        expected_sends.append(bytes(8))  # neutral report on close
        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        self.assertEqual(sends, expected_sends)
        self.assertEqual(
            ctrl.calls[-1],
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
        )

    def test_send_keys_rejects_unsupported_text_char_before_partial_text_cleanup(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "Unsupported character"):
                bridge.send_keys(["space", "text:Aé"])

        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        self.assertEqual(
            sends,
            [
                bytes([0, 0, pb.KEY_MAP["space"], 0, 0, 0, 0, 0]),
                bytes(8),
                bytes(8),  # neutral report on close
            ],
        )
        self.assertEqual(
            ctrl.calls[-1],
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
        )


class TouchPrimitiveTests(unittest.TestCase):
    def test_touchscreen_descriptor_and_hid_id(self):
        self.assertEqual(pb.HID_ID_TOUCHSCREEN, 2)
        self.assertEqual(
            pb.TOUCHSCREEN_REPORT_DESC,
            bytes([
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
                0x81, 0x02,        #     Input (Data, Var, Abs)
                0x75, 0x06,        #     Report Size (6)
                0x95, 0x01,        #     Report Count (1)
                0x81, 0x01,        #     Input (Constant) - flags padding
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
            ]),
        )
        self.assertIn(bytes([0x09, 0x51]), pb.TOUCHSCREEN_REPORT_DESC)
        self.assertIn(bytes([0x09, 0x54]), pb.TOUCHSCREEN_REPORT_DESC)

    def test_normalize_to_raw_clamps_and_scales(self):
        self.assertEqual(pb.normalize_to_raw(0.0), 0)
        self.assertEqual(pb.normalize_to_raw(0.25), 8192)
        self.assertEqual(pb.normalize_to_raw(0.5), 16384)
        self.assertEqual(pb.normalize_to_raw(1.0), 32767)
        self.assertEqual(pb.normalize_to_raw(-2.0), 0)
        self.assertEqual(pb.normalize_to_raw(2.0), 32767)
        with self.assertRaises(ValueError):
            pb.normalize_to_raw(float("nan"))
        with self.assertRaises(ValueError):
            pb.normalize_to_raw(float("inf"))

    def test_build_touch_report_encodes_flags_contact_xy_and_count(self):
        self.assertEqual(
            pb.build_touch_report(True, 0.5, 0.25),
            b"\x03\x00\x00\x40\x00\x20\x01",
        )
        self.assertEqual(
            pb.build_touch_report(False, 0.5, 0.25),
            b"\x00\x00\x00\x40\x00\x20\x01",
        )
        self.assertEqual(
            pb.build_touch_report(True, -0.5, 1.5),
            b"\x03\x00\x00\x00\xff\x7f\x01",
        )
        self.assertEqual(len(pb.build_touch_report(True, 0.5, 0.5)), 7)

    def test_interpolate_line_returns_evenly_spaced_points_and_timing(self):
        points = pb.interpolate_line(0.5, 0.82, 0.5, 0.22, 4, 280)

        self.assertEqual(len(points), 5)
        self.assertEqual(points[0], (0.5, 0.82, 0.0))
        self.assertAlmostEqual(points[-1][0], 0.5)
        self.assertAlmostEqual(points[-1][1], 0.22)
        for i, expected_y in enumerate((0.82, 0.67, 0.52, 0.37, 0.22)):
            self.assertAlmostEqual(points[i][0], 0.5)
            self.assertAlmostEqual(points[i][1], expected_y)
            self.assertAlmostEqual(points[i][2], 0.0 if i == 0 else 0.07)
        self.assertAlmostEqual(sum(point[2] for point in points), 0.28)

    def test_interpolate_line_rejects_invalid_steps_or_duration(self):
        with self.assertRaises(ValueError):
            pb.interpolate_line(0.5, 0.5, 0.5, 0.2, 0, 280)
        with self.assertRaises(ValueError):
            pb.interpolate_line(0.5, 0.5, 0.5, 0.2, 4, -1)


class TouchTapTests(unittest.TestCase):
    def test_touch_tap_registers_taps_and_unregisters(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)
        down = pb.build_touch_report(True, 0.5, 0.25)
        up = pb.build_touch_report(False, 0.5, 0.25)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.touch_tap(0.5, 0.25)

        self.assertEqual(
            ctrl.calls,
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_TOUCHSCREEN, len(pb.TOUCHSCREEN_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_TOUCHSCREEN, 0, pb.TOUCHSCREEN_REPORT_DESC),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, down),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, up),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
            ],
        )
        self.assertEqual(
            sleep.call_args_list,
            [mock.call(pb.HID_STARTUP_DELAY), mock.call(pb.TOUCH_TAP_HOLD_DELAY)],
        )

    def test_touch_tap_lifts_finger_on_interruption(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)
        down = pb.build_touch_report(True, 0.5, 0.5)
        up = pb.build_touch_report(False, 0.5, 0.5)

        with mock.patch.object(pb.time, "sleep", side_effect=[None, KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                bridge.touch_tap(0.5, 0.5)

        sends = [call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT]
        self.assertEqual(sends, [down, up, bytes(7)])
        self.assertEqual(ctrl.calls[-1], (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""))

    def test_touch_tap_lifts_finger_if_down_send_fails(self):
        failed_down = pb.build_touch_report(True, 0.5, 0.5)
        ctrl = RecordingCtrl(
            fail_when=lambda call: call[0] == pb.ACCESSORY_SEND_HID_EVENT and call[3] == failed_down
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.touch_tap(0.5, 0.5)

        sends = [call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT]
        self.assertEqual(
            sends,
            [
                failed_down,
                pb.build_touch_report(False, 0.5, 0.5),
                bytes(7),
            ],
        )


class TouchSwipeTests(unittest.TestCase):
    def test_touch_swipe_sends_down_moves_explicit_up_and_cleanup(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.touch_swipe(0.5, 0.8, 0.5, 0.2, duration_ms=100, steps=2)

        self.assertEqual(
            ctrl.calls[:3],
            [
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, pb.HID_ID_TOUCHSCREEN, len(pb.TOUCHSCREEN_REPORT_DESC), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, pb.HID_ID_TOUCHSCREEN, 0, pb.TOUCHSCREEN_REPORT_DESC),
            ],
        )
        sends = [call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT]
        self.assertEqual(
            sends,
            [
                pb.build_touch_report(True, 0.5, 0.8),
                pb.build_touch_report(True, 0.5, 0.5),
                pb.build_touch_report(True, 0.5, 0.2),
                pb.build_touch_report(False, 0.5, 0.2),
                bytes(7),
            ],
        )
        self.assertEqual([report[0] for report in sends], [3, 3, 3, 0, 0])
        self.assertEqual(ctrl.calls[-1], (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""))
        self.assertEqual(sleep.call_args_list[0], mock.call(pb.HID_STARTUP_DELAY))
        self.assertEqual(sleep.call_args_list[1], mock.call(pb.TOUCH_SETTLE_DELAY))
        self.assertEqual(len(sleep.call_args_list), 4)
        for sleep_call in sleep.call_args_list[2:]:
            self.assertAlmostEqual(sleep_call.args[0], 0.05)

    def test_touch_swipe_explicitly_lifts_after_mid_gesture_failure(self):
        failed_move = pb.build_touch_report(True, 0.5, 0.5)
        ctrl = RecordingCtrl(
            fail_when=lambda call: call[0] == pb.ACCESSORY_SEND_HID_EVENT and call[3] == failed_move
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.touch_swipe(0.5, 0.8, 0.5, 0.2, duration_ms=100, steps=2)

        self.assertEqual(
            ctrl.calls[-3:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, pb.build_touch_report(False, 0.5, 0.8)),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
            ],
        )

    def test_touch_swipe_lifts_finger_if_down_send_fails(self):
        failed_down = pb.build_touch_report(True, 0.5, 0.8)
        ctrl = RecordingCtrl(
            fail_when=lambda call: call[0] == pb.ACCESSORY_SEND_HID_EVENT and call[3] == failed_down
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.touch_swipe(0.5, 0.8, 0.5, 0.2, duration_ms=100, steps=2)

        sends = [call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT]
        self.assertEqual(
            sends,
            [
                failed_down,
                pb.build_touch_report(False, 0.5, 0.8),
                bytes(7),
            ],
        )

    def test_touch_swipe_validates_arguments_before_registering_hid(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with self.assertRaises(ValueError):
            bridge.touch_swipe(0.5, 0.8, 0.5, 0.2, duration_ms=-1)
        self.assertEqual(ctrl.calls, [])


class PatternGeometryTests(unittest.TestCase):
    def test_parse_pattern_accepts_4_to_9_unique_digits_in_order(self):
        self.assertEqual(pb.parse_pattern("1235789"), (1, 2, 3, 5, 7, 8, 9))
        self.assertEqual(pb.parse_pattern("9876"), (9, 8, 7, 6))
        self.assertEqual(pb.parse_pattern("123456789"), tuple(range(1, 10)))

    def test_parse_pattern_rejects_invalid_patterns(self):
        for pattern in ("", "123", "1234567891", "0123", "12a4", "12341", "12345 6", None, 1234):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValueError):
                    pb.parse_pattern(pattern)
        with self.assertRaisesRegex(ValueError, "length"):
            pb.parse_pattern("123")
        with self.assertRaisesRegex(ValueError, "more than once"):
            pb.parse_pattern("12341")
        with self.assertRaisesRegex(ValueError, "digits 1-9"):
            pb.parse_pattern("1230")

    def test_parse_grid_bounds_accepts_strings_lists_and_tuples(self):
        expected = (0.1, 0.2, 0.7, 0.8)
        self.assertEqual(pb.parse_grid_bounds("0.1,0.2,0.7,0.8"), expected)
        self.assertEqual(pb.parse_grid_bounds([0.1, 0.2, 0.7, 0.8]), expected)
        self.assertEqual(pb.parse_grid_bounds((0.1, 0.2, 0.7, 0.8)), expected)
        self.assertEqual(
            pb.parse_grid_bounds("0,0.41,1,0.86"),
            (0.0, 0.41, 1.0, 0.86),
        )

    def test_parse_grid_bounds_rejects_invalid_or_non_finite_bounds(self):
        for value in (
            "0.1,0.2,0.7",
            "0.1,0.2,0.7,0.8,0.9",
            "",
            "a,0.2,0.7,0.8",
            "nan,0.2,0.7,0.8",
            "inf,0.2,0.7,0.8",
            "0.7,0.2,0.1,0.8",
            "0.1,0.8,0.7,0.2",
            "-0.1,0.2,0.7,0.8",
            "0.1,0.2,1.1,0.8",
            "0.1,0.2,0.1,0.8",
            "0.1,0.2,0.7,0.2",
            None,
            123,
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    pb.parse_grid_bounds(value)

    def test_load_grid_profile_accepts_list_string_and_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_path = root / "list.json"
            list_path.write_text(
                '{"grid": [0.1, 0.2, 0.7, 0.8], "note": "test"}',
                encoding="utf-8",
            )
            self.assertEqual(pb.load_grid_profile(list_path), (0.1, 0.2, 0.7, 0.8))

            str_path = root / "str.json"
            str_path.write_text('{"grid": "0.1,0.2,0.7,0.8"}', encoding="utf-8")
            self.assertEqual(pb.load_grid_profile(str_path), (0.1, 0.2, 0.7, 0.8))

            bom_path = root / "bom.json"
            bom_path.write_bytes(b'\xef\xbb\xbf{"grid": [0.1, 0.2, 0.7, 0.8]}')
            self.assertEqual(pb.load_grid_profile(bom_path), (0.1, 0.2, 0.7, 0.8))

    def test_load_grid_profile_rejects_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            malformed = root / "malformed.json"
            malformed.write_text("{not json", encoding="utf-8")
            wrong_shape = root / "wrong.json"
            wrong_shape.write_text('{"bounds": [0, 0.41, 1, 0.86]}', encoding="utf-8")
            bad_grid = root / "badgrid.json"
            bad_grid.write_text('{"grid": [0.7, 0.2, 0.1, 0.8]}', encoding="utf-8")
            for path in (malformed, wrong_shape, bad_grid):
                with self.subTest(path=path.name):
                    with self.assertRaises(ValueError):
                        pb.load_grid_profile(path)
            with self.assertRaisesRegex(ValueError, "Could not read"):
                pb.load_grid_profile(root / "missing.json")

    def test_grid_centers_default_is_row_major_portrait_approximation(self):
        centers = pb.grid_centers()
        expected = {
            1: (1 / 6, 0.485),
            2: (0.5, 0.485),
            3: (5 / 6, 0.485),
            4: (1 / 6, 0.635),
            5: (0.5, 0.635),
            6: (5 / 6, 0.635),
            7: (1 / 6, 0.785),
            8: (0.5, 0.785),
            9: (5 / 6, 0.785),
        }
        for digit, (expected_x, expected_y) in expected.items():
            with self.subTest(digit=digit):
                x, y = centers[digit]
                self.assertAlmostEqual(x, expected_x)
                self.assertAlmostEqual(y, expected_y)

    def test_grid_centers_and_pattern_centers_use_custom_bounds_and_order(self):
        grid_bounds = (0.1, 0.2, 0.7, 0.8)
        expected = {
            1: (0.2, 0.3),
            2: (0.4, 0.3),
            3: (0.6, 0.3),
            4: (0.2, 0.5),
            5: (0.4, 0.5),
            6: (0.6, 0.5),
            7: (0.2, 0.7),
            8: (0.4, 0.7),
            9: (0.6, 0.7),
        }
        centers = pb.grid_centers(grid_bounds)
        for digit, expected_center in expected.items():
            x, y = centers[digit]
            self.assertAlmostEqual(x, expected_center[0])
            self.assertAlmostEqual(y, expected_center[1])
        ordered = pb.pattern_centers("1379", grid_bounds)
        self.assertEqual(len(ordered), 4)
        for actual, digit in zip(ordered, (1, 3, 7, 9)):
            expected_x, expected_y = expected[digit]
            self.assertAlmostEqual(actual[0], expected_x)
            self.assertAlmostEqual(actual[1], expected_y)

    def test_prepare_pattern_drag_builds_continuous_one_finger_drag(self):
        grid_bounds = (0.0, 0.0, 1.0, 1.0)
        centers = pb.grid_centers(grid_bounds)
        pattern = "1235"
        start, down, segments, last, up = pb.prepare_pattern_drag(
            pattern,
            grid_bounds,
            steps=2,
            segment_duration_ms=60,
        )

        self.assertEqual(start, centers[1])
        self.assertEqual(last, centers[5])
        self.assertEqual(down, pb.build_touch_report(True, *centers[1]))
        self.assertEqual(up, pb.build_touch_report(False, *centers[5]))

        digits = (1, 2, 3, 5)
        self.assertEqual(len(segments), len(digits) - 1)
        all_moves = []
        for segment, (src, dst) in zip(segments, zip(digits, digits[1:])):
            self.assertEqual(len(segment), 2)
            sx, sy = centers[src]
            ex, ey = centers[dst]
            mx, my = (sx + ex) / 2.0, (sy + ey) / 2.0
            midpoint = segment[0]
            endpoint = segment[1]
            self.assertAlmostEqual(midpoint[1], 0.03)
            self.assertAlmostEqual(midpoint[2], mx)
            self.assertAlmostEqual(midpoint[3], my)
            self.assertEqual(midpoint[0], pb.build_touch_report(True, mx, my))
            self.assertAlmostEqual(endpoint[1], 0.03)
            self.assertAlmostEqual(endpoint[2], ex)
            self.assertAlmostEqual(endpoint[3], ey)
            self.assertEqual(endpoint[0], pb.build_touch_report(True, ex, ey))
            all_moves.extend([midpoint[0], endpoint[0]])
        self.assertTrue(
            all(report[0] == pb.TOUCH_FLAGS_DOWN for report in all_moves)
        )

    def test_prepare_pattern_drag_validates_pattern_and_grid(self):
        with self.assertRaises(ValueError):
            pb.prepare_pattern_drag("123")
        with self.assertRaises(ValueError):
            pb.prepare_pattern_drag("1234", (0.5, 0.5, 0.5, 0.9))


class PatternDrawTests(unittest.TestCase):
    def _registration_calls(self):
        calls = []
        for hid_id, desc in (
            (pb.HID_ID_TOUCHSCREEN, pb.TOUCHSCREEN_REPORT_DESC),
            (pb.HID_ID_SYSTEM_CONTROL, pb.SYSTEM_REPORT_DESC),
        ):
            calls.extend([
                (pb.ACCESSORY_UNREGISTER_HID, hid_id, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, hid_id, len(desc), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, hid_id, 0, desc),
            ])
        return calls

    def test_draw_pattern_wakes_swipes_draws_one_gesture_and_cleans_up(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)
        pattern = "1235789"
        grid_bounds = (0.1, 0.2, 0.7, 0.8)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.draw_pattern(pattern, grid_bounds)

        expected_calls = self._registration_calls()
        expected_calls.extend([
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x01"),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
        ])
        swipe_points = pb.interpolate_line(
            *pb.UNLOCK_SWIPE_BOUNDS,
            steps=pb.TOUCH_SWIPE_STEPS,
            duration_ms=pb.TOUCH_SWIPE_DURATION_MS,
        )
        expected_calls.append((
            pb.ACCESSORY_SEND_HID_EVENT,
            pb.HID_ID_TOUCHSCREEN,
            0,
            pb.build_touch_report(True, *swipe_points[0][:2]),
        ))
        for x, y, _ in swipe_points[1:]:
            expected_calls.append((
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_TOUCHSCREEN,
                0,
                pb.build_touch_report(True, x, y),
            ))
        expected_calls.append((
            pb.ACCESSORY_SEND_HID_EVENT,
            pb.HID_ID_TOUCHSCREEN,
            0,
            pb.build_touch_report(False, *swipe_points[-1][:2]),
        ))

        _, down, segments, _, up = pb.prepare_pattern_drag(pattern, grid_bounds)
        expected_calls.append((pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, down))
        for segment in segments:
            for move_report, _, _, _ in segment:
                expected_calls.append((
                    pb.ACCESSORY_SEND_HID_EVENT,
                    pb.HID_ID_TOUCHSCREEN,
                    0,
                    move_report,
                ))
        expected_calls.append((pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, up))
        expected_calls.extend([
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
        ])
        self.assertEqual(ctrl.calls, expected_calls)
        self.assertFalse(any(
            call[1] == pb.HID_ID_KEYBOARD and call[0] in (
                pb.ACCESSORY_REGISTER_HID,
                pb.ACCESSORY_SEND_HID_EVENT,
            )
            for call in ctrl.calls
        ))

        sleeps = sleep.call_args_list
        self.assertEqual(sleeps[0], mock.call(pb.HID_STARTUP_DELAY))
        self.assertEqual(sleeps[1], mock.call(pb.WAKE_PRESS_DELAY))
        self.assertEqual(sleeps[2], mock.call(pb.UNLOCK_WAKE_DELAY))
        self.assertEqual(sleeps[3], mock.call(pb.TOUCH_SETTLE_DELAY))
        swipe_delay = pb.TOUCH_SWIPE_DURATION_MS / 1000.0 / pb.TOUCH_SWIPE_STEPS
        for sleep_call in sleeps[4:4 + pb.TOUCH_SWIPE_STEPS]:
            self.assertAlmostEqual(sleep_call.args[0], swipe_delay)
        cursor = 4 + pb.TOUCH_SWIPE_STEPS
        self.assertEqual(sleeps[cursor], mock.call(pb.PATTERN_BOUNCER_DELAY))
        self.assertEqual(sleeps[cursor + 1], mock.call(pb.PATTERN_DOWN_DELAY))
        cursor += 2
        segment_delay = (
            pb.PATTERN_SEGMENT_DURATION_MS / 1000.0 / pb.PATTERN_SEGMENT_STEPS
        )
        for _ in segments:
            for _ in range(pb.PATTERN_SEGMENT_STEPS):
                self.assertAlmostEqual(sleeps[cursor].args[0], segment_delay)
                cursor += 1
            self.assertEqual(sleeps[cursor], mock.call(pb.PATTERN_DOT_HOLD_DELAY))
            cursor += 1
        self.assertEqual(sleeps[cursor], mock.call(pb.PATTERN_POST_UP_DELAY))
        self.assertEqual(cursor + 1, len(sleeps))

    def test_draw_pattern_lifts_finger_and_cleans_up_after_mid_pattern_failure(self):
        grid_bounds = (0.0, 0.0, 1.0, 1.0)
        _, _, segments, _, _ = pb.prepare_pattern_drag("1235", grid_bounds)
        failed_move = segments[1][1][0]
        prev_x, prev_y = segments[1][0][2], segments[1][0][3]
        ctrl = RecordingCtrl(
            fail_when=lambda call: (
                call[0] == pb.ACCESSORY_SEND_HID_EVENT
                and call[1] == pb.HID_ID_TOUCHSCREEN
                and call[3] == failed_move
            )
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.draw_pattern("1235", grid_bounds)

        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        failed_index = sends.index(failed_move)
        self.assertEqual(
            sends[failed_index + 1],
            pb.build_touch_report(False, prev_x, prev_y),
        )
        self.assertEqual(
            ctrl.calls[-4:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )

    def test_draw_pattern_lifts_finger_if_down_send_fails(self):
        grid_bounds = (0.0, 0.0, 1.0, 1.0)
        start, down, _, _, _ = pb.prepare_pattern_drag("1235", grid_bounds)
        ctrl = RecordingCtrl(
            fail_when=lambda call: (
                call[0] == pb.ACCESSORY_SEND_HID_EVENT
                and call[1] == pb.HID_ID_TOUCHSCREEN
                and call[3] == down
            )
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.draw_pattern("1235", grid_bounds)

        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        self.assertEqual(
            sends[-3:],
            [
                pb.build_touch_report(False, *start),
                bytes(7),
                bytes(1),
            ],
        )
        self.assertEqual(
            ctrl.calls[-4:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )

    def test_draw_pattern_accepts_bouncer_delay_override(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.draw_pattern(
                "1235",
                (0.0, 0.0, 1.0, 1.0),
                bouncer_delay=1.8,
            )

        self.assertIn(mock.call(1.8), sleep.call_args_list)

    def test_draw_pattern_validates_arguments_before_registering_hids(self):
        for pattern, grid_bounds in (
            ("123", (0.0, 0.41, 1.0, 0.86)),
            ("1234", (0.7, 0.2, 0.1, 0.8)),
        ):
            with self.subTest(pattern=pattern, grid_bounds=grid_bounds):
                ctrl = RecordingCtrl()
                bridge = make_bridge(ctrl)
                with self.assertRaises(ValueError):
                    bridge.draw_pattern(pattern, grid_bounds)
                self.assertEqual(ctrl.calls, [])
        for delay in (-0.1, float("nan"), float("inf")):
            with self.subTest(delay=delay):
                ctrl = RecordingCtrl()
                bridge = make_bridge(ctrl)
                with self.assertRaises(ValueError):
                    bridge.draw_pattern(
                        "1235",
                        (0.0, 0.0, 1.0, 1.0),
                        bouncer_delay=delay,
                    )
                self.assertEqual(ctrl.calls, [])


class UnlockTests(unittest.TestCase):
    def _registration_calls(self):
        calls = []
        for hid_id, desc in (
            (pb.HID_ID_KEYBOARD, pb.KEYBOARD_REPORT_DESC),
            (pb.HID_ID_TOUCHSCREEN, pb.TOUCHSCREEN_REPORT_DESC),
            (pb.HID_ID_SYSTEM_CONTROL, pb.SYSTEM_REPORT_DESC),
        ):
            calls.extend([
                (pb.ACCESSORY_UNREGISTER_HID, hid_id, 0, b""),
                (pb.ACCESSORY_REGISTER_HID, hid_id, len(desc), b""),
                (pb.ACCESSORY_SET_HID_REPORT_DESC, hid_id, 0, desc),
            ])
        return calls

    def test_unlock_full_sequence_order_and_cleanup(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)
        credential = "Ab1!@_{}~"

        with mock.patch.object(pb.time, "sleep") as sleep:
            bridge.unlock(credential)

        points = pb.interpolate_line(
            *pb.UNLOCK_SWIPE_BOUNDS,
            steps=pb.TOUCH_SWIPE_STEPS,
            duration_ms=pb.TOUCH_SWIPE_DURATION_MS,
        )
        expected_calls = self._registration_calls()
        expected_calls.extend([
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x01"),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, b"\x00"),
            (
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_TOUCHSCREEN,
                0,
                pb.build_touch_report(True, *points[0][:2]),
            ),
        ])
        for x, y, _ in points[1:]:
            expected_calls.append((
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_TOUCHSCREEN,
                0,
                pb.build_touch_report(True, x, y),
            ))
        expected_calls.append((
            pb.ACCESSORY_SEND_HID_EVENT,
            pb.HID_ID_TOUCHSCREEN,
            0,
            pb.build_touch_report(False, *points[-1][:2]),
        ))
        for ch in credential:
            usage, mod = pb.lookup_text_char(ch)
            expected_calls.append((
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_KEYBOARD,
                0,
                bytes([mod, 0, usage, 0, 0, 0, 0, 0]),
            ))
            expected_calls.append((
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_KEYBOARD,
                0,
                bytes(8),
            ))
        expected_calls.extend([
            (
                pb.ACCESSORY_SEND_HID_EVENT,
                pb.HID_ID_KEYBOARD,
                0,
                bytes([0, 0, pb.KEY_MAP["enter"], 0, 0, 0, 0, 0]),
            ),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
            (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
            (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
        ])
        self.assertEqual(ctrl.calls, expected_calls)

        sleeps = sleep.call_args_list
        self.assertEqual(sleeps[0], mock.call(pb.HID_STARTUP_DELAY))
        self.assertEqual(sleeps[1], mock.call(pb.WAKE_PRESS_DELAY))
        self.assertEqual(sleeps[2], mock.call(pb.UNLOCK_WAKE_DELAY))
        self.assertEqual(sleeps[3], mock.call(pb.TOUCH_SETTLE_DELAY))
        move_delay = pb.TOUCH_SWIPE_DURATION_MS / 1000.0 / pb.TOUCH_SWIPE_STEPS
        for sleep_call in sleeps[4:16]:
            self.assertAlmostEqual(sleep_call.args[0], move_delay)
        self.assertEqual(sleeps[16], mock.call(pb.UNLOCK_BOUNCER_DELAY))
        char_sleeps = sleeps[17:35]
        self.assertEqual(len(char_sleeps), len(credential) * 2)
        for i in range(0, len(char_sleeps), 2):
            self.assertEqual(char_sleeps[i], mock.call(pb.KEY_PRESS_DELAY))
            self.assertEqual(char_sleeps[i + 1], mock.call(pb.TEXT_KEY_DELAY))
        self.assertEqual(sleeps[35], mock.call(pb.UNLOCK_TYPE_SETTLE_DELAY))
        self.assertEqual(sleeps[36], mock.call(pb.KEY_PRESS_DELAY))

    def test_unlock_no_enter_skips_enter_key(self):
        ctrl = RecordingCtrl()
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            bridge.unlock("12", enter=False)

        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        self.assertNotIn(
            bytes([0, 0, pb.KEY_MAP["enter"], 0, 0, 0, 0, 0]),
            sends,
        )
        self.assertEqual(
            ctrl.calls[-6:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )

    def test_unlock_rejects_empty_or_unsupported_credential_before_hid_registration(self):
        for credential in ("", "oké"):
            with self.subTest(credential=credential):
                ctrl = RecordingCtrl()
                bridge = make_bridge(ctrl)
                with self.assertRaises(ValueError):
                    bridge.unlock(credential)
                self.assertEqual(ctrl.calls, [])
        for delay in (-0.1, float("nan"), float("inf")):
            with self.subTest(delay=delay):
                ctrl = RecordingCtrl()
                bridge = make_bridge(ctrl)
                with self.assertRaises(ValueError):
                    bridge.unlock("1234", bouncer_delay=delay)
                self.assertEqual(ctrl.calls, [])

    def test_unlock_cleans_up_all_hids_if_typing_fails(self):
        failed_press = bytes([0, 0, pb.KEY_MAP["b"], 0, 0, 0, 0, 0])
        ctrl = RecordingCtrl(
            fail_when=lambda call: (
                call[0] == pb.ACCESSORY_SEND_HID_EVENT
                and call[1] == pb.HID_ID_KEYBOARD
                and call[3] == failed_press
            )
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.unlock("Ab")

        self.assertEqual(
            ctrl.calls[-6:],
            [
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_KEYBOARD, 0, bytes(8)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_KEYBOARD, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_TOUCHSCREEN, 0, bytes(7)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_TOUCHSCREEN, 0, b""),
                (pb.ACCESSORY_SEND_HID_EVENT, pb.HID_ID_SYSTEM_CONTROL, 0, bytes(1)),
                (pb.ACCESSORY_UNREGISTER_HID, pb.HID_ID_SYSTEM_CONTROL, 0, b""),
            ],
        )

    def test_unlock_explicitly_lifts_touch_if_swipe_fails(self):
        points = pb.interpolate_line(
            *pb.UNLOCK_SWIPE_BOUNDS,
            steps=pb.TOUCH_SWIPE_STEPS,
            duration_ms=pb.TOUCH_SWIPE_DURATION_MS,
        )
        failed_move = pb.build_touch_report(True, *points[2][:2])
        ctrl = RecordingCtrl(
            fail_when=lambda call: (
                call[0] == pb.ACCESSORY_SEND_HID_EVENT
                and call[1] == pb.HID_ID_TOUCHSCREEN
                and call[3] == failed_move
            )
        )
        bridge = make_bridge(ctrl)

        with mock.patch.object(pb.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                bridge.unlock("1234")

        sends = [
            call[3] for call in ctrl.calls if call[0] == pb.ACCESSORY_SEND_HID_EVENT
        ]
        self.assertIn(pb.build_touch_report(False, *points[1][:2]), sends)
        unregisters = [
            call[:2] for call in ctrl.calls if call[0] == pb.ACCESSORY_UNREGISTER_HID
        ]
        for hid_id in (
            pb.HID_ID_KEYBOARD,
            pb.HID_ID_TOUCHSCREEN,
            pb.HID_ID_SYSTEM_CONTROL,
        ):
            self.assertGreaterEqual(unregisters.count((pb.ACCESSORY_UNREGISTER_HID, hid_id)), 2)


class MtpProbeTests(unittest.TestCase):
    def test_probe_claims_opens_gets_storage_and_cleans_up(self):
        bridge = make_mtp_bridge()
        storage_data = struct.pack("<II", 1, 0x10001)
        bridge.mtp_cmd = mock.Mock(
            side_effect=[
                (0x2001, b""),
                (0x2001, storage_data),
                (0x2001, b""),
            ]
        )

        storages = bridge.probe_mtp_storage()

        self.assertEqual(storages, [0x10001])
        self.assertEqual(
            bridge.mtp_cmd.call_args_list,
            [
                mock.call(0x1002, (1,), timeout_ms=pb.MTP_PROBE_TIMEOUT_MS),
                mock.call(0x1004, timeout_ms=pb.MTP_PROBE_TIMEOUT_MS),
                mock.call(0x1003, timeout_ms=pb.MTP_PROBE_TIMEOUT_MS),
            ],
        )
        self.assertEqual(bridge.lib.claims, [(0x1234, 0)])
        self.assertEqual(bridge.lib.releases, [(0x1234, 0)])
        self.assertFalse(bridge.claimed)

    def test_probe_accepts_already_open_session_and_closes_it(self):
        bridge = make_mtp_bridge()
        bridge.mtp_cmd = mock.Mock(
            side_effect=[
                (0x201E, b""),
                (0x2001, struct.pack("<II", 1, 0x20002)),
                (0x2001, b""),
            ]
        )

        self.assertEqual(bridge.probe_mtp_storage(), [0x20002])
        self.assertIn(
            mock.call(0x1002, (1,), timeout_ms=pb.MTP_PROBE_TIMEOUT_MS),
            bridge.mtp_cmd.call_args_list,
        )
        self.assertEqual(bridge.mtp_cmd.call_args_list[-1][0][0], 0x1003)
        self.assertFalse(bridge.claimed)

    def test_probe_timeout_or_open_session_error_returns_none_without_closing_session(self):
        for side_effect in (
            pb.MtpTransportError("MTP bulk_out failed: -7", -7),
            [(0x2002, b"")],
        ):
            with self.subTest(side_effect=side_effect):
                bridge = make_mtp_bridge()
                bridge.mtp_cmd = mock.Mock(side_effect=side_effect)

                self.assertIsNone(bridge.probe_mtp_storage())
                self.assertNotIn(
                    0x1003,
                    [call.args[0] for call in bridge.mtp_cmd.call_args_list],
                )
                self.assertEqual(bridge.lib.releases, [(0x1234, 0)])
                self.assertFalse(bridge.claimed)

    def test_probe_storage_ids_error_still_closes_opened_session(self):
        bridge = make_mtp_bridge()
        bridge.mtp_cmd = mock.Mock(
            side_effect=[(0x2001, b""), (0x2008, b""), (0x2001, b"")]
        )

        self.assertIsNone(bridge.probe_mtp_storage())
        self.assertEqual(
            [call.args[0] for call in bridge.mtp_cmd.call_args_list],
            [0x1002, 0x1004, 0x1003],
        )
        self.assertEqual(bridge.lib.releases, [(0x1234, 0)])
        self.assertFalse(bridge.claimed)

    def test_strict_probe_raises_transport_error_and_cleans_up(self):
        bridge = make_mtp_bridge()
        bridge.mtp_cmd = mock.Mock(
            side_effect=pb.MtpTransportError("MTP bulk_out failed: -4", -4)
        )

        with self.assertRaises(pb.MtpTransportError) as ctx:
            bridge._probe_mtp_storage_strict()

        self.assertEqual(ctx.exception.code, -4)
        self.assertEqual(bridge.lib.releases, [(0x1234, 0)])
        self.assertFalse(bridge.claimed)
        self.assertIsNone(bridge.probe_mtp_storage())
        self.assertEqual(bridge.lib.releases, [(0x1234, 0), (0x1234, 0)])

    def test_probe_returns_none_without_endpoints_and_on_claim_failure(self):
        bridge = make_mtp_bridge()
        bridge.ep_in = None
        bridge.mtp_cmd = mock.Mock()
        self.assertIsNone(bridge.probe_mtp_storage())
        self.assertEqual(bridge.lib.claims, [])
        bridge.mtp_cmd.assert_not_called()

        lib = FakeUsbLib(claim_result=-6)
        bridge = make_mtp_bridge(lib=lib)
        bridge.mtp_cmd = mock.Mock()
        self.assertIsNone(bridge.probe_mtp_storage())
        self.assertEqual(lib.claims, [(0x1234, 0)])
        self.assertEqual(lib.releases, [])
        bridge.mtp_cmd.assert_not_called()
        self.assertFalse(bridge.claimed)

    def test_probe_drains_stale_packets_before_open_session(self):
        bridge = make_mtp_bridge()
        events = []
        storage_data = struct.pack("<II", 1, 0x10001)

        def drain():
            events.append("drain")

        def fake_cmd(code, params=(), timeout_ms=None):
            events.append(("cmd", code))
            if code == 0x1004:
                return 0x2001, storage_data
            return 0x2001, b""

        bridge._drain_mtp_stale_packets = drain
        bridge.mtp_cmd = fake_cmd

        self.assertEqual(bridge.probe_mtp_storage(), [0x10001])
        self.assertEqual(
            events,
            ["drain", ("cmd", 0x1002), ("cmd", 0x1004), ("cmd", 0x1003)],
        )

    def test_drain_stale_packets_reads_until_timeout_and_reports_errors(self):
        lib = FakeUsbLib(bulk_results=[0, 0, pb.LIBUSB_ERROR_TIMEOUT])
        bridge = make_mtp_bridge(lib=lib)

        self.assertEqual(bridge._drain_mtp_stale_packets(timeout_ms=15), 2)
        self.assertEqual(
            lib.bulk_calls,
            [
                (0x1234, 0x81, 15, 0),
                (0x1234, 0x81, 15, 0),
                (0x1234, 0x81, 15, pb.LIBUSB_ERROR_TIMEOUT),
            ],
        )

        lib = FakeUsbLib(bulk_results=[-4])
        bridge = make_mtp_bridge(lib=lib)
        with self.assertRaises(pb.MtpTransportError) as ctx:
            bridge._drain_mtp_stale_packets()
        self.assertEqual(ctx.exception.code, -4)

    def test_mtp_cmd_skips_stale_transaction_packets(self):
        bridge = make_mtp_bridge()
        bridge.txid = 5
        bridge._bulk_out = mock.Mock()
        storage_data = struct.pack("<II", 1, 0x10001)
        bridge._bulk_read_packet = mock.Mock(
            side_effect=[
                (3, 0x2001, 4, b""),  # stale response from a timed-out call
                (2, 0x1004, 5, storage_data),
                (3, 0x2001, 5, b""),
            ]
        )

        rc, data = bridge.mtp_cmd(0x1004)

        self.assertEqual(rc, 0x2001)
        self.assertEqual(data, storage_data)
        self.assertEqual(bridge.txid, 6)
        bridge._bulk_out.assert_called_once()
        self.assertEqual(bridge._bulk_read_packet.call_count, 3)

    def test_mtp_cmd_rejects_unmatched_transaction_stream(self):
        bridge = make_mtp_bridge()
        bridge.txid = 7
        bridge._bulk_out = mock.Mock()
        bridge._bulk_read_packet = mock.Mock(
            return_value=(3, 0x2001, 6, b"")
        )

        with self.assertRaisesRegex(RuntimeError, "transaction id"):
            bridge.mtp_cmd(0x1004)
        self.assertEqual(
            bridge._bulk_read_packet.call_count, pb.MTP_STALE_PACKET_LIMIT + 1
        )


class MtpReconnectTests(unittest.TestCase):
    def test_find_android_mtp_candidates_filters_vids_duplicates_and_non_mtp(self):
        lib = FakeUsbLib()
        bridge = make_mtp_bridge(lib=lib)
        bridge.lib = lib
        mtp_device = mock.Mock(ep_in=0x81, ep_out=0x01)
        non_mtp = mock.Mock(ep_in=None, ep_out=None)

        def fake_phone_bridge(_lib, vid, pid):
            if (vid, pid) == (0x0E8D, 0x2008):
                return mtp_device
            if (vid, pid) == (0x18D1, 0x4EE2):
                return non_mtp
            raise RuntimeError("open failed")

        with mock.patch.object(pb, "list_usb_devices", return_value=[
            (0x0E8D, 0x2008, 0),
            (0x0E8D, 0x2008, 0),
            (0x18D1, 0x4EE2, 0),
            (0x04E8, 0x6860, 0),
            (0x1234, 0x5678, 0),
        ]) as list_devices, \
             mock.patch.object(pb, "PhoneBridge", side_effect=fake_phone_bridge) as cls:
            candidates = bridge._find_android_mtp_candidates()

        self.assertEqual(candidates, [(0x0E8D, 0x2008)])
        list_devices.assert_called_once_with(lib)
        self.assertEqual(
            cls.call_args_list,
            [
                mock.call(lib, 0x0E8D, 0x2008),
                mock.call(lib, 0x18D1, 0x4EE2),
                mock.call(lib, 0x04E8, 0x6860),
            ],
        )
        mtp_device.close.assert_called_once_with()
        non_mtp.close.assert_called_once_with()

    def test_attempt_reconnect_reopens_same_vid_pid_first(self):
        bridge = make_mtp_bridge(pinned=True)
        opened = []

        def fake_open(vid, pid):
            opened.append((vid, pid))
            bridge._handle_open = True

        with mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(bridge, "_find_android_mtp_candidates") as scan:
            ok, err, ambiguous = bridge._attempt_reconnect()

        self.assertEqual((ok, err, ambiguous), (True, None, False))
        self.assertEqual(opened, [(0x0E8D, 0x2008)])
        self.assertEqual(bridge.lib.closed, [0x1234])
        self.assertEqual(bridge.lib.exited, ["fake-ctx"])
        scan.assert_not_called()

    def test_attempt_reconnect_uses_unique_android_mtp_candidate_when_pid_changes(self):
        bridge = make_mtp_bridge(pinned=False)
        opened = []

        def fake_open(vid, pid):
            opened.append((vid, pid))
            if (vid, pid) == (0x0E8D, 0x2008):
                raise RuntimeError("Could not open USB device")
            bridge.vid, bridge.pid = vid, pid
            bridge._handle_open = True

        with mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(
                 bridge,
                 "_find_android_mtp_candidates",
                 return_value=[(0x18D1, 0x4EE2)],
             ) as scan:
            ok, err, ambiguous = bridge._attempt_reconnect()

        self.assertEqual((ok, err, ambiguous), (True, None, False))
        self.assertEqual(opened, [(0x0E8D, 0x2008), (0x18D1, 0x4EE2)])
        self.assertEqual((bridge.vid, bridge.pid), (0x18D1, 0x4EE2))
        scan.assert_called_once_with()

    def test_attempt_reconnect_refuses_multiple_android_mtp_candidates(self):
        bridge = make_mtp_bridge(pinned=False)
        with mock.patch.object(
            bridge,
            "_open_device",
            side_effect=RuntimeError("Could not open USB device"),
        ) as open_mock, \
             mock.patch.object(
                 bridge,
                 "_find_android_mtp_candidates",
                 return_value=[(0x18D1, 0x4EE2), (0x04E8, 0x6860)],
             ):
            ok, err, ambiguous = bridge._attempt_reconnect()

        self.assertFalse(ok)
        self.assertTrue(ambiguous)
        self.assertIn("multiple Android devices", err)
        self.assertIn("18d1:4ee2", err)
        self.assertIn("04e8:6860", err)
        open_mock.assert_called_once_with(0x0E8D, 0x2008)


class MtpWaitTests(unittest.TestCase):
    def test_wait_for_unlock_times_out_unconfirmed_without_reconnecting(self):
        bridge = make_mtp_bridge()
        clock = FakeClock()
        with mock.patch.object(
            bridge, "_probe_mtp_storage_strict", return_value=None
        ) as probe, \
             mock.patch.object(bridge, "_attempt_reconnect") as reconnect, \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(1.0)

        self.assertEqual(status, "timeout")
        self.assertEqual(bridge.last_wait_status, "timeout")
        self.assertIsNone(bridge.last_wait_storages)
        self.assertEqual(probe.call_count, 3)
        reconnect.assert_not_called()
        self.assertEqual(clock.sleeps, [0.5, 0.5])
        msg = bridge.last_wait_message
        self.assertIn("Unlock unconfirmed", msg)
        for phrase in ("credential", "locked", "Charging only", "blocked"):
            self.assertIn(phrase, msg)

    def test_wait_for_unlock_confirms_after_storage_appears_on_nth_poll(self):
        bridge = make_mtp_bridge()
        clock = FakeClock()
        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=[None, None, [0x10001, 0x10002]],
        ) as probe, \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(2.0)

        self.assertEqual(status, "confirmed")
        self.assertEqual(bridge.last_wait_status, "confirmed")
        self.assertEqual(bridge.last_wait_storages, [0x10001, 0x10002])
        self.assertEqual(probe.call_count, 3)
        self.assertEqual(clock.sleeps, [0.5, 0.5])
        self.assertIn("Unlock confirmed", bridge.last_wait_message)
        self.assertIn("2 storage", bridge.last_wait_message)

    def test_wait_for_unlock_treats_libusb_timeout_as_unconfirmed_not_error(self):
        bridge = make_mtp_bridge()
        clock = FakeClock()
        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=pb.MtpTransportError("MTP bulk_out failed: -7", -7),
        ) as probe, \
             mock.patch.object(bridge, "_attempt_reconnect") as reconnect, \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(0.5)

        self.assertEqual(status, "timeout")
        self.assertEqual(probe.call_count, 2)
        reconnect.assert_not_called()
        self.assertEqual(clock.sleeps, [0.5])

    def test_wait_for_unlock_reconnects_on_usb_error_and_confirms(self):
        bridge = make_mtp_bridge()
        clock = FakeClock()
        opened = []

        def fake_open(vid, pid):
            opened.append((vid, pid))
            bridge._handle_open = True

        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=[
                pb.MtpTransportError("MTP bulk_out failed: -4", -4),
                [0x10001],
            ],
        ) as probe, \
             mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(bridge, "_find_android_mtp_candidates") as scan, \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(1.0)

        self.assertEqual(status, "confirmed")
        self.assertEqual(opened, [(0x0E8D, 0x2008)])
        self.assertEqual(probe.call_count, 2)
        scan.assert_not_called()
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(bridge.last_wait_storages, [0x10001])

    def test_wait_for_unlock_reconnect_after_pid_change_confirms(self):
        bridge = make_mtp_bridge(pinned=False)
        clock = FakeClock()
        opened = []

        def fake_open(vid, pid):
            opened.append((vid, pid))
            if (vid, pid) == (0x0E8D, 0x2008):
                raise RuntimeError("Could not open USB device")
            bridge.vid, bridge.pid = vid, pid
            bridge._handle_open = True

        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=[
                pb.MtpTransportError("MTP bulk_in header failed: -4", -4),
                [0x10001],
            ],
        ), \
             mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(
                 bridge,
                 "_find_android_mtp_candidates",
                 return_value=[(0x18D1, 0x4EE2)],
             ), \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(1.0)

        self.assertEqual(status, "confirmed")
        self.assertEqual(opened, [(0x0E8D, 0x2008), (0x18D1, 0x4EE2)])
        self.assertEqual((bridge.vid, bridge.pid), (0x18D1, 0x4EE2))
        self.assertEqual(clock.sleeps, [])

    def test_wait_for_unlock_reconnect_retry_probe_error_is_reported(self):
        bridge = make_mtp_bridge()
        clock = FakeClock()

        def fake_open(vid, pid):
            bridge._handle_open = True

        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=[
                pb.MtpTransportError("MTP bulk_out failed: -4", -4),
                RuntimeError("Unexpected MTP packet type 9, code 0x2001"),
            ],
        ) as probe, \
             mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(1.0)

        self.assertEqual(status, "error")
        self.assertEqual(bridge.last_wait_status, "error")
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(clock.sleeps, [])
        self.assertIn("MTP probe error", bridge.last_wait_message)
        self.assertIn("Unexpected MTP packet type", bridge.last_wait_message)

    def test_wait_for_unlock_ambiguous_reconnect_returns_error_immediately(self):
        bridge = make_mtp_bridge(pinned=False)
        clock = FakeClock()
        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=pb.MtpTransportError("MTP bulk_out failed: -4", -4),
        ) as probe, \
             mock.patch.object(
                 bridge,
                 "_open_device",
                 side_effect=RuntimeError("Could not open USB device"),
             ), \
             mock.patch.object(
                 bridge,
                 "_find_android_mtp_candidates",
                 return_value=[(0x18D1, 0x4EE2), (0x04E8, 0x6860)],
             ), \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(5.0)

        self.assertEqual(status, "error")
        self.assertEqual(bridge.last_wait_status, "error")
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertIn("unconfirmed", bridge.last_wait_message)
        self.assertIn("multiple Android devices", bridge.last_wait_message)

    def test_wait_for_unlock_pinned_device_failure_does_not_scan_and_returns_error(self):
        bridge = make_mtp_bridge(pinned=True)
        clock = FakeClock()
        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=pb.MtpTransportError("MTP bulk_out failed: -4", -4),
        ) as probe, \
             mock.patch.object(
                 bridge,
                 "_open_device",
                 side_effect=RuntimeError("Could not open USB device"),
             ) as open_mock, \
             mock.patch.object(bridge, "_find_android_mtp_candidates") as scan, \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(0.1)

        self.assertEqual(status, "error")
        self.assertEqual(probe.call_count, 1)
        self.assertGreaterEqual(open_mock.call_count, 1)
        scan.assert_not_called()
        self.assertIn("pinned device", bridge.last_wait_message)
        self.assertIn("USB/device error", bridge.last_wait_message)

    def test_wait_for_unlock_retries_until_reconnect_finds_device(self):
        bridge = make_mtp_bridge(pinned=True)
        clock = FakeClock()
        attempts = []

        def fake_open(vid, pid):
            attempts.append((vid, pid))
            if len(attempts) == 1:
                raise RuntimeError("still enumerating")
            bridge._handle_open = True

        with mock.patch.object(
            bridge,
            "_probe_mtp_storage_strict",
            side_effect=[
                pb.MtpTransportError("MTP bulk_out failed: -4", -4),
                [0x10001],
            ],
        ), \
             mock.patch.object(bridge, "_open_device", side_effect=fake_open), \
             mock.patch.object(pb.time, "monotonic", clock.monotonic), \
             mock.patch.object(pb.time, "sleep", clock.sleep):
            status = bridge.wait_for_unlock(2.0)

        self.assertEqual(status, "confirmed")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(clock.sleeps, [0.5])

    def test_wait_for_unlock_rejects_invalid_timeout_before_probing(self):
        for bad in (0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                bridge = make_mtp_bridge()
                with mock.patch.object(
                    bridge, "_probe_mtp_storage_strict"
                ) as probe:
                    with self.assertRaises(ValueError):
                        bridge.wait_for_unlock(bad)
                probe.assert_not_called()


class MtpScreenshotFolderTests(unittest.TestCase):
    def _make_folder_bridge(self):
        bridge = make_mtp_bridge()
        names = {
            10: "Pictures",
            11: "DCIM",
            12: "Download",
            20: "Screenshots",
            21: "Screenshot",
            22: "Camera",
            23: "screenshot",
            24: "Screenshots",
            30: "Screenshot_old.png",
            31: "Screenshot_20261224-181242.jpg",
            32: "not_a_screenshot.jpg",
            33: "Screenshot_dcim.jpg",
            34: "Screenshot_lowercase.jpg",
        }
        children = {
            0xFFFFFFFF: [10, 11, 12],
            10: [20, 21, 22, 23],
            11: [24],
            12: [32],
            20: [30],
            21: [31],
            22: [32],
            23: [34],
            24: [33],
        }
        calls = []

        def fake_mtp_cmd(code, params=(), timeout_ms=None):
            calls.append((code, params))
            if code == 0x1002:
                return 0x2001, b""
            if code == 0x1003:
                return 0x2001, b""
            if code == 0x1004:
                return 0x2001, struct.pack("<II", 1, 0x10001)
            if code == 0x1007:
                ids = children.get(params[2], [])
                return 0x2001, struct.pack("<I" + "I" * len(ids), len(ids), *ids)
            raise AssertionError(f"unexpected MTP command 0x{code:04x} {params}")

        bridge.mtp_cmd = mock.Mock(side_effect=fake_mtp_cmd)
        bridge._get_object_filename = mock.Mock(side_effect=lambda h: names.get(h, ""))
        return bridge, calls

    def test_open_mtp_screenshots_combines_singular_and_plural_folders(self):
        bridge, _ = self._make_folder_bridge()
        bridge._drain_mtp_stale_packets = mock.Mock()

        handles = bridge._open_mtp_screenshots()

        self.assertEqual(handles, [30, 31, 34, 33])
        bridge._drain_mtp_stale_packets.assert_called_once_with()
        for folder_handle in (20, 21, 23, 24):
            bridge.mtp_cmd.assert_any_call(0x1007, (0x10001, 0x0000, folder_handle))
        # The empty/legacy folder must not stop the scan before the active one.
        self.assertEqual(bridge.lib.claims, [(0x1234, 0)])

        bridge._close_mtp()
        self.assertEqual(bridge.lib.releases, [(0x1234, 0)])
        self.assertFalse(bridge.claimed)

    def test_open_mtp_screenshots_raises_when_no_matching_folder(self):
        bridge = make_mtp_bridge()
        names = {10: "Pictures", 11: "DCIM", 20: "Screenshots_backup"}

        def fake_mtp_cmd(code, params=(), timeout_ms=None):
            if code == 0x1002 or code == 0x1003:
                return 0x2001, b""
            if code == 0x1004:
                return 0x2001, struct.pack("<II", 1, 0x10001)
            if code == 0x1007:
                if params[2] == 0xFFFFFFFF:
                    ids = [10, 11]
                elif params[2] == 10:
                    ids = [20]
                else:
                    ids = []
                return 0x2001, struct.pack("<I" + "I" * len(ids), len(ids), *ids)
            raise AssertionError(f"unexpected MTP command 0x{code:04x}")

        bridge.mtp_cmd = mock.Mock(side_effect=fake_mtp_cmd)
        bridge._get_object_filename = mock.Mock(side_effect=lambda h: names.get(h, ""))

        with self.assertRaisesRegex(RuntimeError, "Screenshots/Screenshot"):
            bridge._open_mtp_screenshots()
        bridge._close_mtp()
        self.assertFalse(bridge.claimed)


class CliTests(unittest.TestCase):
    def _run_main(self, argv, bridge):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(pb, "find_libusb", return_value="fake-libusb") as find, \
             mock.patch.object(pb, "load_libusb", return_value="fake-lib") as load, \
             mock.patch.object(pb, "auto_detect_device", return_value=(0x1234, 0x5678)) as detect, \
             mock.patch.object(pb, "PhoneBridge", return_value=bridge) as bridge_cls, \
             mock.patch.object(pb.sys, "argv", argv):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                pb.main()
        self.last_stdout = stdout.getvalue()
        self.last_stderr = stderr.getvalue()
        return find, load, detect, bridge_cls

    def _run_main_error(self, argv):
        stderr = io.StringIO()
        with mock.patch.object(pb, "find_libusb") as find, \
             mock.patch.object(pb, "PhoneBridge") as bridge_cls, \
             mock.patch.object(pb.sys, "argv", argv), \
             redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                pb.main()
        self.last_error = stderr.getvalue()
        self.assertEqual(ctx.exception.code, 2)
        find.assert_not_called()
        bridge_cls.assert_not_called()

    def test_wake_command_sends_wake_and_closes(self):
        bridge = mock.Mock()
        find, load, detect, bridge_cls = self._run_main(["phone_bridge.py", "wake"], bridge)

        find.assert_called_once_with(None)
        load.assert_called_once_with("fake-libusb")
        detect.assert_called_once_with("fake-lib")
        bridge_cls.assert_called_once_with("fake-lib", 0x1234, 0x5678)
        bridge.send_wake.assert_called_once_with()
        bridge.close.assert_called_once_with()

    def test_tap_command_sends_coordinates_and_closes(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "tap", "0.5", "0.25"], bridge)

        bridge.touch_tap.assert_called_once_with(0.5, 0.25)
        bridge.close.assert_called_once_with()

    def test_swipe_command_uses_default_duration(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "swipe", "0.5", "0.82", "0.5", "0.22"], bridge)

        bridge.touch_swipe.assert_called_once_with(0.5, 0.82, 0.5, 0.22, 280.0)
        bridge.close.assert_called_once_with()

    def test_tap_command_rejects_invalid_arguments(self):
        for argv in (
            ["phone_bridge.py", "tap", "0.5"],
            ["phone_bridge.py", "tap", "0.5", "abc"],
            ["phone_bridge.py", "tap", "0.5", "nan"],
            ["phone_bridge.py", "tap", "0.5", "inf"],
        ):
            with self.subTest(argv=argv):
                self._run_main_error(argv)

    def test_swipe_command_rejects_invalid_arguments(self):
        for argv in (
            ["phone_bridge.py", "swipe", "0.5", "0.82", "0.5"],
            ["phone_bridge.py", "swipe", "0.5", "0.82", "0.5", "0.22", "1", "2"],
            ["phone_bridge.py", "swipe", "0.5", "0.82", "0.5", "0.22", "abc"],
            ["phone_bridge.py", "swipe", "0.5", "0.82", "0.5", "0.22", "-1"],
            ["phone_bridge.py", "swipe", "0.5", "0.82", "inf", "0.22"],
        ):
            with self.subTest(argv=argv):
                self._run_main_error(argv)

    def test_swipe_command_accepts_explicit_duration(self):
        bridge = mock.Mock()
        self._run_main(
            ["phone_bridge.py", "swipe", "0.5", "0.82", "0.5", "0.22", "320"],
            bridge,
        )

        bridge.touch_swipe.assert_called_once_with(0.5, 0.82, 0.5, 0.22, 320.0)
        bridge.close.assert_called_once_with()

    def test_unlock_command_uses_touch_sequence_by_default(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "unlock", "Ab1!@_"], bridge)

        bridge.unlock.assert_called_once_with("Ab1!@_", enter=True)
        bridge.send_keys.assert_not_called()
        bridge.close.assert_called_once_with()

    def test_unlock_command_supports_no_enter(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "unlock", "1234", "--no-enter"], bridge)

        bridge.unlock.assert_called_once_with("1234", enter=False)
        bridge.send_keys.assert_not_called()
        bridge.close.assert_called_once_with()

    def test_unlock_command_accepts_bouncer_delay_override(self):
        bridge = mock.Mock()
        self._run_main(
            ["phone_bridge.py", "unlock", "1234", "--bouncer-delay-ms", "1200"],
            bridge,
        )

        bridge.unlock.assert_called_once_with(
            "1234",
            enter=True,
            bouncer_delay=1.2,
        )
        bridge.close.assert_called_once_with()

    def test_unlock_command_legacy_sequence(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "unlock", "1234", "--legacy"], bridge)

        bridge.send_keys.assert_called_once_with(
            ["space", "sleep:0.8", "space", "sleep:0.8", "backspace*12", "text:1234", "enter"]
        )
        bridge.unlock.assert_not_called()
        bridge.close.assert_called_once_with()

    def test_unlock_command_legacy_no_enter(self):
        bridge = mock.Mock()
        self._run_main(
            ["phone_bridge.py", "unlock", "--legacy", "--no-enter", "1234"],
            bridge,
        )

        bridge.send_keys.assert_called_once_with(
            ["space", "sleep:0.8", "space", "sleep:0.8", "backspace*12", "text:1234"]
        )
        bridge.unlock.assert_not_called()
        bridge.close.assert_called_once_with()

    def test_unlock_command_rejects_invalid_arguments(self):
        for argv in (
            ["phone_bridge.py", "unlock"],
            ["phone_bridge.py", "unlock", "1234", "extra"],
            ["phone_bridge.py", "unlock", ""],
            ["phone_bridge.py", "unlock", "badé"],
        ):
            with self.subTest(argv=argv):
                self._run_main_error(argv)

    def test_unlock_wait_unlocks_then_polls_mtp(self):
        bridge = mock.Mock()
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        self._run_main(
            [
                "phone_bridge.py",
                "unlock",
                "1234",
                "--wait",
                "--wait-timeout",
                "2.5",
            ],
            bridge,
        )

        bridge.probe_mtp_storage.assert_not_called()
        bridge.unlock.assert_called_once_with("1234", enter=True)
        bridge.wait_for_unlock.assert_called_once_with(2.5)
        bridge.close.assert_called_once_with()
        self.assertIn("Unlock confirmed", self.last_stdout)
        self.assertEqual(self.last_stderr, "")

    def test_unlock_wait_does_not_skip_input_when_mtp_storage_visible(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = [0x10001]
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        self._run_main(["phone_bridge.py", "unlock", "1234", "--wait"], bridge)

        bridge.probe_mtp_storage.assert_not_called()
        bridge.unlock.assert_called_once_with("1234", enter=True)
        bridge.send_keys.assert_not_called()
        bridge.wait_for_unlock.assert_called_once_with(10.0)
        bridge.close.assert_called_once_with()
        self.assertNotIn("already unlocked", self.last_stdout)
        self.assertNotIn("1234", self.last_stdout)

    def test_unlock_wait_timeout_message_is_unconfirmed_not_error(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = None
        bridge.wait_for_unlock.return_value = "timeout"
        bridge.last_wait_message = (
            "Unlock unconfirmed: no MTP storage appeared within 10 s. "
            "Charging only mode can prevent MTP."
        )
        self._run_main(["phone_bridge.py", "unlock", "1234", "--wait"], bridge)

        bridge.wait_for_unlock.assert_called_once_with(10.0)
        bridge.close.assert_called_once_with()
        self.assertIn("Unlock unconfirmed", self.last_stdout)
        self.assertEqual(self.last_stderr, "")

    def test_unlock_wait_error_message_goes_to_stderr(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = None
        bridge.wait_for_unlock.return_value = "error"
        bridge.last_wait_message = "Unlock unconfirmed: USB/device error: gone"
        self._run_main(["phone_bridge.py", "unlock", "1234", "--wait"], bridge)

        bridge.close.assert_called_once_with()
        self.assertIn("USB/device error", self.last_stderr)
        self.assertNotIn("USB/device error", self.last_stdout)

    def test_legacy_unlock_wait_sends_keys_then_waits(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = None
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        self._run_main(
            ["phone_bridge.py", "unlock", "1234", "--legacy", "--wait"],
            bridge,
        )

        bridge.send_keys.assert_called_once_with(
            ["space", "sleep:0.8", "space", "sleep:0.8", "backspace*12", "text:1234", "enter"]
        )
        bridge.unlock.assert_not_called()
        bridge.wait_for_unlock.assert_called_once_with(10.0)
        bridge.close.assert_called_once_with()
        self.assertIn("Legacy unlock sequence sent.", self.last_stdout)
        self.assertIn("Unlock confirmed", self.last_stdout)

    def test_pattern_wait_draws_then_polls_mtp_without_echoing_pattern(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = [0x10001]
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        self._run_main(
            [
                "phone_bridge.py",
                "pattern",
                "1235789",
                "--grid",
                "0.10,0.456,0.90,0.83",
                "--wait",
            ],
            bridge,
        )

        bridge.probe_mtp_storage.assert_not_called()
        bridge.draw_pattern.assert_called_once_with(
            "1235789", (0.1, 0.456, 0.9, 0.83)
        )
        bridge.wait_for_unlock.assert_called_once_with(10.0)
        bridge.close.assert_called_once_with()
        self.assertEqual(self.last_stderr, "")
        self.assertNotIn("1235789", self.last_stdout)
        self.assertIn("Pattern sequence sent", self.last_stdout)
        self.assertIn("Unlock confirmed", self.last_stdout)

    def test_wait_command_passes_pinned_flag_with_explicit_vid_pid(self):
        bridge = mock.Mock()
        bridge.probe_mtp_storage.return_value = [0x10001]
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        find, load, detect, bridge_cls = self._run_main(
            [
                "phone_bridge.py",
                "--vid",
                "0x0E8D",
                "--pid",
                "0x2008",
                "unlock",
                "1234",
                "--wait",
            ],
            bridge,
        )

        detect.assert_not_called()
        bridge_cls.assert_called_once_with(
            "fake-lib", 0x0E8D, 0x2008, pinned=True
        )
        bridge.probe_mtp_storage.assert_not_called()
        bridge.unlock.assert_called_once_with("1234", enter=True)
        bridge.wait_for_unlock.assert_called_once_with(10.0)
        bridge.close.assert_called_once_with()

    def test_wait_timeout_rejected_before_device_open(self):
        for argv in (
            ["phone_bridge.py", "unlock", "1234", "--wait", "--wait-timeout", "0"],
            ["phone_bridge.py", "unlock", "1234", "--wait", "--wait-timeout=-1"],
            [
                "phone_bridge.py",
                "pattern",
                "1235789",
                "--grid",
                "0,0.41,1,0.86",
                "--wait",
                "--wait-timeout",
                "nan",
            ],
            ["phone_bridge.py", "wake", "--wait-timeout", "inf"],
        ):
            with self.subTest(argv=argv):
                self._run_main_error(argv)

    def test_pattern_command_uses_default_grid_and_warns_uncalibrated(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "pattern", "1235789"], bridge)

        bridge.draw_pattern.assert_called_once_with(
            "1235789", pb.DEFAULT_PATTERN_GRID_BOUNDS
        )
        bridge.send_keys.assert_not_called()
        bridge.close.assert_called_once_with()
        self.assertIn("WARNING", self.last_stderr)
        self.assertIn("uncalibrated", self.last_stderr)
        self.assertIn("0,0.41,1,0.86", self.last_stderr)
        self.assertNotIn("1235789", self.last_stdout)

    def test_pattern_command_accepts_explicit_grid_without_warning(self):
        bridge = mock.Mock()
        self._run_main(
            [
                "phone_bridge.py",
                "pattern",
                "1235789",
                "--grid",
                "0.1, 0.2, 0.7, 0.8",
            ],
            bridge,
        )

        bridge.draw_pattern.assert_called_once_with("1235789", (0.1, 0.2, 0.7, 0.8))
        bridge.close.assert_called_once_with()
        self.assertEqual(self.last_stderr, "")
        self.assertNotIn("1235789", self.last_stdout)

    def test_pattern_command_accepts_bouncer_delay_override(self):
        bridge = mock.Mock()
        self._run_main(
            [
                "phone_bridge.py",
                "pattern",
                "1235789",
                "--grid",
                "0,0.41,1,0.86",
                "--bouncer-delay-ms",
                "1800",
            ],
            bridge,
        )

        bridge.draw_pattern.assert_called_once_with(
            "1235789",
            (0.0, 0.41, 1.0, 0.86),
            bouncer_delay=1.8,
        )
        bridge.close.assert_called_once_with()
        self.assertEqual(self.last_stderr, "")

    def test_pattern_command_accepts_grid_profile_without_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(
                '{"grid": [0.05, 0.42, 0.95, 0.84]}',
                encoding="utf-8",
            )
            bridge = mock.Mock()
            self._run_main(
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid-profile",
                    str(profile),
                ],
                bridge,
            )

        bridge.draw_pattern.assert_called_once_with(
            "1235789", (0.05, 0.42, 0.95, 0.84)
        )
        bridge.close.assert_called_once_with()
        self.assertEqual(self.last_stderr, "")

    def test_pattern_command_rejects_invalid_arguments_before_device_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            malformed = root / "malformed.json"
            malformed.write_text("{not json", encoding="utf-8")
            wrong_shape = root / "wrong.json"
            wrong_shape.write_text(
                '{"bounds": [0, 0.41, 1, 0.86]}',
                encoding="utf-8",
            )
            missing = root / "missing.json"
            for argv in (
                ["phone_bridge.py", "pattern"],
                ["phone_bridge.py", "pattern", "1235789", "extra"],
                ["phone_bridge.py", "pattern", "123"],
                ["phone_bridge.py", "pattern", "1234567891"],
                ["phone_bridge.py", "pattern", "12341"],
                ["phone_bridge.py", "pattern", "1230"],
                ["phone_bridge.py", "pattern", "1235789", "--grid", "0.1,0.2,0.7"],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid",
                    "0.7,0.2,0.1,0.8",
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid",
                    "nan,0.2,0.7,0.8",
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid",
                    "0.1,0.2,0.7,0.8",
                    "--grid-profile",
                    str(malformed),
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid-profile",
                    str(malformed),
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid-profile",
                    str(wrong_shape),
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--grid-profile",
                    str(missing),
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--bouncer-delay-ms",
                    "nan",
                ],
                [
                    "phone_bridge.py",
                    "pattern",
                    "1235789",
                    "--bouncer-delay-ms=-1",
                ],
            ):
                with self.subTest(argv=argv):
                    self._run_main_error(argv)


if __name__ == "__main__":
    unittest.main()
