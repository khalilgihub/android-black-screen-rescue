# Detailed Implementation Plan — AOA HID Absolute Touchscreen + Easier Pre-Unlock

## 1. Goal

Make the blind pre-unlock phase predictable by adding an **AOA HID absolute touchscreen** to `phone_bridge.py`, while keeping all existing commands working.

Target flow:

```text
Wake (System Wake key)
  → absolute touchscreen swipe up
  → wait for PIN/password/pattern bouncer
  → type PIN/password + Enter   OR   draw pattern by absolute touch
  → optionally wait for MTP storage to confirm unlock
```

Non-goals:

- No lock-screen screenshots or mirroring. `FLAG_SECURE` stays untouched.
- No bypassing PIN/pattern/password, BFU, Samsung USB blocking, or Pixel Advanced Protection.
- No brute-force or automatic retry loops.
- No GUI at plan time (added later in `phone_bridge_gui.py` / `gui_backend.py`; this plan covers the touchscreen/pattern engine).

Assumptions:

- Python stdlib only + existing `libusb` binding.
- Existing `list`, `unlock`, `aim`, `keys`, `snap`, `do`, `approve-rsa` remain backward compatible.
- Hardware behavior cannot be verified in this environment; the plan includes explicit on-device test gates.

---

## 2. Current code touchpoints

All changes center on `phone_bridge.py`:

| Current area | Lines | Planned change |
|---|---:|---|
| `KEYBOARD_REPORT_DESC`, `MOUSE_REPORT_DESC` | ~45–99 | Add touchscreen and System Wake descriptors |
| `KEY_MAP` | ~106–136 | Expand to full printable ASCII with shifted symbols |
| `PhoneBridge._ctrl` | ~347–352 | Reuse for HID; optionally add IN transfer only for diagnostics |
| `PhoneBridge.send_keys` | ~354–407 | Refactor registration into shared HID helper |
| `PhoneBridge.run_aim_mode` | ~409–505 | Keep as fallback; update mouse HID ID if needed |
| MTP methods | ~507–659 | Add lightweight storage probe and reconnect/poll support |
| `main()` CLI | ~666–732 | Add new commands/flags for wake, tap, swipe, pattern, wait |

Docs to update:

- `README.md` — new commands, limitations, calibration, and required phone settings.
- `AI_AGENT_PROMPT.md` — updated unlock instructions and capabilities.

Untracked audit/research files (`AUDIT_BASELINE.md`, `BUG_AUDIT_PROMPT.md`, images) stay untouched.

---

## 3. Technical design

### 3.1 HID device layer

Create a small reusable `HidSession` helper inside `phone_bridge.py`:

- `register(hid_id, descriptor)`
- `send(hid_id, report_bytes)`
- `close()` — best-effort neutral report and unregister every registered HID
- Context-manager support

Fixed HID IDs:

| ID | Device | Descriptor |
|---:|---|---|
| 1 | Keyboard | Existing `KEYBOARD_REPORT_DESC` |
| 2 | Absolute touchscreen | New `TOUCHSCREEN_REPORT_DESC` |
| 3 | System control | New `SYSTEM_REPORT_DESC` (Wake) |
| 4 | Legacy mouse | Existing `MOUSE_REPORT_DESC` for `aim` fallback |

Behavior:

- Register only the HIDs needed for the current command.
- Keep one startup delay after registration (currently `1.2s` in `send_keys`, proven in live testing; make it a named constant).
- Always send a neutral/up report and unregister IDs in `finally`, even on exception.

### 3.2 Touchscreen descriptor and report format

Start with a simple single-touch absolute digitizer modeled on AOSP `webaoa`:

- Usage Page: Digitizers (`0x0D`), Usage: Touch Screen (`0x04`)
- Finger logical collection with:
  - Tip Switch (`0x42`)
  - In Range (`0x32`)
  - Absolute X and Y, 16-bit, logical range `0..32767`

5-byte input report:

```text
byte 0: flags   (0b11 = touching, 0b00 = lifted)
byte 1: x low
byte 2: x high
byte 3: y low
byte 4: y high
```

Rules:

- Never omit the explicit finger-up report.
- On touch-down, send down report, short settle delay (~40 ms), then movement reports.
- Coordinates are normalized `0.0..1.0` and converted to `0..32767`, with clamping. This keeps all commands resolution-independent.
- Initial orientation support: portrait (`rotation=0`). Add an optional rotation setting for landscape/tablets, but do not auto-detect.
- If hardware testing shows the target classifies the device incorrectly or ignores single-touch reports, fallback descriptor is a fixed-slot multi-touch descriptor with `Contact ID` and explicit `Tip=0` lift report.

