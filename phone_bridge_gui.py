#!/usr/bin/env python3
"""Tkinter desktop GUI for Android Black-Screen Rescue.

Run directly:
    python phone_bridge_gui.py
or through the CLI:
    python phone_bridge.py gui

The GUI uses only the Python standard library (tkinter). If Pillow is installed
it is used for fast screenshot previews; otherwise Tk's native image support is
used (with a Windows PowerShell/System.Drawing fallback for JPEG screenshots).
"""

import io
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stderr, redirect_stdout

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

import gui_backend as gb
import phone_bridge as pb


def _enable_windows_dpi_awareness():
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def _shorten_path(path, limit=64):
    path = str(path)
    if len(path) <= limit:
        return path
    return "..." + path[-(limit - 3) :]


def _transcode_with_powershell(src, dst):
    script = (
        "Add-Type -AssemblyName System.Drawing; "
        "$img=[System.Drawing.Image]::FromFile($env:PB_GUI_SRC); "
        "try { $img.Save($env:PB_GUI_DST, "
        "[System.Drawing.Imaging.ImageFormat]::Png) } "
        "finally { $img.Dispose() }"
    )
    env = os.environ.copy()
    env["PB_GUI_SRC"] = os.path.abspath(src)
    env["PB_GUI_DST"] = os.path.abspath(dst)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr or proc.stdout or "PowerShell image conversion failed").strip()
        )


def load_preview_photo(root, path, max_width, max_height):
    """Return (PhotoImage, size_text) for path, fitting max_width x max_height."""
    try:
        from PIL import Image, ImageTk
    except Exception:
        Image = None
        ImageTk = None

    if Image is not None and ImageTk is not None:
        try:
            with Image.open(path) as img:
                img.load()
                orig_w, orig_h = img.size
                target = gb.fit_dimensions(orig_w, orig_h, max_width, max_height)
                resample = getattr(Image, "Resampling", Image).LANCZOS
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                resized = img.resize(target, resample)
                photo = ImageTk.PhotoImage(resized, master=root)
            return photo, f"{orig_w}x{orig_h}"
        except Exception:
            pass

    # Native Tk image support (PNG/GIF/PPM). JPEG screenshots may fail here.
    try:
        photo = tk.PhotoImage(master=root, file=path)
        orig_w, orig_h = photo.width(), photo.height()
        if orig_w > max_width or orig_h > max_height:
            factor = max(
                math.ceil(orig_w / float(max_width)),
                math.ceil(orig_h / float(max_height)),
                1,
            )
            if factor > 1:
                photo = photo.subsample(factor, factor)
        return photo, f"{orig_w}x{orig_h}"
    except tk.TclError:
        pass

    # Windows fallback for JPEG/other formats without Pillow.
    if sys.platform == "win32":
        cache_dir = os.path.join(tempfile.gettempdir(), "phone_bridge_gui")
        os.makedirs(cache_dir, exist_ok=True)
        converted = os.path.join(cache_dir, f"preview_{os.getpid()}.png")
        try:
            _transcode_with_powershell(path, converted)
            photo = tk.PhotoImage(master=root, file=converted)
            orig_w, orig_h = photo.width(), photo.height()
            if orig_w > max_width or orig_h > max_height:
                factor = max(
                    math.ceil(orig_w / float(max_width)),
                    math.ceil(orig_h / float(max_height)),
                    1,
                )
                if factor > 1:
                    photo = photo.subsample(factor, factor)
            return photo, f"{orig_w}x{orig_h}"
        except Exception:
            pass

    raise RuntimeError("No image decoder could read this screenshot")


