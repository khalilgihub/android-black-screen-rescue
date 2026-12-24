# Android Black-Screen Rescue (No ADB, No HDMI, No TalkBack)

**Recover data and enable Developer Options + USB Debugging on an Android phone with a completely black/dead screen — even when USB Debugging was NEVER turned on, TalkBack is off, and the phone has no USB-C HDMI output.**

> Built and battle-tested live on a dead-screen **CMF by Nothing Phone 1 (Nothing OS 4.1 / Android 16, USB 2.0, no DP Alt Mode)** — went from 100% blind to full `scrcpy` live mirroring and a complete 40 GB backup with zero data loss.

---

## How the Trick Works

Normally, recovering a dead-screen Android phone without USB Debugging is a catch-22:
- **`scrcpy` mirroring** requires **USB Debugging (ADB)** to already be ON.
- **`scrcpy --otg`** works without ADB, but it is **strictly input-only** (you are completely blind).
- **Windows MTP (WPD)** lets you browse `Pictures/Screenshots` / `Pictures/Screenshot`, but it blocks `libusb` / OTG access.

### The Breakthrough: Dual-Channel `AOA 2.0 HID` + `Raw MTP` over One `libusb` Handle

`phone_bridge.py` talks to **two USB protocols over the exact same `libusb` (`WinUSB`) handle** using zero third-party Python packages:

```
┌──────────────────────────────────────────────────────────┐
│                     phone_bridge.py                      │
│                (Python stdlib + libusb-1.0)              │
├────────────────────────────┬─────────────────────────────┤
│  Control Endpoint 0 (AOA)  │  Bulk IN/OUT (Raw MTP/PTP)  │
│  • Registers virtual USB   │  • Lists Screenshot(s)      │
│    HID keyboard            │    folder handles           │
│  • Sends Meta+I, Tab,      │  • Diffs handles before &   │
│    Arrows, Enter, text     │    after PrintScreen        │
│  • Sends PrintScreen (0x46)│  • Pulls the brand-new PNG/JPG│
│    (never intercepted by   │    in ~1 second!            │
│    Windows!)               │                             │
└────────────────────────────┴─────────────────────────────┘
                             │
                             ▼
            [ Any Vision-Capable AI Agent or You ]
        Looks at `latest.png` → decides next keystrokes →
    Enables Developer Options → USB Debugging → Approves RSA →
              Full `scrcpy` live mirror + ADB backup!
```

---

## Limitations & Compatibility

Before trying this, keep a few real-world Android security limits in mind:

