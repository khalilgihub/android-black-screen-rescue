"""Unit tests for AOA HID session cleanup and System Wake."""

import io
import sys
import unittest
from contextlib import redirect_stdout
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

    def test_wake_command_sends_wake_and_closes(self):
        bridge = mock.Mock()
        find, load, detect, bridge_cls = self._run_main(["phone_bridge.py", "wake"], bridge)

        find.assert_called_once_with(None)
        load.assert_called_once_with("fake-libusb")
        detect.assert_called_once_with("fake-lib")
        bridge_cls.assert_called_once_with("fake-lib", 0x1234, 0x5678)
        bridge.send_wake.assert_called_once_with()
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
