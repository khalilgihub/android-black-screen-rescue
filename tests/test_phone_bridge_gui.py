"""Unit tests for the GUI backend and GUI CLI entry point."""

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gui_backend as gb
import phone_bridge as pb


class GuiServiceTests(unittest.TestCase):
    def _loaded_service(self):
        service = gb.GuiService(libusb_path="explicit-libusb", out_path="out.png")
        self.find = mock.patch.object(
            gb.pb, "find_libusb", return_value="resolved-libusb"
        ).start()
        self.load = mock.patch.object(
            gb.pb, "load_libusb", return_value="fake-lib"
        ).start()
        self.addCleanup(mock.patch.stopall)
        return service

    def _bridge_mock(self, vid=0x0E8D, pid=0x2008):
        bridge = mock.Mock()
        bridge.last_wait_message = ""
        self.bridge_cls = mock.patch.object(
            gb.pb, "PhoneBridge", return_value=bridge
        ).start()
        self.addCleanup(mock.patch.stopall)
        return bridge

    def test_refresh_devices_loads_libusb_once_and_returns_scan(self):
        service = self._loaded_service()
        devices = [(0x0E8D, 0x2008, 0), (0x1234, 0x5678, 0)]
        with mock.patch.object(
            gb.pb, "list_usb_devices", return_value=devices
        ) as list_devices:
            scan1 = service.refresh_devices()
            scan2 = service.refresh_devices()

        self.assertEqual(scan1.libusb_path, "resolved-libusb")
        self.assertEqual(scan1.devices, devices)
        self.assertEqual(scan2.devices, devices)
        self.find.assert_called_once_with("explicit-libusb")
        self.load.assert_called_once_with("resolved-libusb")
        self.assertEqual(list_devices.call_count, 2)

    def test_probe_mtp_auto_device_is_unpinned_and_closes(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        bridge.probe_mtp_storage.return_value = [0x10001]
        with mock.patch.object(
            gb.pb, "auto_detect_device", return_value=(0x0E8D, 0x2008)
        ) as detect:
            result = service.probe_mtp(None)

        detect.assert_called_once_with("fake-lib")
        self.bridge_cls.assert_called_once_with("fake-lib", 0x0E8D, 0x2008)
        bridge.probe_mtp_storage.assert_called_once_with()
        bridge.close.assert_called_once_with()
        self.assertTrue(result.exposed)
        self.assertEqual(result.storages, [0x10001])

    def test_probe_mtp_explicit_device_is_pinned_and_reports_unexposed(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        bridge.probe_mtp_storage.return_value = None
        with mock.patch.object(gb.pb, "auto_detect_device") as detect:
            result = service.probe_mtp((0x1234, 0x5678))

        detect.assert_not_called()
        self.bridge_cls.assert_called_once_with(
            "fake-lib", 0x1234, 0x5678, pinned=True
        )
        bridge.close.assert_called_once_with()
        self.assertFalse(result.exposed)
        self.assertEqual(result.vid, 0x1234)

    def test_unlock_touch_sequence_with_bouncer_and_wait(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        bridge.wait_for_unlock.return_value = "confirmed"
        bridge.last_wait_message = "Unlock confirmed: MTP storage is exposed (1 storage(s))."
        bridge.probe_mtp_storage.return_value = [0x10001]

        result = service.unlock(
            (0x0E8D, 0x2008),
            "Ab1!@_",
            enter=False,
            bouncer_delay=1.2,
            wait=True,
            wait_timeout=2.5,
        )

        # MTP is never pre-checked; unlock input is always sent once.
        bridge.probe_mtp_storage.assert_not_called()
        bridge.unlock.assert_called_once_with(
            "Ab1!@_", enter=False, bouncer_delay=1.2
        )
        bridge.wait_for_unlock.assert_called_once_with(2.5)
        bridge.close.assert_called_once_with()
        self.assertEqual(result.message, "Touch unlock sequence sent.")
        self.assertEqual(result.wait_status, "confirmed")
        self.assertIn("Unlock confirmed", result.wait_message)
        self.assertNotIn("Ab1!@_", result.message)

    def test_unlock_legacy_sequence_respects_enter(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        result = service.unlock(
            (0x0E8D, 0x2008), "1234", enter=False, legacy=True, wait=False
        )

        bridge.send_keys.assert_called_once_with(
            [
                "space",
                "sleep:0.8",
                "space",
                "sleep:0.8",
                "backspace*12",
                "text:1234",
            ]
        )
        bridge.unlock.assert_not_called()
        bridge.wait_for_unlock.assert_not_called()
        bridge.close.assert_called_once_with()
        self.assertEqual(result.wait_status, None)

        bridge.reset_mock()
        service.unlock((0x0E8D, 0x2008), "1234", enter=True, legacy=True)
        bridge.send_keys.assert_called_once_with(
            [
                "space",
                "sleep:0.8",
                "space",
                "sleep:0.8",
                "backspace*12",
                "text:1234",
                "enter",
            ]
        )

    def test_unlock_validation_fails_before_opening_bridge(self):
        service = self._loaded_service()
        self.bridge_cls = mock.patch.object(gb.pb, "PhoneBridge").start()
        self.addCleanup(mock.patch.stopall)
        with self.assertRaises(ValueError):
            service.unlock(None, "")
        with self.assertRaises(ValueError):
            service.unlock(None, "bad\u00e9")
        with self.assertRaises(ValueError):
            service.unlock(None, "1234", wait_timeout=0)
        with self.assertRaises(ValueError):
            service.unlock(None, "1234", wait_timeout=float("inf"))
        with self.assertRaises(ValueError):
            service.unlock(None, "1234", bouncer_delay=-0.1)
        self.bridge_cls.assert_not_called()

    def test_draw_pattern_runs_once_and_does_not_echo_pattern(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        bridge.wait_for_unlock.return_value = "timeout"
        bridge.last_wait_message = "Unlock unconfirmed: no MTP storage appeared"
        bounds = (0.10, 0.456, 0.90, 0.83)

        result = service.draw_pattern(
            (0x0E8D, 0x2008),
            "1235789",
            bounds,
            bouncer_delay=0.5,
            wait=True,
            wait_timeout=3.0,
        )

        bridge.draw_pattern.assert_called_once_with(
            "1235789", bounds, bouncer_delay=0.5
        )
        bridge.wait_for_unlock.assert_called_once_with(3.0)
        bridge.close.assert_called_once_with()
        self.assertEqual(
            result.message, "Pattern sequence sent (grid: 0.1,0.456,0.9,0.83)."
        )
        self.assertNotIn("1235789", result.message)
        self.assertEqual(result.wait_status, "timeout")

    def test_draw_pattern_validation_fails_before_opening_bridge(self):
        service = self._loaded_service()
        self.bridge_cls = mock.patch.object(gb.pb, "PhoneBridge").start()
        self.addCleanup(mock.patch.stopall)
        with self.assertRaises(ValueError):
            service.draw_pattern(None, "1233", (0.1, 0.2, 0.9, 0.8))
        with self.assertRaises(ValueError):
            service.draw_pattern(None, "12", (0.1, 0.2, 0.9, 0.8))
        with self.assertRaises(ValueError):
            service.draw_pattern(None, "1235789", (0.9, 0.2, 0.1, 0.8))
        with self.assertRaises(ValueError):
            service.draw_pattern(None, "1235789", (0.1, 0.2, 0.9, 0.8), wait_timeout=0)
        self.bridge_cls.assert_not_called()

    def test_snap_and_send_tokens(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()

        result = service.snap((0x0E8D, 0x2008))
        bridge.do_and_snap.assert_called_once_with([], "out.png")
        bridge.close.assert_called_once_with()
        self.assertEqual(result.image_path, "out.png")

        bridge.reset_mock()
        result = service.send_tokens(
            (0x0E8D, 0x2008), "meta+i sleep:1.2", snap=True
        )
        bridge.do_and_snap.assert_called_once_with(
            ["meta+i", "sleep:1.2"], "out.png"
        )
        bridge.send_keys.assert_not_called()
        bridge.close.assert_called_once_with()
        self.assertEqual(result.image_path, "out.png")

        bridge.reset_mock()
        result = service.send_tokens(
            (0x0E8D, 0x2008), ["text:secret", "enter"], snap=False
        )
        bridge.send_keys.assert_called_once_with(["text:secret", "enter"])
        bridge.do_and_snap.assert_not_called()
        bridge.close.assert_called_once_with()
        self.assertIn("text:***", result.message)
        self.assertNotIn("secret", result.message)

    def test_send_tokens_rejects_empty_without_bridge(self):
        service = self._loaded_service()
        self.bridge_cls = mock.patch.object(gb.pb, "PhoneBridge").start()
        self.addCleanup(mock.patch.stopall)
        with self.assertRaises(ValueError):
            service.send_tokens(None, "   ", snap=False)
        self.bridge_cls.assert_not_called()

        # Empty tokens with snap=True behaves like a plain snap.
        bridge = self._bridge_mock()
        result = service.send_tokens((0x0E8D, 0x2008), "", snap=True)
        bridge.do_and_snap.assert_called_once_with([], "out.png")
        bridge.close.assert_called_once_with()
        self.assertEqual(result.image_path, "out.png")

    def test_tap_swipe_validation_and_dispatch(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        service.tap((0x0E8D, 0x2008), "0.5", "0.25")
        bridge.touch_tap.assert_called_once_with(0.5, 0.25)
        service.swipe((0x0E8D, 0x2008), 0.5, 0.82, 0.5, 0.22, 280)
        bridge.touch_swipe.assert_called_once_with(0.5, 0.82, 0.5, 0.22, 280.0)
        self.assertEqual(bridge.close.call_count, 2)

        bridge.reset_mock()
        with self.assertRaises(ValueError):
            service.tap((0x0E8D, 0x2008), 1.5, 0.5)
        with self.assertRaises(ValueError):
            service.swipe((0x0E8D, 0x2008), 0.5, 0.5, 0.5, 0.5, -1)
        bridge.touch_tap.assert_not_called()
        bridge.touch_swipe.assert_not_called()

    def test_approve_rsa_runs_adb_then_sends_keys_and_logs_devices(self):
        service = self._loaded_service()
        bridge = self._bridge_mock()
        proc = mock.Mock(stdout="List of devices attached\ndevice123\tdevice\n", stderr="")
        with mock.patch.object(
            gb.subprocess, "run", return_value=proc
        ) as run, mock.patch.object(gb.time, "sleep") as sleep:
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = service.approve_rsa((0x0E8D, 0x2008))

        self.assertEqual(
            run.call_args_list,
            [
                mock.call(
                    ["adb", "start-server"],
                    check=False,
                    capture_output=True,
                    text=True,
                ),
                mock.call(
                    ["adb", "kill-server"],
                    check=False,
                    capture_output=True,
                    text=True,
                ),
                mock.call(
                    ["adb", "devices", "-l"],
                    check=False,
                    capture_output=True,
                    text=True,
                ),
            ],
        )
        self.assertEqual(
            [c.args[0] for c in sleep.call_args_list], [3.0, 0.5, 2.0]
        )
        bridge.send_keys.assert_called_once_with(
            ["tab", "up", "space", "down", "right", "enter"]
        )
        bridge.close.assert_called_once_with()
        self.assertIn("device123", buf.getvalue())
        self.assertIn("RSA", result.message)

    def test_approve_rsa_reports_missing_adb(self):
        service = self._loaded_service()
        self.bridge_cls = mock.patch.object(gb.pb, "PhoneBridge").start()
        self.addCleanup(mock.patch.stopall)
        with mock.patch.object(
            gb.subprocess, "run", side_effect=FileNotFoundError("adb")
        ), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "adb was not found"):
                service.approve_rsa(None)
        self.bridge_cls.assert_not_called()


class GuiHelperTests(unittest.TestCase):
    def test_format_device_label_and_tokens(self):
        label = gb.format_device_label(0x0E8D, 0x2008, 0x06)
        self.assertIn("0x0E8D:0x2008", label)
        self.assertIn("Android", label)
        self.assertIn("MTP class", label)
        self.assertEqual(
            gb.format_device_label(0x1234, 0x5678, 0), "0x1234:0x5678"
        )
        self.assertEqual(
            gb.format_tokens_for_log(["meta+i", "text:secret", "enter"]),
            "meta+i text:*** enter",
        )
        self.assertEqual(gb.split_tokens("  tab*2   enter "), ["tab*2", "enter"])
        self.assertEqual(gb.split_tokens(None), [])

    def test_parse_tap_and_swipe_fields(self):
        self.assertEqual(gb.parse_tap_fields("0.5", "0.25"), (0.5, 0.25))
        for args in (("", "0.5"), ("nan", "0.5"), ("1.1", "0.5"), ("0.5", "-0.1")):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    gb.parse_tap_fields(*args)

        self.assertEqual(
            gb.parse_swipe_fields("0.5", "0.82", "0.5", "0.22", "280"),
            (0.5, 0.82, 0.5, 0.22, 280.0),
        )
        for args in (
            ("0.5", "0.82", "0.5", "0.22", "-1"),
            ("0.5", "2", "0.5", "0.22", "280"),
            ("x", "0.5", "0.5", "0.22", "280"),
            ("0.5", "0.5", "0.5", "0.5", "inf"),
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    gb.parse_swipe_fields(*args)

    def test_parse_timing_and_grid_fields(self):
        self.assertIsNone(gb.parse_bouncer_delay_ms(""))
        self.assertIsNone(gb.parse_bouncer_delay_ms(None))
        self.assertEqual(gb.parse_bouncer_delay_ms("1500"), 1.5)
        for bad in ("-1", "abc", "inf"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    gb.parse_bouncer_delay_ms(bad)
        self.assertEqual(gb.parse_wait_timeout("10"), 10.0)
        for bad in ("0", "-1", "nan", "inf", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    gb.parse_wait_timeout(bad)
        self.assertEqual(
            gb.parse_grid_fields("0.10", "0.456", "0.90", "0.83"),
            (0.1, 0.456, 0.9, 0.83),
        )
        with self.assertRaises(ValueError):
            gb.parse_grid_fields("0.9", "0.2", "0.1", "0.8")

    def test_save_grid_profile_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "profile.json")
            saved = gb.save_grid_profile(path, (0.10, 0.456, 0.90, 0.83))
            self.assertEqual(saved, (0.1, 0.456, 0.9, 0.83))
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            self.assertEqual(payload["grid"], [0.1, 0.456, 0.9, 0.83])
            self.assertEqual(pb.load_grid_profile(path), (0.1, 0.456, 0.9, 0.83))

    def test_prepare_openable_image_renames_hidden_jpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            png_path = root / "shot.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            self.assertEqual(gb.prepare_openable_image(str(png_path), str(cache)), str(png_path))
            self.assertFalse(cache.exists())

            jpeg_path = root / "latest.png"
            jpeg_bytes = b"\xff\xd8\xff\xe0" + b"jpeg-data" * 10
            jpeg_path.write_bytes(jpeg_bytes)
            opened = gb.prepare_openable_image(str(jpeg_path), str(cache))
            self.assertTrue(opened.endswith(f"view_{gb.os.getpid()}.jpg"))
            self.assertEqual(Path(opened).read_bytes(), jpeg_bytes)
            self.assertEqual(jpeg_path.read_bytes(), jpeg_bytes)

            real_jpg = root / "photo.JPG"
            real_jpg.write_bytes(jpeg_bytes)
            self.assertEqual(
                gb.prepare_openable_image(str(real_jpg), str(cache)), str(real_jpg)
            )
            self.assertEqual(
                gb.prepare_openable_image(str(root / "missing.png"), str(cache)),
                str(root / "missing.png"),
            )

    def test_fit_dimensions_preserves_aspect_and_never_upscales(self):
        self.assertEqual(gb.fit_dimensions(1080, 2400, 400, 500), (225, 500))
        self.assertEqual(gb.fit_dimensions(4000, 1000, 400, 500), (400, 100))
        self.assertEqual(gb.fit_dimensions(100, 100, 400, 500), (100, 100))
        for args in ((0, 10, 100, 100), (10, 10, 0, 100)):
            with self.assertRaises(ValueError):
                gb.fit_dimensions(*args)


class GuiCliEntryTests(unittest.TestCase):
    def test_gui_command_launches_gui_without_loading_libusb(self):
        fake_gui = types.ModuleType("phone_bridge_gui")
        fake_gui.main = mock.Mock()
        with mock.patch.dict(sys.modules, {"phone_bridge_gui": fake_gui}), \
             mock.patch.object(
                 pb.sys,
                 "argv",
                 [
                     "phone_bridge.py",
                     "--libusb",
                     "custom/libusb",
                     "--out",
                     "custom.png",
                     "gui",
                 ],
             ), \
             mock.patch.object(pb, "find_libusb") as find:
            pb.main()

        find.assert_not_called()
        fake_gui.main.assert_called_once_with(
            libusb_path="custom/libusb", out_path="custom.png"
        )


if __name__ == "__main__":
    unittest.main()