### 3.3 System Wake descriptor

Separate HID ID 3:

- Usage Page: Generic Desktop (`0x01`)
- Usage: System Control (`0x80`)
- Usage: Wake (`0x83`)
- 1-bit Input (Data, Variable, Relative), padded to a byte

Send:

1. `0x01` press
2. ~50 ms delay
3. `0x00` release

This maps to Android `KEYCODE_WAKEUP`; unlike Power it does not toggle the screen off, and unlike Space it does not type anything.

### 3.4 Touch primitives

Add pure helper functions and `PhoneBridge` methods:

- `build_touch_report(down, x, y)` — pure function; easy to unit test.
- `build_wake_report(pressed)` — pure function.
- `normalize_to_raw(value)` — clamp and scale.
- `interpolate_line(x0, y0, x1, y1, steps, duration_ms)` — generate evenly timed touch points.
- `PhoneBridge.send_wake()`
- `PhoneBridge.touch_tap(x, y)`
- `PhoneBridge.touch_swipe(x0, y0, x1, y1, duration_ms=280)`
- `PhoneBridge.draw_pattern(digits, grid_bounds)`

Default swipe-up gesture:

```text
start: (0.50, 0.82)   # not the extreme bottom edge, avoids gesture-nav conflicts
end:   (0.50, 0.22)
duration: ~280 ms
steps: 12–15
```

Swipe coordinates and timings should be overrideable via configuration if an OEM needs adjustment.

### 3.5 Pattern geometry

Pattern input format: digits `1–9`, row-major:

```text
1 2 3
4 5 6
7 8 9
```

Example: `1235789`.

Grid bounds are normalized screen coordinates:

```text
x0, y0 = top-left of the 3×3 square
x1, y1 = bottom-right of the 3×3 square
```

Cell center for column `c` and row `r`:

```text
x = x0 + (c + 0.5) / 3 * (x1 - x0)
y = y0 + (r + 0.5) / 3 * (y1 - y0)
```

AOSP basis:

- `LockPatternView` uses a 3×3 square; centers are derived from `squareWidth` / `squareHeight`.
- Current AOSP keyguard layout constrains the view to a 1:1 square with bottom bias.

Default handling:

- Ship an AOSP-style portrait approximation only as an initial default, clearly printed as uncalibrated.
- Support explicit `--grid x0,y0,x1,y1` and/or optional JSON profile.
- Never auto-retry a failed pattern.
- Add per-device calibrated profile only after hardware verification.

Drawing behavior:

1. Touch down on first dot center, wait ~30 ms.
2. Move along line to each next dot, ~50–70 ms per segment.
3. Brief hold (~20–30 ms) at each dot.
4. Explicit finger-up at final dot.
5. Wait briefly, then optionally MTP-poll.

### 3.6 Keyboard coverage

Refactor the character map from a simple usage dictionary to:

```text
char → (HID usage, modifier)
```

Add all printable US-layout ASCII symbols, including:

- Direct keys: hyphen, equals, brackets, backslash, semicolon, apostrophe, backtick, comma, period, slash.
- Shifted keys: `! @ # $ % ^ & * ( ) _ + { } | : " < > ? ~`
- Existing letters/digits/space behavior preserved.

Rules:

- Unsupported characters raise a clear error instead of `KeyError`.
- Document US/QWERTY layout assumption.
- Keep password out of logs.
- Optional improvement: accept credential from stdin/prompt instead of argv to reduce process-list exposure.

### 3.7 New unlock pipeline

New default `unlock` flow:

1. If `--wait` is enabled, optionally probe MTP first to detect “already unlocked” and skip input.
2. Register keyboard + touchscreen + system wake HIDs.
3. Send System Wake; wait ~0.5 s.
4. Send absolute swipe-up; wait ~0.9 s for bouncer animation.
5. Type credential using expanded keyboard map; wait briefly.
6. Press Enter unless `--no-enter` is given.
7. Unregister HIDs.
8. If `--wait`, poll MTP up to timeout and report result.

Keep old behavior available:

```text
unlock --legacy <password>
```

Legacy flow remains the current Space/Space/Backspace×12/type/Enter sequence.

### 3.8 MTP unlock confirmation

Add two layers:

1. **Lightweight probe** — `probe_mtp_storage()`:
   - Claim interface if needed.
   - `OpenSession(1)` (accept already-open).
   - `GetStorageIDs`.
   - Return list of storage IDs or `None`.
   - Always release/close best-effort.