- **Before First Unlock (BFU) after a reboot varies by brand:** Some manufacturers (notably **Samsung One UI** and newer **Google Pixels**) block USB accessories/data after a reboot until the phone is unlocked once. On those devices, this method only works if the phone is **still powered on / already unlocked once (AFU)**. Many other devices (e.g. Nothing/CMF, Poco, Xiaomi, MediaTek phones) still allow USB HID keyboards.
- **PIN / Password vs. Pattern lock:** `phone_bridge.py unlock` wakes the screen, uses an **absolute touchscreen swipe-up** to reveal the lock prompt, then types your **PIN or text password** with a virtual USB keyboard (all printable US-ASCII characters, including uppercase and symbols like `@ _ ! ~ { }`). For 3×3 **pattern locks**, `phone_bridge.py pattern` wakes, swipes up, and draws a calibrated pattern as a single absolute-touch drag (the default grid is uncalibrated — pass a verified `--grid`/`--grid-profile`; see Step 2). The interactive AOA HID mouse mode (`python phone_bridge.py aim` — inspired by `u/InsaneNutter`, live-tested on a real phone!) remains available as a fallback, as does a working **fingerprint sensor** (if AFU).
- **Lock-screen screenshots / MTP storage vary by OEM and boot state:** After the first unlock (**AFU**), some devices — including the CMF/Nothing OS 4.1 Android 16 test phone in File transfer mode — keep MTP storage exposed while the lock screen is showing, and may even allow a lock-screen screenshot. Other devices (or after a reboot / **BFU**, Charging-only, Samsung/Pixel restrictions) block both. The tool never treats either as a keyguard bypass; unlock still requires your real credential/pattern.
- **MTP storage required for live screenshots:** The `PrintScreen` + raw MTP screenshot pull (`latest.png`) requires the phone to be in **File transfer (MTP)** mode. If your phone defaults to **Charging only** (MTP times out with `-7`), you can still send AOA HID keyboard/mouse input, but you won't get live screenshots until USB mode is switched to File transfer. The bridge scans both `Pictures/Screenshots` and `Pictures/Screenshot` (and DCIM equivalents), since newer Nothing OS builds save `.jpg` files in the singular `Screenshot` folder while a legacy plural folder may still exist.
- **MTP unlock confirmation (`--wait`):** `unlock ... --wait` and `pattern ... --wait` send the credential/pattern and then poll MTP (every ~0.5 s up to `--wait-timeout SECONDS`, default 10), printing `Unlock confirmed` when storage is exposed. Important: on phones that leave MTP storage visible while locked (AFU), `Unlock confirmed` only means storage is accessible — it is not guaranteed proof that the keyguard was dismissed; verify with `snap`/the screen. An `Unlock unconfirmed` timeout is **not** proof of a wrong credential: the phone may still be locked/asleep, or USB may be in Charging only mode or blocked by the OEM. If USB re-enumerates during unlock, the wait loop reopens the same device, or — when `--vid`/`--pid` were not pinned explicitly — follows the only known Android device exposing MTP endpoints; multiple matches fail clearly instead of guessing.
- **Other secure screens (`FLAG_SECURE`):** Banking apps, password prompts, and hidden-app unlock dialogs also block `PrintScreen` — this is standard Android security.

---

## Prerequisites