class PhoneBridgeGui(tk.Tk):
    def __init__(self, service=None, libusb_path=None, out_path=None):
        super().__init__()
        self.title("Android Black-Screen Rescue")
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = max(900, min(1200, screen_w - 80))
        height = max(600, min(820, screen_h - 100))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 3)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(1020, width), min(620, height))

        if service is None:
            if out_path is None:
                out_path = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "latest.png"
                )
            service = gb.GuiService(libusb_path=libusb_path, out_path=out_path)
        self.service = service

        self._events = queue.Queue()
        self._busy = False
        self._action_widgets = []
        self._device_choices = [None]
        self._device_labels = ["Auto-detect (recommended)"]
        self._preview_photo = None
        self._preview_after_id = None

        self._build_variables()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll_events)
        self.after(150, self._render_preview)
        self.after(180, self.refresh_devices)

    # --- variables ---
    def _build_variables(self):
        self.libusb_var = tk.StringVar(value="libusb: not loaded")
        self.device_status_var = tk.StringVar(value="Device: scanning...")
        self.mtp_status_var = tk.StringVar(value="MTP: not checked")
        self.status_var = tk.StringVar(value="Ready")
        self.device_var = tk.StringVar(value=self._device_labels[0])
        self.show_password_var = tk.BooleanVar(value=False)
        self.password_var = tk.StringVar()
        self.enter_var = tk.BooleanVar(value=True)
        self.legacy_var = tk.BooleanVar(value=False)
        self.wait_var = tk.BooleanVar(value=True)
        self.wait_timeout_var = tk.StringVar(value=f"{pb.DEFAULT_WAIT_TIMEOUT:g}")
        self.bouncer_var = tk.StringVar(value="")
        self.cred_mode_var = tk.StringVar(value="password")
        self.pattern_var = tk.StringVar()
        self.grid_vars = [
            tk.StringVar(value=f"{v:g}") for v in pb.DEFAULT_PATTERN_GRID_BOUNDS
        ]
        self.grid_status_var = tk.StringVar(value="")
        self.tokens_var = tk.StringVar()
        self.tap_x_var = tk.StringVar(value="0.5")
        self.tap_y_var = tk.StringVar(value="0.5")
        self.swipe_vars = [
            tk.StringVar(value=v)
            for v in ("0.5", "0.82", "0.5", "0.22", str(pb.TOUCH_SWIPE_DURATION_MS))
        ]
        self.image_info_var = tk.StringVar(value="No screenshot loaded")

    # --- UI construction ---
    def _make_button(self, parent, text, command, **kwargs):
        def guarded(*args):
            if self._busy:
                return None
            return command(*args)

        btn = ttk.Button(parent, text=text, command=guarded, **kwargs)
        self._action_widgets.append(btn)
        return btn

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self._build_top_bar()
        self._build_main_area()
        self._build_status_bar()
        self.append_log(
            "Ready. Connect the phone in File transfer (MTP) mode, then Refresh / Probe.",
            "system",
        )

    def _build_top_bar(self):
        top = ttk.Frame(self, padding=(10, 8, 10, 4))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)

        row = ttk.Frame(top)
        row.grid(row=0, column=0, sticky="ew")
        ttk.Label(row, text="USB device:").pack(side="left")
        self.device_combo = ttk.Combobox(
            row,
            textvariable=self.device_var,
            values=self._device_labels,
            state="readonly",
            width=38,
        )
        self.device_combo.pack(side="left", padx=(6, 8))
        self.device_combo.bind("<<ComboboxSelected>>", lambda _e: self.check_mtp())
        self._make_button(row, "Refresh / Probe", self.refresh_devices).pack(
            side="left", padx=(0, 6)
        )
        self._make_button(row, "Check MTP", self.check_mtp).pack(side="left")

        statuses = ttk.Frame(top)
        statuses.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.libusb_label = tk.Label(
            statuses,
            textvariable=self.libusb_var,
            anchor="w",
            fg="#555555",
        )
        self.libusb_label.pack(side="left")
        self.device_label = tk.Label(
            statuses,
            textvariable=self.device_status_var,
            anchor="w",
            fg="#555555",
        )
        self.device_label.pack(side="left", padx=(14, 0))
        self.mtp_label = tk.Label(
            statuses,
            textvariable=self.mtp_status_var,
            anchor="w",
            fg="#555555",
        )
        self.mtp_label.pack(side="left", padx=(14, 0))

    def _build_main_area(self):
        main = ttk.Panedwindow(self, orient="horizontal")
        main.grid(row=1, column=0, sticky="nsew", padx=10, pady=(4, 4))
        main.rowconfigure(0, weight=1)
        main.columnconfigure(0, weight=1)

        left = ttk.Frame(main, padding=(0, 0, 6, 0))
        main.add(left, weight=0)
        notebook = ttk.Notebook(left)
        notebook.pack(fill="both", expand=True)
        self._build_unlock_tab(notebook)
        self._build_controls_tab(notebook)
        self._build_tools_tab(notebook)

        right = ttk.Frame(main, padding=(6, 0, 0, 0))
        main.add(right, weight=1)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        self._build_preview(right)
        self._build_log(right)

    def _make_scrollable_tab(self, notebook, title):
        """Add a notebook tab whose content scrolls vertically when space is tight."""
        outer = ttk.Frame(notebook)
        notebook.add(outer, text=title)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        bg = ttk.Style(self).lookup("TFrame", "background") or self.cget("bg")
        canvas = tk.Canvas(
            outer, highlightthickness=0, borderwidth=0, bg=bg, yscrollincrement=20
        )
        canvas.grid(row=0, column=0, sticky="nsew")
        vbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        vbar.grid(row=0, column=1, sticky="ns")
        inner = ttk.Frame(canvas, padding=12)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def sync_scrollbar():
            needed = inner.winfo_reqheight() > canvas.winfo_height()
            if needed and not vbar.winfo_ismapped():
                vbar.grid()
            elif not needed and vbar.winfo_ismapped():
                vbar.grid_remove()
                canvas.yview_moveto(0)

        def on_inner_configure(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            sync_scrollbar()

        def on_canvas_configure(event):
            canvas.itemconfigure(window_id, width=event.width)
            sync_scrollbar()

        canvas.configure(yscrollcommand=vbar.set)
        inner.bind("<Configure>", on_inner_configure)
        canvas.bind("<Configure>", on_canvas_configure)

        def on_mousewheel(event):
            if not vbar.winfo_ismapped():
                return "break"
            if event.num == 4:
                steps = -3
            elif event.num == 5:
                steps = 3
            else:
                steps = -int(event.delta / 120) * 3
            if steps:
                canvas.yview_scroll(steps, "units")
            return "break"

        def bind_wheel(widget):
            widget.bind("<MouseWheel>", on_mousewheel, add="+")
            widget.bind("<Button-4>", on_mousewheel, add="+")
            widget.bind("<Button-5>", on_mousewheel, add="+")
            for child in widget.winfo_children():
                bind_wheel(child)

        self._unlock_canvas = canvas
        self.after_idle(lambda: bind_wheel(inner))
        return inner

    def _build_unlock_tab(self, notebook):
        tab = self._make_scrollable_tab(notebook, "  Unlock  ")
        tab.columnconfigure(0, weight=1)

        mode_row = ttk.Frame(tab)
        mode_row.grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            mode_row,
            text="PIN / Password",
            value="password",
            variable=self.cred_mode_var,
            command=self._show_cred_mode,
        ).pack(side="left")
        ttk.Radiobutton(
            mode_row,
            text="Pattern (3x3)",
            value="pattern",
            variable=self.cred_mode_var,
            command=self._show_cred_mode,
        ).pack(side="left", padx=(14, 0))

        self.cred_container = ttk.Frame(tab)
        self.cred_container.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.cred_container.columnconfigure(0, weight=1)
        self.password_frame = ttk.Frame(self.cred_container, padding=(0, 4, 0, 0))
        self.pattern_frame = ttk.Frame(self.cred_container, padding=(0, 4, 0, 0))
        self.password_frame.grid(row=0, column=0, sticky="nsew")
        self.pattern_frame.grid(row=0, column=0, sticky="nsew")
        self._build_password_panel()
        self._build_pattern_panel()
        self._show_cred_mode()

        options = ttk.LabelFrame(tab, text="Confirmation & timing", padding=8)
        options.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        options.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            options,
            text="Wait for MTP storage after unlock",
            variable=self.wait_var,
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(options, text="Wait timeout (seconds):").grid(
            row=1, column=0, sticky="w", pady=(6, 0)
        )
        ttk.Entry(options, textvariable=self.wait_timeout_var, width=8).grid(
            row=1, column=1, sticky="w", padx=(8, 0), pady=(6, 0)
        )
        ttk.Label(options, text="Bouncer delay override (ms, blank = auto):").grid(
            row=2, column=0, sticky="w", pady=(6, 0)
        )
        ttk.Entry(options, textvariable=self.bouncer_var, width=8).grid(
            row=2, column=1, sticky="w", padx=(8, 0), pady=(6, 0)
        )
        ttk.Label(
            options,
            text=(
                "MTP confirmation only checks whether storage is exposed. Locked, "
                "asleep, or Charging-only phones may not expose MTP; an unconfirmed "
                "result does not prove the credential was wrong. On phones that "
                "expose MTP while locked (AFU), verify with Snap Screen."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))

    def _build_password_panel(self):
        frame = self.password_frame
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="PIN / password:").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(frame)
        row.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        row.columnconfigure(0, weight=1)
        self.password_entry = ttk.Entry(
            row, textvariable=self.password_var, show="*"
        )
        self.password_entry.grid(row=0, column=0, sticky="ew")
        self.password_entry.bind("<Return>", lambda _e: self.do_unlock())
        ttk.Checkbutton(
            row,
            text="Show",
            variable=self.show_password_var,
            command=self._toggle_password,
        ).grid(row=0, column=1, sticky="w", padx=(6, 0))

        ttk.Checkbutton(
            frame,
            text="Press Enter after typing",
            variable=self.enter_var,
        ).grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(6, 0))
        ttk.Checkbutton(
            frame,
            text="Legacy keyboard-only sequence (Space / Backspace / type)",
            variable=self.legacy_var,
        ).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(3, 0))

        ttk.Label(
            frame,
            text=(
                "Registers System Wake, touchscreen, and keyboard HID input and "
                "sends your real credential once. No automatic retries."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.unlock_btn = self._make_button(
            frame, "Unlock Phone", self.do_unlock, padding=(10, 7)
        )
        self.unlock_btn.grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(12, 0)
        )

    def _build_pattern_panel(self):
        frame = self.pattern_frame
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Pattern (4-9 dots, digits 1-9):").grid(
            row=0, column=0, sticky="w"
        )
        entry_row = ttk.Frame(frame)
        entry_row.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        entry_row.columnconfigure(0, weight=1)
        self.pattern_entry = ttk.Entry(entry_row, textvariable=self.pattern_var)
        self.pattern_entry.grid(row=0, column=0, sticky="ew")
        self._make_button(
            entry_row, "Clear", self._clear_pattern, width=7
        ).grid(row=0, column=1, padx=(6, 0))
        self._make_button(
            entry_row, "Backspace", self._backspace_pattern, width=10
        ).grid(row=0, column=2, padx=(4, 0))

        keypad = ttk.Frame(frame)
        keypad.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for digit in range(1, 10):
            r, c = divmod(digit - 1, 3)
            self._make_button(
                keypad,
                str(digit),
                lambda d=str(digit): self._append_pattern_digit(d),
                width=5,
            ).grid(row=r, column=c, padx=2, pady=2)
        ttk.Label(
            keypad,
            text="Click dots in order, or type digits directly.",
            foreground="#666666",
        ).grid(row=0, column=3, rowspan=3, sticky="w", padx=(10, 0))

        ttk.Label(
            frame, text="Grid bounds (normalized x0, y0, x1, y1):"
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        grid_row = ttk.Frame(frame)
        grid_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(3, 0))
        for var in self.grid_vars:
            ttk.Entry(grid_row, textvariable=var, width=7).pack(
                side="left", padx=(0, 4)
            )
            var.trace_add("write", lambda *_args: self._update_grid_status())
        self._make_button(
            grid_row, "Load profile...", self.load_pattern_profile
        ).pack(side="left", padx=(8, 0))
        self._make_button(
            grid_row, "Save profile...", self.save_pattern_profile
        ).pack(side="left", padx=(4, 0))

        self.grid_status_label = ttk.Label(
            frame,
            textvariable=self.grid_status_var,
            wraplength=460,
            foreground="#a15c00",
            justify="left",
        )
        self.grid_status_label.grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(5, 0)
        )
        self.pattern_btn = self._make_button(
            frame, "Draw Pattern Once", self.do_pattern, padding=(10, 7)
        )
        self.pattern_btn.grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(10, 0)
        )
        ttk.Label(
            frame,
            text=(
                "One attempt per click - never auto-retried. Android limits "
                "pattern attempts, so verify the grid and pattern first."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._update_grid_status()

    def _build_controls_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=12)
        notebook.add(tab, text="  Keys & Touch  ")
        tab.columnconfigure(0, weight=1)

        keys = ttk.LabelFrame(tab, text="Keys / tokens (AOA HID keyboard)", padding=8)
        keys.grid(row=0, column=0, sticky="ew")
        keys.columnconfigure(0, weight=1)
        ttk.Entry(keys, textvariable=self.tokens_var).grid(
            row=0, column=0, columnspan=2, sticky="ew"
        )
        ttk.Label(
            keys,
            text=(
                "Space-separated tokens: enter, esc, tab, left, right, up, down, "
                "home, meta+i, ctrl+a, text:hello, sleep:1.0, tab*3. "
                "Send + Snap adds PrintScreen and pulls latest.png."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(5, 0))

        send_row = ttk.Frame(keys)
        send_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self._make_button(send_row, "Send Keys", lambda: self.do_send_tokens(False)).pack(
            side="left"
        )
        self._make_button(
            send_row, "Send + Snap", lambda: self.do_send_tokens(True)
        ).pack(side="left", padx=(6, 0))

        quick_row = ttk.Frame(keys)
        quick_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(quick_row, text="Quick:").pack(side="left")
        self._make_button(quick_row, "Wake", self.do_wake).pack(
            side="left", padx=(6, 0)
        )
        for label, tokens in (
            ("Esc / Back", ["esc"]),
            ("Home", ["home"]),
            ("Enter", ["enter"]),
            ("Meta+I", ["meta+i"]),
        ):
            self._make_button(
                quick_row,
                label,
                lambda t=tokens: self._quick_keys(t),
            ).pack(side="left", padx=(4, 0))

        touch = ttk.LabelFrame(
            tab, text="Touchscreen (absolute normalized 0..1)", padding=8
        )
        touch.grid(row=1, column=0, sticky="ew", pady=(10, 0))

        tap_row = ttk.Frame(touch)
        tap_row.pack(fill="x")
        ttk.Label(tap_row, text="Tap X:").pack(side="left")
        ttk.Entry(tap_row, textvariable=self.tap_x_var, width=7).pack(
            side="left", padx=(4, 8)
        )
        ttk.Label(tap_row, text="Y:").pack(side="left")
        ttk.Entry(tap_row, textvariable=self.tap_y_var, width=7).pack(
            side="left", padx=(4, 8)
        )
        self._make_button(tap_row, "Tap", self.do_tap).pack(side="left")

        swipe_row = ttk.Frame(touch)
        swipe_row.pack(fill="x", pady=(8, 0))
        ttk.Label(swipe_row, text="Swipe x0 y0 x1 y1 ms:").pack(side="left")
        for var in self.swipe_vars:
            ttk.Entry(swipe_row, textvariable=var, width=6).pack(
                side="left", padx=(3, 0)
            )
        self._make_button(swipe_row, "Swipe", self.do_swipe).pack(
            side="left", padx=(6, 0)
        )

        unlock_swipe_row = ttk.Frame(touch)
        unlock_swipe_row.pack(fill="x", pady=(8, 0))
        self._make_button(
            unlock_swipe_row,
            "Send Unlock Swipe Up",
            self.do_unlock_swipe,
        ).pack(side="left")
        ttk.Label(
            unlock_swipe_row,
            text="  (0.50, 0.82) -> (0.50, 0.22), 280 ms",
            foreground="#666666",
        ).pack(side="left")

    def _build_tools_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=12)
        notebook.add(tab, text="  ADB & Help  ")
        tab.columnconfigure(0, weight=1)

        rsa = ttk.LabelFrame(tab, text="ADB RSA debugging approval", padding=8)
        rsa.grid(row=0, column=0, sticky="ew")
        rsa.columnconfigure(0, weight=1)
        ttk.Label(
            rsa,
            text=(
                "Starts adb to trigger the 'Allow USB debugging?' dialog, stops "
                "adb so libusb can open the phone, selects 'Always allow' + "
                "'Allow', then runs adb devices -l. Requires adb/scrcpy on PATH."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=0, column=0, sticky="w")
        self._make_button(
            rsa, "Approve ADB RSA...", self.do_approve_rsa, padding=(8, 5)
        ).grid(row=1, column=0, sticky="w", pady=(8, 0))

        help_frame = ttk.LabelFrame(tab, text="Quick workflow", padding=8)
        help_frame.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(
            help_frame,
            text=(
                "1. Connect the phone in File transfer (MTP) mode; bind WinUSB "
                "with Zadig on Windows.\n"
                "2. Click Refresh / Probe and confirm the device and MTP status.\n"
                "3. Unlock with your PIN/password or calibrated pattern.\n"
                "4. Use Snap Screen and Keys & Touch to navigate the phone.\n"
                "5. Enable Developer options + USB debugging, then Approve ADB RSA."
            ),
            wraplength=460,
            justify="left",
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            help_frame,
            text=(
                "Preview uses Pillow when installed, otherwise native Tk image "
                "support (and Windows PowerShell conversion for JPEG screenshots)."
            ),
            wraplength=460,
            foreground="#666666",
            justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(8, 0))

    def _build_preview(self, parent):
        frame = ttk.LabelFrame(parent, text="Phone screen", padding=8)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        toolbar.columnconfigure(1, weight=1)
        self.snap_btn = self._make_button(
            toolbar, "Snap Screen", self.do_snap, padding=(8, 4)
        )
        self.snap_btn.grid(row=0, column=0, sticky="w")
        self._make_button(toolbar, "Refresh Preview", self._render_preview).grid(
            row=0, column=1, sticky="w", padx=(6, 0)
        )
        self._make_button(toolbar, "Open Image", self.open_image).grid(
            row=0, column=2, sticky="e"
        )
        ttk.Label(
            toolbar,
            textvariable=self.image_info_var,
            foreground="#555555",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        self.preview_canvas = tk.Canvas(
            frame, bg="#111214", highlightthickness=0, height=340, width=460
        )
        self.preview_canvas.grid(row=1, column=0, sticky="nsew")
        self.preview_canvas.bind("<Configure>", self._on_canvas_configure)

    def _build_log(self, parent):
        frame = ttk.LabelFrame(parent, text="Activity log", padding=8)
        frame.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        frame.columnconfigure(0, weight=1)

        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self._make_button(toolbar, "Copy Log", self.copy_log).pack(side="left")
        self._make_button(toolbar, "Clear Log", self.clear_log).pack(
            side="left", padx=(6, 0)
        )

        self.log_text = scrolledtext.ScrolledText(
            frame,
            height=8,
            wrap="word",
            state="disabled",
            font=("Consolas", 9),
        )
        self.log_text.grid(row=1, column=0, sticky="ew")
        self.log_text.tag_configure("info", foreground="#222222")
        self.log_text.tag_configure("ok", foreground="#1b6e20")
        self.log_text.tag_configure("warn", foreground="#a15c00")
        self.log_text.tag_configure("error", foreground="#b00020")
        self.log_text.tag_configure("system", foreground="#555555")

    def _build_status_bar(self):
        bar = ttk.Frame(self, padding=(10, 4, 10, 8))
        bar.grid(row=2, column=0, sticky="ew")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=140)
        self.progress.pack(side="left")
        ttk.Label(bar, textvariable=self.status_var, anchor="w").pack(
            side="left", fill="x", expand=True, padx=(10, 0)
        )

    # --- UI helpers ---
    def _show_cred_mode(self):
        if self.cred_mode_var.get() == "pattern":
            self.password_frame.grid_remove()
            self.pattern_frame.grid()
            self.pattern_frame.tkraise()
        else:
            self.pattern_frame.grid_remove()
            self.password_frame.grid()
            self.password_frame.tkraise()
        canvas = getattr(self, "_unlock_canvas", None)
        if canvas is not None:
            canvas.yview_moveto(0)

    def _toggle_password(self):
        self.password_entry.configure(
            show="" if self.show_password_var.get() else "*"
        )

    def _append_pattern_digit(self, digit):
        if self._busy:
            return
        self.pattern_var.set(self.pattern_var.get() + digit)

    def _clear_pattern(self):
        if not self._busy:
            self.pattern_var.set("")

    def _backspace_pattern(self):
        if not self._busy:
            self.pattern_var.set(self.pattern_var.get()[:-1])

    def _current_grid_bounds(self):
        return gb.parse_grid_fields(*(v.get() for v in self.grid_vars))

    def _update_grid_status(self):
        if not hasattr(self, "grid_status_label"):
            return
        try:
            bounds = self._current_grid_bounds()
        except ValueError as exc:
            self.grid_status_var.set(f"Invalid grid bounds: {exc}")
            self.grid_status_label.configure(foreground="#b00020")
            return
        default = pb.DEFAULT_PATTERN_GRID_BOUNDS
        if all(abs(a - b) < 1e-9 for a, b in zip(bounds, default)):
            self.grid_status_var.set(
                "Uncalibrated default grid - verify on a visible screen or load/save "
                "a profile."
            )
            self.grid_status_label.configure(foreground="#a15c00")
        else:
            grid_text = ", ".join(f"{v:g}" for v in bounds)
            self.grid_status_var.set(f"Custom grid: {grid_text}")
            self.grid_status_label.configure(foreground="#1b6e20")

    def _selected_device(self):
        try:
            index = self.device_combo.current()
        except Exception:
            index = -1
        if index <= 0 or index >= len(self._device_choices):
            return None
        return self._device_choices[index]

    def _set_busy(self, busy, active_text=None):
        self._busy = busy
        state = "disabled" if busy else "normal"
        for widget in self._action_widgets:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        try:
            self.device_combo.configure(state="disabled" if busy else "readonly")
        except tk.TclError:
            pass
        if busy:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
            self.status_var.set(active_text or "Working...")
        else:
            self.progress.stop()
            # Switch back to an empty determinate bar so Tk doesn't leave a sliver.
            self.progress.configure(mode="determinate", maximum=100, value=0)

    def _run_job(self, description, func, on_success=None, on_error=None, active_text=None):
        if self._busy:
            return
        self._set_busy(True, active_text or f"{description}...")
        self.append_log(description, "system")

        def worker():
            buf = io.StringIO()
            try:
                with redirect_stdout(buf), redirect_stderr(buf):
                    result = func()
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                self._events.put(
                    ("error", description, buf.getvalue(), message, on_error)
                )
            else:
                self._events.put(
                    ("done", description, buf.getvalue(), result, on_success)
                )

        threading.Thread(target=worker, daemon=True).start()

    def _poll_events(self):
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind == "done":
                _, description, output, result, on_success = event
                self._flush_worker_output(output)
                self._set_busy(False)
                try:
                    if on_success is not None:
                        on_success(result)
                except Exception as exc:
                    self.append_log(f"UI error after {description}: {exc}", "error")
                    self.status_var.set("Ready")
            else:
                _, description, output, error_text, on_error = event
                self._flush_worker_output(output)
                self._set_busy(False)
                self.append_log(f"{description} failed: {error_text}", "error")
                self.status_var.set(f"{description} failed.")
                if on_error is not None:
                    try:
                        on_error(error_text)
                    except Exception:
                        pass
        self.after(80, self._poll_events)

    def append_log(self, text, kind="info"):
        if kind not in ("info", "ok", "warn", "error", "system"):
            kind = "info"
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        lines = str(text).splitlines() or [""]
        for i, line in enumerate(lines):
            prefix = f"[{timestamp}] " if i == 0 else "           "
            self.log_text.insert("end", prefix + line + "\n", kind)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _flush_worker_output(self, output):
        for line in output.splitlines():
            if line.strip():
                self.append_log(line, "info")

    def copy_log(self):
        content = self.log_text.get("1.0", "end").strip()
        self.clipboard_clear()
        self.clipboard_append(content)
        self.status_var.set("Activity log copied to clipboard.")

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _on_close(self):
        if self._busy:
            messagebox.showinfo(
                "Action in progress",
                "Please wait for the current USB action to finish before closing.",
                parent=self,
            )
            return
        self.destroy()

    # --- preview ---
    def _on_canvas_configure(self, _event):
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except Exception:
                pass
        self._preview_after_id = self.after(200, self._render_preview)

    def _render_preview(self):
        self._preview_after_id = None
        canvas = self.preview_canvas
        width = max(canvas.winfo_width(), 140)
        height = max(canvas.winfo_height(), 140)
        canvas.delete("all")
        path = str(self.service.out_path)
        if not os.path.exists(path):
            self._preview_photo = None
            self.image_info_var.set("No screenshot yet")
            canvas.create_text(
                width // 2,
                height // 2,
                text="No screenshot yet\nClick Snap Screen to capture",
                fill="#9aa0a6",
                font=("Segoe UI", 11),
                justify="center",
            )
            return
        try:
            photo, dims = load_preview_photo(self, path, width - 16, height - 16)
        except Exception:
            self._preview_photo = None
            self.image_info_var.set("Preview unavailable - click Open Image")
            canvas.create_text(
                width // 2,
                height // 2,
                text="Preview unavailable\nClick Open Image to view",
                fill="#e0a030",
                font=("Segoe UI", 11),
                justify="center",
            )
            return
        self._preview_photo = photo
        canvas.create_image(width // 2, height // 2, image=photo)
        size_kb = os.path.getsize(path) / 1024.0
        mtime = time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(path)))
        self.image_info_var.set(
            f"{os.path.basename(path)} | {dims} | {size_kb:.0f} KB | {mtime}"
        )

    def open_image(self):
        path = str(self.service.out_path)
        if not os.path.exists(path):
            messagebox.showinfo(
                "No screenshot",
                "No screenshot yet. Click Snap Screen first.",
                parent=self,
            )
            return
        try:
            open_path = gb.prepare_openable_image(path)
            if sys.platform == "win32":
                os.startfile(open_path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", open_path])
            else:
                subprocess.Popen(["xdg-open", open_path])
        except Exception as exc:
            messagebox.showerror("Could not open image", str(exc), parent=self)
            return
        self.append_log(f"Opened {open_path} in the default image viewer.", "system")

    # --- device / MTP actions ---
    def refresh_devices(self):
        if self._busy:
            return
        self.libusb_var.set("libusb: locating...")
        self.device_status_var.set("Device: scanning...")
        self.mtp_status_var.set("MTP: not checked")
        self.libusb_label.configure(fg="#555555")
        self.device_label.configure(fg="#555555")
        self.mtp_label.configure(fg="#555555")
        previous = self._selected_device()

        def on_success(scan):
            self.libusb_var.set(f"libusb: {_shorten_path(scan.libusb_path)}")
            self.libusb_label.configure(fg="#1b6e20")
            choices = [None]
            labels = ["Auto-detect (recommended)"]
            android_count = 0
            for vid, pid, dev_class in scan.devices:
                choices.append((vid, pid))
                labels.append(gb.format_device_label(vid, pid, dev_class))
                if vid in pb.ANDROID_VIDS:
                    android_count += 1
            self._device_choices = choices
            self._device_labels = labels
            self.device_combo.configure(values=labels)
            index = 0
            if previous is not None and previous in choices:
                index = choices.index(previous)
            self.device_combo.current(index)
            self.append_log(
                f"Found {len(scan.devices)} USB device(s); "
                f"{android_count} Android candidate(s).",
                "ok",
            )
            for vid, pid, dev_class in scan.devices:
                tag = "  <-- likely Android" if vid in pb.ANDROID_VIDS else ""
                self.append_log(
                    f"  VID=0x{vid:04X} PID=0x{pid:04X} "
                    f"class=0x{dev_class:02X}{tag}",
                    "info",
                )
            if android_count:
                if android_count == 1:
                    android = next(
                        (v, p) for v, p, _ in scan.devices if v in pb.ANDROID_VIDS
                    )
                    self.device_status_var.set(
                        f"Device: 0x{android[0]:04X}:0x{android[1]:04X} detected"
                    )
                else:
                    self.device_status_var.set(
                        f"Device: {android_count} Android candidates"
                    )
                self.device_label.configure(fg="#1b6e20")
                self.check_mtp()
            else:
                self.device_status_var.set("Device: no known Android device")
                self.device_label.configure(fg="#a15c00")
                self.mtp_status_var.set("MTP: unavailable (no Android device)")
                self.mtp_label.configure(fg="#a15c00")
                self.status_var.set("No Android device detected.")

        def on_error(_error):
            self.libusb_var.set("libusb: unavailable")
            self.device_status_var.set("Device: USB scan failed")
            self.mtp_status_var.set("MTP: not checked")
            self.libusb_label.configure(fg="#b00020")
            self.device_label.configure(fg="#b00020")
            self.status_var.set("USB scan failed.")

        self._run_job(
            "Refreshing USB devices",
            self.service.refresh_devices,
            on_success,
            on_error,
            active_text="Scanning USB devices...",
        )

    def check_mtp(self):
        if self._busy:
            return
        device = self._selected_device()
        self.mtp_status_var.set("MTP: checking...")
        self.mtp_label.configure(fg="#555555")

        def on_success(result):
            if result.exposed:
                count = len(result.storages)
                self.mtp_status_var.set(
                    f"MTP: storage exposed ({count} storage(s))"
                )
                self.mtp_label.configure(fg="#1b6e20")
                self.device_status_var.set(
                    f"Device: 0x{result.vid:04X}:0x{result.pid:04X} active"
                )
                self.device_label.configure(fg="#1b6e20")
                self.append_log(
                    f"MTP storage exposed for 0x{result.vid:04X}:0x{result.pid:04X} "
                    f"({count} storage(s)).",
                    "ok",
                )
            else:
                self.mtp_status_var.set("MTP: no storage exposed")
                self.mtp_label.configure(fg="#a15c00")
                self.append_log(
                    "MTP storage is not exposed (phone may be locked, asleep, "
                    "Charging-only, or USB blocked).",
                    "warn",
                )
            self.status_var.set("Ready")

        def on_error(_error):
            self.mtp_status_var.set("MTP: USB/device error")
            self.mtp_label.configure(fg="#b00020")
            self.device_status_var.set("Device: open failed")
            self.device_label.configure(fg="#b00020")
            self.status_var.set("MTP check failed.")

        self._run_job(
            "Checking MTP storage",
            lambda: self.service.probe_mtp(device),
            on_success,
            on_error,
            active_text="Checking MTP storage...",
        )

    # --- unlock / pattern ---
    def do_unlock(self):
        if self._busy:
            return
        try:
            credential = self.password_var.get()
            if not credential:
                raise ValueError("Enter your PIN or password.")
            pb.validate_text(credential)
            wait_timeout = gb.parse_wait_timeout(self.wait_timeout_var.get())
            bouncer_delay = gb.parse_bouncer_delay_ms(self.bouncer_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid unlock input", str(exc), parent=self)
            return
        device = self._selected_device()
        kwargs = {
            "enter": self.enter_var.get(),
            "legacy": self.legacy_var.get(),
            "bouncer_delay": bouncer_delay,
            "wait": self.wait_var.get(),
            "wait_timeout": wait_timeout,
        }

        def on_success(result):
            self.append_log(result.message, "ok")
            self._handle_wait_result(result)
            self.status_var.set(result.message)

        self._run_job(
            "Unlocking phone",
            lambda: self.service.unlock(device, credential, **kwargs),
            on_success,
            active_text="Unlocking phone (keep USB connected)...",
        )

    def _handle_wait_result(self, result):
        if not result.wait_status:
            return
        if result.wait_message:
            kind = {
                "confirmed": "ok",
                "timeout": "warn",
                "error": "error",
            }.get(result.wait_status, "info")
            self.append_log(result.wait_message, kind)
        if result.wait_status == "confirmed":
            self.mtp_status_var.set("MTP: storage confirmed")
            self.mtp_label.configure(fg="#1b6e20")
        elif result.wait_status == "timeout":
            self.mtp_status_var.set("MTP: unlock unconfirmed")
            self.mtp_label.configure(fg="#a15c00")
        else:
            self.mtp_status_var.set("MTP: USB/device error")
            self.mtp_label.configure(fg="#b00020")

    def do_pattern(self):
        if self._busy:
            return
        try:
            pattern = self.pattern_var.get().strip()
            pb.parse_pattern(pattern)
            bounds = self._current_grid_bounds()
            wait_timeout = gb.parse_wait_timeout(self.wait_timeout_var.get())
            bouncer_delay = gb.parse_bouncer_delay_ms(self.bouncer_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid pattern input", str(exc), parent=self)
            return
        default = pb.DEFAULT_PATTERN_GRID_BOUNDS
        message = (
            "Send this pattern ONCE?\n\n"
            "Android limits pattern attempts. This sends exactly one attempt "
            "and never retries automatically."
        )
        if all(abs(a - b) < 1e-9 for a, b in zip(bounds, default)):
            message = (
                "WARNING: grid bounds are the uncalibrated default portrait "
                "approximation.\nVerify them on a visible screen or load a "
                "calibrated profile first.\n\n" + message
            )
        if not messagebox.askyesno(
            "Confirm single pattern attempt", message, icon="warning", parent=self
        ):
            return
        device = self._selected_device()
        kwargs = {
            "bouncer_delay": bouncer_delay,
            "wait": self.wait_var.get(),
            "wait_timeout": wait_timeout,
        }

        def on_success(result):
            self.append_log(result.message, "ok")
            self._handle_wait_result(result)
            self.status_var.set(result.message)

        self._run_job(
            "Drawing pattern (single attempt)",
            lambda: self.service.draw_pattern(device, pattern, bounds, **kwargs),
            on_success,
            active_text="Drawing pattern (single attempt)...",
        )

    def load_pattern_profile(self):
        if self._busy:
            return
        path = filedialog.askopenfilename(
            parent=self,
            title="Load pattern grid profile",
            filetypes=[("JSON profile", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            bounds = pb.load_grid_profile(path)
        except ValueError as exc:
            messagebox.showerror("Invalid pattern profile", str(exc), parent=self)
            return
        for var, value in zip(self.grid_vars, bounds):
            var.set(f"{value:g}")
        self._update_grid_status()
        self.append_log(f"Loaded pattern grid profile: {path}", "ok")
        self.status_var.set("Pattern grid profile loaded.")

    def save_pattern_profile(self):
        if self._busy:
            return
        try:
            bounds = self._current_grid_bounds()
        except ValueError as exc:
            messagebox.showerror("Invalid grid bounds", str(exc), parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="Save pattern grid profile",
            initialfile="pattern_grid.json",
            defaultextension=".json",
            filetypes=[("JSON profile", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            gb.save_grid_profile(path, bounds)
        except OSError as exc:
            messagebox.showerror("Could not save profile", str(exc), parent=self)
            return
        self.append_log(f"Saved pattern grid profile: {path}", "ok")
        self.status_var.set("Pattern grid profile saved.")

    # --- keys / touch ---
    def _finish_simple_action(self, result):
        self.append_log(result.message, "ok")
        self.status_var.set(result.message)
        if result.image_path:
            self._render_preview()

    def do_wake(self):
        if self._busy:
            return
        device = self._selected_device()
        self._run_job(
            "Sending wake key",
            lambda: self.service.wake(device),
            self._finish_simple_action,
            active_text="Sending wake key...",
        )

    def do_snap(self):
        if self._busy:
            return
        device = self._selected_device()

        def on_success(result):
            self.append_log(result.message, "ok")
            self.mtp_status_var.set("MTP: exposed (verified by snap)")
            self.mtp_label.configure(fg="#1b6e20")
            self.status_var.set("Screenshot captured.")
            self._render_preview()

        def on_error(_error):
            self.status_var.set("Screenshot failed - see log.")

        self._run_job(
            "Capturing screenshot",
            lambda: self.service.snap(device),
            on_success,
            on_error,
            active_text="Capturing screenshot (PrintScreen + MTP pull)...",
        )

    def do_send_tokens(self, snap):
        if self._busy:
            return
        tokens = gb.split_tokens(self.tokens_var.get())
        if not tokens and not snap:
            messagebox.showinfo(
                "No tokens",
                "Enter one or more key tokens first (for example: meta+i sleep:1.2).",
                parent=self,
            )
            return
        if snap and not tokens:
            self.do_snap()
            return
        device = self._selected_device()
        description = (
            "Sending keys + taking screenshot" if snap else "Sending keys"
        )

        def on_success(result):
            self.append_log(result.message, "ok")
            self.status_var.set(result.message)
            if result.image_path:
                self.mtp_status_var.set("MTP: exposed (verified by snap)")
                self.mtp_label.configure(fg="#1b6e20")
                self._render_preview()

        self._run_job(
            description,
            lambda: self.service.send_tokens(device, tokens, snap=snap),
            on_success,
            active_text=f"{description}...",
        )

    def _quick_keys(self, tokens):
        if self._busy:
            return
        device = self._selected_device()
        self._run_job(
            f"Sending key: {gb.format_tokens_for_log(tokens)}",
            lambda: self.service.send_tokens(device, tokens, snap=False),
            self._finish_simple_action,
            active_text="Sending key...",
        )

    def do_tap(self):
        if self._busy:
            return
        try:
            x, y = gb.parse_tap_fields(self.tap_x_var.get(), self.tap_y_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid tap coordinates", str(exc), parent=self)
            return
        device = self._selected_device()
        self._run_job(
            f"Tapping ({x:g}, {y:g})",
            lambda: self.service.tap(device, x, y),
            self._finish_simple_action,
            active_text=f"Tapping ({x:g}, {y:g})...",
        )

    def do_swipe(self):
        if self._busy:
            return
        try:
            x0, y0, x1, y1, duration_ms = gb.parse_swipe_fields(
                *(var.get() for var in self.swipe_vars)
            )
        except ValueError as exc:
            messagebox.showerror("Invalid swipe", str(exc), parent=self)
            return
        device = self._selected_device()
        self._run_job(
            f"Swiping ({x0:g}, {y0:g}) -> ({x1:g}, {y1:g})",
            lambda: self.service.swipe(device, x0, y0, x1, y1, duration_ms),
            self._finish_simple_action,
            active_text="Swiping...",
        )

    def do_unlock_swipe(self):
        if self._busy:
            return
        device = self._selected_device()
        x0, y0, x1, y1 = pb.UNLOCK_SWIPE_BOUNDS
        duration_ms = pb.TOUCH_SWIPE_DURATION_MS
        self._run_job(
            "Sending unlock swipe up",
            lambda: self.service.swipe(device, x0, y0, x1, y1, duration_ms),
            self._finish_simple_action,
            active_text="Sending unlock swipe up...",
        )

    # --- ADB RSA ---
    def do_approve_rsa(self):
        if self._busy:
            return
        if not messagebox.askyesno(
            "Approve ADB RSA",
            "This will restart adb, open the phone's USB debugging prompt, "
            "send the 'Always allow' + 'Allow' key sequence, and run "
            "'adb devices -l'.\n\nContinue?",
            icon="warning",
            parent=self,
        ):
            return
        device = self._selected_device()

        def on_success(result):
            self.append_log(result.message, "ok")
            self.status_var.set(result.message)

        self._run_job(
            "Approving ADB RSA debugging dialog",
            lambda: self.service.approve_rsa(device),
            on_success,
            active_text="Approving ADB RSA dialog...",
        )


def main(libusb_path=None, out_path=None):
    _enable_windows_dpi_awareness()
    try:
        app = PhoneBridgeGui(libusb_path=libusb_path, out_path=out_path)
    except tk.TclError as exc:
        print(f"Could not start the GUI: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    app.mainloop()


if __name__ == "__main__":
    main()