2. **Wait loop** — `wait_for_unlock(timeout)`:
   - Poll every ~0.5 s.
   - Re-probe on the same handle.
   - If USB errors/device disappearance suggest re-enumeration:
     - Release MTP/interface.
     - Reopen same VID/PID.
     - If VID/PID changed and user did not pin device explicitly, scan known Android devices with MTP endpoints; if multiple matches, fail clearly instead of picking one.
   - Return one of:
     - `confirmed` — storage appeared
     - `timeout` — not confirmed; mention wrong credential / still locked / Charging only / USB blocked
     - `error` — USB/device error

Important: MTP timeout is **not proof of wrong password**, because Charging-only phones never expose MTP.

---

## 4. CLI additions

Keep existing positional command style.

| Command | Purpose | Example |
|---|---|---|
| `wake` | Send System Wake only | `python phone_bridge.py wake` |
| `tap` | Tap normalized screen coordinate | `python phone_bridge.py tap 0.5 0.5` |
| `swipe` | Absolute touch drag | `python phone_bridge.py swipe 0.5 0.82 0.5 0.22 280` |
| `unlock` | New touch-screen-first unlock | `python phone_bridge.py unlock 1234 --wait` |
| `unlock --legacy` | Old Space-based sequence | `python phone_bridge.py unlock 1234 --legacy` |
| `pattern` | Draw pattern | `python phone_bridge.py pattern 1235789 --grid 0,0.41,1,0.86 --wait` |

Add global flags:

- `--wait` — poll MTP after unlock/pattern.
- `--wait-timeout SECONDS` — default 10.
- `--legacy` — use old unlock sequence.
- `--no-enter` — do not send final Enter (useful for auto-confirm PIN devices).
- `--grid x0,y0,x1,y1` — normalized pattern bounds.
- `--touch-delay-ms`, `--bouncer-delay-ms` — optional tuning only if needed.

Test CLI argument parsing explicitly because `args` currently uses `nargs="*"`.

---

## 5. Implementation phases

### Phase 1 — HID helper refactor + System Wake

Tasks:

- Add `HidSession` helper and HID ID constants.
- Add `SYSTEM_REPORT_DESC` and `send_wake()`.
- Add `wake` command and unit tests with mocked `_ctrl`.
- Refactor only as much of `send_keys` as needed to share registration helpers.
- Keep existing command behavior unchanged.

Acceptance:

- Unit tests confirm register/wake press/wake release/unregister sequence.
- On visible phone: screen off → `wake` turns screen on; repeated `wake` never turns it off.
- Existing `keys` command still works.

---

### Phase 2 — Absolute touchscreen primitives

Tasks:

- Add `TOUCHSCREEN_REPORT_DESC`, report builders, coordinate conversion.
- Add `touch_tap` and `touch_swipe`.
- Add `tap` and `swipe` commands for testing/calibration.
- Implement explicit touch-up cleanup in `finally`.

Acceptance:

- Unit tests verify report bytes, clamping, interpolation point count, and down/move/up ordering.
- On visible/unlocked phone:
  - `tap 0.5 0.5` visibly taps screen center.
  - `swipe` performs a finger-like drag.
  - No stuck/ghost touch after command exits.
- If descriptor is not recognized, test fixed-slot MT fallback before moving on.

**Hardware gate:** do not wire this into `unlock` until touchscreen basics are verified on at least one real phone.

---

### Phase 3 — New `unlock` flow + full keyboard symbols

Tasks:

- Expand keyboard character map to printable ASCII.
- Implement `unlock` sequence: wake → swipe-up → bouncer wait → text → Enter.
- Keep `--legacy`.
- Add `--no-enter`.
- Update `README.md` and `AI_AGENT_PROMPT.md`.

Acceptance:

- Unit tests verify symbol mapping (`@`, `_`, `!`, `~`, braces, etc.).
- Mock test verifies full call order and cleanup.
- On test phone with PIN/password:
  - Screen off → `unlock PIN` unlocks reliably.
  - Password with uppercase + symbols works.
  - `unlock --legacy` still works.
- Verify lock screen still cannot be captured; no attempt made to bypass it.

---

### Phase 4 — Pattern unlock with calibration

Tasks:

- Add pattern parser, grid-center math, continuous drag drawing.
- Add `--grid` and optional JSON config/profile.
- Add `pattern` command with warning if using uncalibrated default.
- Document calibration procedure using a phone with working screen.
- Ensure no automatic retries.

Acceptance:

- Unit tests verify digit validation, geometry, ordering, and explicit lift.
- On a visible test phone with a temporary pattern:
  - Calibrate grid bounds.
  - `pattern 1235789` unlocks.
  - Confirm same sequence does not accidentally trigger unrelated gestures.
