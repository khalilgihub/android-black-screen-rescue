# Copy-Paste Prompt for Vision-Capable AI Agents

Paste this into any vision-capable AI coding agent (Antigravity, Claude Code, Cursor, Gemini CLI, Codex, etc.) opened in this repository folder. Fill in the `[BRACKETS]` first.

---

```text
My Android phone ([PHONE MODEL, e.g. CMF Phone 1 / Samsung / Xiaomi]) has a completely black/broken screen, and USB Debugging (ADB) is OFF.
It is plugged into my computer over USB (with WinUSB bound via Zadig on Windows), and my lock screen password/PIN is: [YOUR_PASSWORD_OR_PIN].

Please use `phone_bridge.py` in this folder to:
1. Run `python phone_bridge.py list` to verify the phone is detected over USB.
2. Unlock the phone using `python phone_bridge.py unlock [YOUR_PASSWORD_OR_PIN]`.
   - This wakes the screen, performs an absolute touchscreen swipe-up, waits for the lock-screen prompt, types your PIN/password (supports printable US-ASCII, including uppercase and symbols such as `@ _ ! ~ { }`), and presses Enter.
   - Use `--no-enter` if your phone auto-confirms the PIN, or `--legacy` to use the old keyboard-only Space/Space/Backspace unlock sequence (use legacy with the lock screen already awake; prefer the default touchscreen flow from a screen-off phone).
   - Add `--wait` (default timeout 10 s, override with `--wait-timeout SECONDS`) to confirm unlock through MTP when the phone is in File transfer mode. It sends the credential/pattern, then polls MTP storage. `Unlock unconfirmed` is not proof of a wrong credential - it can mean still locked, asleep, Charging only mode, or OEM USB blocking. If USB re-enumerates, `--wait` reopens the same device or the sole Android MTP device; it fails clearly if multiple match.
   - On AFU phones that keep MTP storage visible while locked (like the CMF Phone 1 test unit), `Unlock confirmed` only means storage is exposed, not that the keyguard was dismissed - verify with `snap` / `latest.png`. Whether the lock screen itself can be screenshotted varies by OEM/Android version; many block it as `FLAG_SECURE`.
   - For a 3×3 pattern lock, use `python phone_bridge.py pattern <digits> --grid-profile <verified-profile.json>` (or `--grid x0,y0,x1,y1`, add `--wait` to confirm via MTP) instead. The default grid is uncalibrated and warns; do not guess or auto-retry because Android limits pattern attempts. Calibrate the grid on a visible screen first (verified CMF Phone 1 portrait example: `0.10,0.456,0.90,0.83`; verify single-dot holds before one full attempt, and start from screen-off). If the bouncer/grid animation is slow and the line starts partway through, increase the wait with `--bouncer-delay-ms` (e.g., `2000`). The interactive `python phone_bridge.py aim` mouse mode remains a fallback.
3. Open Android Settings and capture a live screenshot using:
   `python phone_bridge.py do meta+i sleep:1.2`
4. Read `latest.png` after EVERY step so you can see the exact screen state and focus highlight before sending the next keys.
   - Remember: unregistering HID between runs clears keyboard focus, so always combine focus movement + `enter` in the SAME `do` command (e.g. `do tab*2 down*25 enter`).
   - If `PrintScreen` fails with "No new screenshot saved", the screen may be asleep or on a `FLAG_SECURE` screen - send `wake` or `do meta+enter sleep:0.5 meta+i` to recover. Also check USB is in File transfer (MTP) mode; the bridge scans both `Screenshot` and `Screenshots` folders under `Pictures`/`DCIM`.
5. Navigate to **About phone → Build number** (or Software info → Build number), tap it 8 times, and confirm with `[YOUR_PASSWORD_OR_PIN]` until `latest.png` shows "You are now a developer!".
6. Navigate to **System → Developer options → USB debugging**, toggle it ON, and confirm the **"Allow USB debugging?"** popup using `python phone_bridge.py keys tab right enter` (use `keys`, not `do`, because USB will re-enumerate into ADB mode).
7. Run `adb devices -l`. If the device shows `unauthorized`, run `python phone_bridge.py approve-rsa` (which triggers the RSA prompt, kills adb so libusb can open the device, checks "Always allow from this computer", clicks Allow, and re-checks `adb devices -l`).
8. Once `adb devices -l` shows `device`, launch `scrcpy` so I can see and control my phone live on my computer!
```