1. **Python 3.8+** (no `pip install` needed — uses only standard library + `ctypes`).
2. **[scrcpy](https://github.com/Genymobile/scrcpy)** installed (provides both `adb` and `libusb-1.0.dll` on Windows):
   ```powershell
   winget install Genymobile.scrcpy
   ```
3. **Phone must be in MTP / File Transfer mode** once unlocked (most Android phones expose MTP once unlocked, or if MTP was your default USB mode).
4. **Windows only — [Zadig](https://zadig.akeo.ie/):**
   - Connect your phone via USB.
   - Open **Zadig** as Administrator → **Options → List All Devices**.
   - Select your phone (e.g. `A015`, `MTP USB Device`, etc.) and replace its driver with **WinUSB**.
   - *(On Linux/macOS, `libusb-1.0` works natively without Zadig — just install `libusb` via `apt`/`brew`.)*
5. **(Recommended) A vision-capable AI coding agent** — e.g. **Google Antigravity**, **Claude Code**, **Cursor**, **Gemini CLI**, or **Codex** — so the AI can literally look at `latest.png` after every step and navigate your exact phone's Settings UI for you!

---

## Desktop GUI (Tkinter, No Extra Install)

Prefer clicking over typing commands? Launch the desktop GUI:

```bash
python phone_bridge_gui.py
# or through the main script:
python phone_bridge.py gui
```

On Windows you can also double-click **`start_gui.bat`**.

The GUI wraps the same `phone_bridge.py` engine (still Python stdlib only; `tkinter` ships with Python):

- **Device bar:** choose Auto-detect or a specific USB device, **Refresh / Probe**, **Check MTP**, and see live libusb path, Android device, and MTP storage status.
- **Unlock tab:** switch between **PIN / Password** (masked field, optional Show, Enter, and legacy keyboard-only mode) and **Pattern** (3x3 clickable dot pad, pattern field, and editable grid bounds with **Load profile...** / **Save profile...** JSON support). Shared options control MTP confirmation, wait timeout, and bouncer delay override.
- **Keys & Touch tab:** send `keys` / `do` token sequences (for example `meta+i sleep:1.2` or `tab*3 enter`), optionally with **Send + Snap**; quick keys (Wake, Esc / Back, Home, Enter, Meta+I); tap, swipe, and unlock swipe-up controls.
- **ADB & Help tab:** **Approve ADB RSA...** helper (requires `adb` on PATH) and a quick workflow reminder.
- **Phone screen preview + activity log:** **Snap Screen** presses PrintScreen, pulls the new screenshot over raw MTP, and previews `latest.png` (with width/height, size, and timestamp). **Open Image** opens it in your default viewer. Preview uses Pillow if it happens to be installed, otherwise Tk's built-in image support and a Windows PowerShell conversion fallback for JPEG screenshots - no `pip install` required.
- **Safety:** actions run in a background worker so the window stays responsive; one fresh USB handle is opened/closed per action; patterns require a confirmation dialog, send exactly **one** attempt, and are **never auto-retried**. All the same MTP/Charging-only/lock-screen caveats apply: if the phone is Charging only, HID input still works but MTP confirmation and Snap Screen cannot. On AFU phones that keep MTP storage visible while locked, `Unlock confirmed` only means storage is exposed - verify with **Snap Screen**.

---

## Fastest Method: Let a Vision-Capable AI Agent Do It for You

Instead of manually guessing menu positions on your phone brand's Settings layout, hand this repo to any **vision-capable AI coding agent** (one that can run terminal commands and view image files):

1. Clone or download this repository and open it in your AI agent.
2. Copy the prompt from **[`AI_AGENT_PROMPT.md`](./AI_AGENT_PROMPT.md)**, fill in your phone's lock screen password/PIN and phone model, and paste it to the AI agent.
3. The AI agent will:
   - Run `python phone_bridge.py unlock <your_password>`
   - Run `python phone_bridge.py do meta+i` and inspect `latest.png`
   - Visually navigate your exact OEM Settings (**About phone → Build number ×8 → confirm password → System → Developer options → USB debugging → OK**)
   - Run `python phone_bridge.py approve-rsa` to check **Always allow from this computer** and click **Allow**
   - Launch **`scrcpy`** so your live phone screen pops up on your computer!

---

## Manual Step-by-Step Guide (No AI Required)

### Step 1: Detect your phone
```bash
python phone_bridge.py list
```
Look for the line marked `<-- likely Android` (e.g. `VID=0x0E8D PID=0x2008`). `phone_bridge.py` auto-detects it, or you can pass `--vid 0x0E8D --pid 0x2008` explicitly.

### Step 2: Unlock your phone

**For PIN or Password (default touchscreen unlock):**
```bash
python phone_bridge.py unlock YOUR_PASSWORD_OR_PIN
# optionally confirm unlock through MTP (File transfer mode):
python phone_bridge.py unlock YOUR_PASSWORD_OR_PIN --wait
```
> **How it works:** Registers virtual System Wake + absolute touchscreen + keyboard HIDs in one session → sends System Wake → swipes up (`0.5, 0.82 → 0.5, 0.22`) → waits for the lock-screen prompt → types your PIN/password → presses `Enter`.
>
> - Password/PIN typing supports **all printable US-ASCII characters** on a **US-QWERTY** layout, including uppercase and symbols such as `@ _ ! ~ { } [ ] ? + =`.
> - Add `--no-enter` if your phone auto-confirms the PIN and you don't want a final `Enter` keypress.
> - Add `--wait` to confirm through MTP when the phone is in File transfer mode: it sends the unlock input, then waits up to `--wait-timeout SECONDS` (default 10) for storage to appear. `Unlock unconfirmed` means MTP did not confirm — not necessarily a wrong credential (still locked, asleep, Charging only, or USB blocked). On phones that keep MTP storage visible while locked (AFU), `Unlock confirmed` can appear even if the credential was wrong; check `snap`/the screen.
> - Add `--legacy` to use the old keyboard-only `Space` → `Space` → `Backspace × 12` → type → `Enter` sequence (on the test phone this works when the lock screen is already awake; prefer the default touchscreen flow from a screen-off phone).
> - This command types your existing credential or draws your pattern; it does not bypass the lock screen. Whether lock-screen screenshots work depends on the OEM/Android version and boot state.

**For Pattern Lock (3×3 grid) — Calibrated Absolute Touchscreen:**
```bash
python phone_bridge.py pattern 1235789 --grid-profile pattern_grid.json
# optionally confirm unlock through MTP:
python phone_bridge.py pattern 1235789 --grid-profile pattern_grid.json --wait
# or pass bounds directly (example verified on CMF Phone 1 portrait):
python phone_bridge.py pattern 1235789 --grid 0.10,0.456,0.90,0.83
```
> **How it works:** Registers virtual System Wake + absolute touchscreen HIDs in one session → sends System Wake → swipes up → waits for the lock-screen bouncer → draws the pattern as one continuous finger-down/move/finger-up gesture between the 3×3 dot centers → unregisters. Pattern input is digits `1–9` in row-major order (`1 2 3 / 4 5 6 / 7 8 9`) using 4–9 unique dots. It sends **one attempt per command** — there is no automatic retry. Start from a locked, screen-off phone; the initial swipe-up is designed to reveal the pattern bouncer and could touch grid dots if the pattern screen is already visible. If the pattern grid animates in slowly and the drawn line starts partway through, increase the bouncer wait with `--bouncer-delay-ms` (default: 900 ms for `unlock`, 1500 ms for `pattern`).
>
> - **Calibrate first:** The default portrait bounds `0,0.41,1,0.86` are an **uncalibrated AOSP-style approximation**, and the command prints a warning when it uses them. Grid bounds are normalized `x0,y0,x1,y1` coordinates of the top-left and bottom-right corners of the 3×3 dot **square** (each dot is at the center of its 1/3 cell). On a phone with a working display:
>   1. Temporarily set a known test pattern (e.g., `1235789`).
>   2. Observe/measure the 3×3 dot grid on the lock screen (a photo helps): estimate the square's left, top, right, and bottom bounds as fractions of the screen, e.g. x centers = `x0 + (col + 0.5) / 3 × (x1 - x0)` and y centers = `y0 + (row + 0.5) / 3 × (y1 - y0)`. For example, on the CMF Phone 1 portrait test screen the dots measured near x `0.233 / 0.500 / 0.767` and y `0.518 / 0.643 / 0.767`, giving verified bounds `0.10,0.456,0.90,0.83`.
>   3. Verify the bounds **without drawing a pattern**: show the pattern grid, then send one single-dot hold at a time, e.g. `python phone_bridge.py swipe 0.5 0.643 0.5 0.643 1200` for the center dot. Each hold should highlight only that dot. A sub-4-dot touch is not a pattern attempt, but still lift and check one dot at a time before trying the full pattern.
>   4. Save the verified bounds as a JSON profile and pass it explicitly:
>      ```json
>      {"grid": [x0, y0, x1, y1]}
>      ```
>      Example verified profile: `{"grid": [0.10, 0.456, 0.90, 0.83]}`.
>   5. Use `--grid-profile FILE` (or `--grid x0,y0,x1,y1`) for that phone. Only rely on bounds you verified on a visible screen, and do not auto-retry full patterns because Android limits pattern attempts.
> - Whether the lock screen can be screenshotted before unlock depends on the OEM/Android version and boot state (the CMF Phone 1 test unit allows it in AFU File transfer mode; many other devices block it as `FLAG_SECURE`). This command types your existing credential or draws your pattern; it does not bypass the lock screen.

**For Pattern Lock (3×3 grid) — Interactive AOA Mouse Mode fallback** *(inspired by `u/InsaneNutter`)*:
```bash
python phone_bridge.py aim
```
Controls:
- `w` / `a` / `s` / `d` — move cursor up / left / down / right
- `q` / `e` / `z` / `c` — move diagonally
- `space` — toggle left mouse button **PRESS / RELEASE** (to drag your pattern)
- `u` — swipe up to reveal the pattern grid
- `k` — wake screen (`Space` keypress)
- `+` / `-` — adjust cursor step size (default `25px`)
- `x` — quit cleanly

### Step 3: Open Android Settings and take a live screenshot
```bash
python phone_bridge.py do meta+i sleep:1.2
```
Open **`latest.png`** in the current folder — you can now **see your phone's screen**!

### Step 4: Navigate to Build Number & enable Developer Options
Use `do` to send keyboard navigation keys and immediately capture a fresh `latest.png`:

```bash
# Example: scroll to the bottom of Settings (About phone)
python phone_bridge.py do tab*2 down*25

# Open the highlighted item
python phone_bridge.py do enter sleep:0.8

# Tap Build number 8 times and confirm your lock screen password
python phone_bridge.py do tab down enter*8 sleep:1.2 text:YOUR_PASSWORD enter sleep:1.0
```
Open `latest.png` after each step until you see **"You are now a developer!"**.

### Step 5: Turn on USB Debugging
Navigate to **Settings → System → Developer options → USB debugging**:
```bash
# Example: toggle USB debugging ON (opens the "Allow USB debugging?" dialog)
python phone_bridge.py do down*7 enter sleep:0.8
```
Once `latest.png` shows the **"Allow USB debugging?"** confirmation dialog, use **`keys`** (not `do`, because USB will re-enumerate with ADB enabled right when you click OK):
```bash
python phone_bridge.py keys tab right enter
```
Check that ADB now sees your phone:
```bash
adb devices -l
# Expected: <SERIAL>   unauthorized
```

### Step 6: Approve the RSA "Allow USB debugging?" popup
```bash
python phone_bridge.py approve-rsa
```
This automatically:
1. Runs `adb start-server` (triggers the RSA prompt on the phone).
2. Runs `adb kill-server` (releases the USB handle so `libusb` can open the new MTP+ADB PID while the RSA dialog stays on screen).
3. Sends `tab` → `up` → `space` (checks *Always allow from this computer*) → `down` → `right` → `enter` (*Allow*).
4. Runs `adb devices -l` — your phone should now show **`device`**!

### Step 7: Launch `scrcpy` and back up your data!
```bash
scrcpy
```
Your dead-screen phone is now **live on your monitor** with full mouse & keyboard control! You can also back up everything at full USB speed with `adb pull`:
```bash
adb pull -a /storage/emulated/0/DCIM/Camera ./backup/Camera
adb pull -a /storage/emulated/0/Pictures/Screenshots ./backup/Screenshots
```

---

## Command Reference

| Command | Description |
|---|---|
| `python phone_bridge.py list` | List connected USB devices (`VID:PID`) and show detected `libusb` path |
| `python phone_bridge.py gui` | Open the desktop GUI (same as `python phone_bridge_gui.py`, or double-click `start_gui.bat` on Windows) |
| `python phone_bridge.py wake` | Send only the AOA HID System Wake key (wakes screen without toggling power or typing) |
| `python phone_bridge.py tap <x> <y>` | Tap a normalized screen coordinate (`0..1`) with the absolute touchscreen |
| `python phone_bridge.py swipe <x0> <y0> <x1> <y1> [ms]` | Drag between normalized screen coordinates with the absolute touchscreen (default 280 ms) |
| `python phone_bridge.py unlock <pw> [--wait] [--wait-timeout SECONDS]` | Default unlock: System Wake → touchscreen swipe-up → type PIN/password → Enter (`--no-enter`, `--legacy`; `--wait` polls MTP after sending input) |
| `python phone_bridge.py pattern <digits> [--grid x0,y0,x1,y1] [--grid-profile FILE] [--bouncer-delay-ms MS] [--wait] [--wait-timeout SECONDS]` | Draw one calibrated 3×3 pattern: System Wake → touchscreen swipe-up → continuous drag (warns if using uncalibrated default grid; no auto-retry; `--wait` confirms via MTP) |
| `python phone_bridge.py aim [step]` | Interactive AOA HID mouse mode (`wasd`/`qezc`/`space`) for pattern locks (fallback) |
| `python phone_bridge.py snap` | Press `PrintScreen` over AOA HID and pull the new screenshot to `latest.png` |
| `python phone_bridge.py do <tokens...>` | Send keys/text, press `PrintScreen`, and pull `latest.png` |
| `python phone_bridge.py keys <tokens...>` | Send raw AOA HID keys only (no MTP screenshot pull) |
| `python phone_bridge.py approve-rsa` | Trigger RSA dialog, release ADB, check *Always allow* + click *Allow*, verify `adb devices` |

### Supported Key Tokens
- Single keys: `enter`, `esc`, `tab`, `space`, `backspace`, `up`, `down`, `left`, `right`, `home`, `end`, `pgup`, `pgdn`, `prtsc`
- Combos: `meta+i` (Settings), `meta+enter` (Home), `shift+tab`, `ctrl+a`
- Repeats: `down*25`, `tab*4`, `enter*8`, `backspace*12`
- Typing text: `text:hello`, `text:Ab1!@_~{}` (all printable US-ASCII characters on US-QWERTY; unsupported characters raise an error)
- Pauses: `sleep:1.0`

---

## Troubleshooting & Hard-Won Gotchas

- **`No new screenshot saved!`:** The display may be asleep, or the foreground screen may be `FLAG_SECURE` (some apps/password prompts, and some OEM lock screens). Wake it first (`wake`), then try `do meta+enter sleep:0.5 meta+i` to escape a secure screen back to Settings. The bridge scans both plural and singular `Screenshot(s)` folders under `Pictures` and `DCIM`. The GUI's **Snap Screen** button does the same thing; check MTP storage is actually exposed (Charging-only mode cannot take MTP screenshots).
- **Plain `scrcpy --otg` picks your laptop webcam instead of your phone:** Always pass `-s <serial>` to `scrcpy --otg`, or use `phone_bridge.py` directly.
- **`Could not open USB device` during RSA approval:** `adb.exe` holds an exclusive handle on the ADB interface while running. That's why `approve-rsa` runs `adb kill-server` right before sending the AOA HID keys (the RSA dialog remains on screen after `adb kill-server`).
- **Focus resets between `phone_bridge.py` runs:** Unregistering the virtual HID keyboard causes Android to clear focus. Always combine your navigation + `enter` in the **same** `do` command (e.g., `do tab*2 down*25 enter`).
- **Settings Search doesn't find "Build number":** Some OEMs (like Nothing OS) don't index `Build number` in Settings Search. Navigate via **Settings → About phone → Software info / OS banner → Build number** instead.
- **Pattern command misses dots or phone is locked out:** The default pattern grid is only an uncalibrated portrait approximation. Calibrate `--grid` / `--grid-profile` on a phone with a working display and use one attempt per command; repeated wrong patterns count toward Android's pattern lockout.
- **`--wait` prints `Unlock unconfirmed`:** MTP storage did not appear within the timeout. This does **not** prove the password/PIN/pattern was wrong: the phone may still be locked, the screen asleep, or USB set to **Charging only** / blocked by the device (also expected on BFU/Samsung/Pixel restrictions). Switch USB mode to File transfer and retry `snap`/`do`, or check the phone directly. Charging-only phones never expose MTP, so `--wait` can't confirm unlock there; the unlock input itself may still have worked. Conversely, `Unlock confirmed` does not guarantee the keyguard was dismissed on AFU phones that keep MTP storage exposed while locked — verify with `snap`.
- **Black screen in `scrcpy` on Hidden Apps / Banking Apps:** That is Android's `FLAG_SECURE` working as intended. You can still type your password blindly into the black `scrcpy` window and press `Enter` to unlock it.

---

## License

MIT — use freely to rescue your phone and help others do the same.