- On black-screen test phone: only run after calibration/profile is verified.

---

### Phase 5 — MTP unlock confirmation

Tasks:

- Add `probe_mtp_storage()` and `wait_for_unlock(timeout)`.
- Add reconnect logic for USB re-enumeration.
- Wire `--wait` into `unlock` and `pattern`.
- Optional: pre-check “already unlocked” when `--wait` is supplied.
- Add clear messages for Charging only / unconfirmed.

Acceptance:

- Unit tests with mocked MTP commands:
  - locked/no storage → timeout message
  - storage appears after N polls → confirmed
  - USB error → reconnect attempt
- On test phone in File Transfer mode:
  - Locked phone → `unlock PIN --wait` prints confirmed only after storage appears.
  - Charging-only mode → unlock may succeed but status is reported as unconfirmed, not failed.

---

### Phase 6 — Documentation, hardening, final verification

Tasks:

- Update limitations and troubleshooting in README:
  - FLAG_SECURE still blocks screenshots.
  - Samsung One UI 7+ USB blocking and Pixel Advanced Protection.
  - BFU behavior.
  - Charging-only ambiguity.
  - Pattern calibration warning.
- Run full mock test suite.
- Complete hardware verification checklist.
- Review diffs for no accidental changes to audit files or existing command behavior.

---

## 6. Test plan

### Automated tests (no phone needed)

Use stdlib `unittest` with a fake libusb/control-transfer recorder:

1. HID registration, report sending, unregistration, and cleanup on exception.
2. System wake press/release bytes.
3. Touch down/move/up report bytes and explicit up.
4. Normalized coordinate conversion and clamping.
5. Swipe interpolation timing/steps.
6. Pattern digit validation and 3×3 center calculation.
7. Full-text keyboard mapping for all printable ASCII.
8. `unlock` mock sequence and `--legacy` sequence.
9. MTP probe/wait logic and timeout/error branches.

### Hardware verification checklist

Run first on a phone with a working display, then on the CMF/black-screen setup:

- [ ] AOA HID touchscreen is recognized as a touchscreen, not mouse/pointer.
- [ ] Tap at `(0.5, 0.5)` lands at screen center.
- [ ] Swipe-up opens lock screen bouncer.
- [ ] System Wake wakes screen without typing or toggling off.
- [ ] PIN/password unlock works with symbols and uppercase.
- [ ] `--legacy` still works.
- [ ] Pattern calibration and draw works on visible screen.
- [ ] `--wait` detects MTP unlock in File Transfer mode.
- [ ] Charging-only mode reports unconfirmed correctly.
- [ ] No stuck touches or keys after failure/Ctrl+C.
- [ ] Behavior documented for Samsung/Pixel USB-while-locked restrictions.
- [ ] Lock screen still produces no screenshot, as expected.

---

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Touchscreen descriptor ignored or classified as mouse | Test early on unlocked phone; fallback to fixed-slot multi-touch descriptor |
| Coordinates rotated or offset | Normalized coordinates, explicit rotation setting, portrait first |
| Swipe starts in gesture-nav area | Start at ~82% height, center X; make swipe bounds configurable |
| Bouncer animation timing differs by phone | Named delay constants + CLI/config override |
| Phone re-enumerates USB after unlock | MTP wait loop reopens device; don’t hold stale handle |
| MTP unavailable in Charging only | Treat as “unconfirmed”, never as wrong credential |
| Pattern grid differs by OEM | Configurable grid; calibrated profile only; no auto-retries |
| Wrong pattern attempts / lockout | Single explicit attempt per command; warning in docs |
| Password exposed in command line | Keep out of logs; optionally add prompt/stdin input later |
| Existing commands regress | Keep legacy path; mock tests; phased commits |

---

## 8. Suggested commit sequence

1. `Add AOA HID System Wake and reusable HID registration`
2. `Add AOA HID absolute touchscreen primitives`
3. `Use touch swipe-up for unlock and support full ASCII passwords`
4. `Add calibrated absolute pattern drawing`
5. `Add MTP-based unlock confirmation polling`
6. `Document touchscreen unlock flow and hardware limitations`

---

## 9. Definition of done

The feature is complete when:

- New `unlock` uses System Wake + touch swipe-up + keyboard entry by default.
- `aim` and `unlock --legacy` remain available as fallbacks.
- Pattern drawing works after grid calibration.
- `--wait` can confirm unlock through MTP when File Transfer mode is available.
- Full automated mock tests pass without a phone.
- README and `AI_AGENT_PROMPT.md` accurately describe the new flow and limitations.
- No lock-screen security boundary is bypassed or misrepresented.
