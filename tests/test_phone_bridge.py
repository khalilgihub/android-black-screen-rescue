"""Unit tests for AOA HID session cleanup, System Wake, and touch primitives."""

import io
import sys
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


class CliTests(unittest.TestCase):
    def _run_main(self, argv, bridge):
        with mock.patch.object(pb, "find_libusb", return_value="fake-libusb") as find, \
             mock.patch.object(pb, "load_libusb", return_value="fake-lib") as load, \
             mock.patch.object(pb, "auto_detect_device", return_value=(0x1234, 0x5678)) as detect, \
             mock.patch.object(pb, "PhoneBridge", return_value=bridge) as bridge_cls, \
             mock.patch.object(pb.sys, "argv", argv):
            with redirect_stdout(io.StringIO()):
                pb.main()
        return find, load, detect, bridge_cls

    def _run_main_error(self, argv):
        with mock.patch.object(pb, "find_libusb") as find, \
             mock.patch.object(pb, "PhoneBridge") as bridge_cls, \
             mock.patch.object(pb.sys, "argv", argv), \
             redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                pb.main()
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

    def test_unlock_command_still_uses_legacy_sequence(self):
        bridge = mock.Mock()
        self._run_main(["phone_bridge.py", "unlock", "1234"], bridge)

        bridge.send_keys.assert_called_once_with(
            ["space", "sleep:0.8", "space", "sleep:0.8", "backspace*12", "text:1234", "enter"]
        )
        bridge.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
