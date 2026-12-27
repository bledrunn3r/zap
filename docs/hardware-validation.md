# Hardware validation

Status of the P0 feasibility gate and physical acceptance tests. Only results
actually observed are recorded here; everything else is marked **PENDING**.

## Environment (detected 2026-12-27)

| Item | Value |
|---|---|
| Host | Mac Studio, Apple Silicon (arm64), macOS 26.4.1 (25E253) |
| m1ddc | 1.3.4 (Homebrew, `/opt/homebrew/bin/m1ddc`) — https://github.com/waydabber/m1ddc |
| Python | 3.12.13 (Homebrew) used for the venv |
| Monitor | **Dell U4919DW** (the original spec said U4924DW), AN serial (redacted; the examples below use the placeholder `ABC1234`), 5120×1440 @ 60 Hz |
| DDC/CI | Enabled (reads and writes work) |

### Cabling (as reported by the owner, 2026-12-27)

| Device | Monitor port | VCP 0x60 value | Status |
|---|---|---|---|
| Mac Studio | DisplayPort | 15 (0x0F) | **verified** (readback + visible) |
| Dell laptop (via dock) | USB-C | 27 (0x1B) | **verified** (readback + visible) |
| PS5 | HDMI 1 (planned) | 17 (0x11) assumed | **PENDING**, not connected yet |

This differs from the spec's proposed cabling (dock→DP, Mac→USB-C). The
configuration, not the code, carries the mapping.

## m1ddc findings

- Selector: `display serial=ABC1234` works. Without a selector, m1ddc may pick
  an unreadable DDC service (`display list all` shows `[1] EDID not readable`),
  and `get input` fails with `DDC communication failure`. ZAP always passes the
  configured selector and checks that it matches exactly one display.
- Values are passed in **decimal**.
- `get input` returns `0x0F00 | input` (3855 for DP, 3867 for USB-C). ZAP
  compares the low byte only.
- `get input` works **while the Mac input is inactive** (read 27 while the
  laptop was displayed).
- `-v` combined with `display serial=...` fails with `Invalid command` (m1ddc bug).
- `set input abc` writes **0** and exits 0: m1ddc does not validate values.
  ZAP validates (integer 1..255) before calling it. (Observed once during
  testing on 2026-12-27; the monitor ignored 0 and stayed on DP.)
- `max input` returns 14, which is meaningless; not used.
- Typical durations: `get input` ~210 ms, `set input` ~160 ms,
  `display list detailed` ~35 ms.

## Feasibility gate (P0)

| # | Test | Result |
|---|---|---|
| 1 | Mac input active: enumerate, read current input | **PASS** — 1 display, readback 15 |
| 2a | Mac → Dell laptop (27), return to Mac after 5 s, script independent of the screen | **PASS** — rc 0, readback 27 then 15; owner saw the laptop screen, then the Mac came back without OSD |
| 2b | Mac → PS5 (HDMI) and back | **PENDING** — PS5 not connected |
| 3 | Dell ↔ PS5 directly (Mac inactive) | **PENDING** |
| 4a | Switch with target device asleep / disconnected | **PENDING** |
| 4b | Switch after Mac sleep/wake | **PENDING** |
| 4c | DDC from the LaunchAgent (not a terminal) | **PASS (Mac ↔ Dell)** — 2026-12-27, 3 runs of `zap select dell; sleep 5; zap select mac` through the LaunchAgent service: all readback-confirmed (913–1184 ms service-side, ~1.07 s CLI end-to-end); owner confirmed the screen switched each time and came back to the Mac |

Gate status: **passed for Mac ↔ Dell laptop**; PS5 and sleep scenarios pending.

Log of test 2a: `~/Library/Logs/zap/diagnose-20261227-105222.log` (local only).

## Flic 2 over Bluetooth (2026-12-27)

Button: Flic 2, firmware 10, battery 3.04 V, paired directly to the Mac
(`zap flic pair`), no phone or Flic app involved.

| Test | Result |
|---|---|
| Pairing: Ed25519 genuineness check, X25519 exchange, signed response | **PASS** (2nd attempt; 1st: button left public mode) |
| Click → dell, foreground bridge | **PASS** — 9 presses, all readback-confirmed |
| Double click → mac, foreground bridge | **PASS** — readback-confirmed |
| Bridge from LaunchAgent via ZapFlic.app (Bluetooth permission) | **PASS** |
| Reconnect after idle; waking press delivered | **PASS** — connect 453 ms, double click applied |
| Press → confirmed switch latency | ~1.5 s for a click (0.5 s single-click timeout + ~0.9 s service incl. 0.5 s readback delay) |
| Hold → ps5 | **PENDING** (PS5 not connected) |
| After Mac sleep/wake | **PENDING** |

The owner confirmed the screen followed each gesture.

## Picture-by-picture (2026-12-27)

m1ddc controls `pbp` (layout) and `pbp-input` (right-hand source). Initial
readback: `pbp=0`, `pbp-input=27`. m1ddc documents U3421W values; on the
U4919DW only `36` was tried:

| Test | Result |
|---|---|
| `set pbp 36` / `set pbp 0` (m1ddc) | readback 36 then 0; owner saw Mac left, Dell right, 50/50; **Mac image squashed** (macOS kept 5120×1440) |
| Modes offered by macOS, PBP off / PBP via DDC / PBP via OSD | identical: no 2560×1440; 1920×1080 @ 60 available |
| `zap pbp on` / `off` via the service, twice | PBP confirmed both ways (2.7–3.2 s); Mac 1920×1080@60 then 5120×1440@60; owner: "parfait" |

Not tested: other layout values (33, 34, 43, 44, 65), Flic hold → PBP,
the laptop's own resolution in PBP.

## How to run a test

Keep the monitor OSD within reach (Menu → Input Source) before any switch.

```bash
# Read-only
scripts/diagnose.sh --display serial=ABC1234

# Switch test: goes to the given input, waits, comes back to the Mac (15)
scripts/diagnose.sh --display serial=ABC1234 --switch-to 17 --return-to 15 --return-after 5
```

The script asks for `YES` (or `--yes`), records exit status, stdout/stderr,
duration, enumeration and readback for each step. **A zero exit status does
not prove a physical switch**: write down what the screen showed.

For test 3 (Dell ↔ PS5 with the Mac inactive), from an SSH session or with the
service running:

```bash
zap select dell; sleep 5; zap select ps5; sleep 5; zap select dell; sleep 5; zap select mac
```

## Physical acceptance (PENDING unless noted)

- [ ] All six directed transitions (Dell, Mac, PS5), including with Mac inactive
      — Mac→Dell and Dell→Mac **done** (diagnostic script and LaunchAgent service, 2026-12-27)
- [x] Repeated selection via the service (3 consecutive round trips, 2026-12-27)
- Latency measured via CLI on the Mac: ~1.07 s per switch incl. 0.5 s readback delay
  (Flic end-to-end still PENDING)
- [ ] Each Flic gesture selects the intended source — click and double click
      **done** (direct Bluetooth, no iPhone); hold (now PBP toggle) pending
- [ ] Repeated selection is safe; no change on service restart
- [ ] Mac and Dell keep native resolution; dock charging unaffected
- [ ] Recovery after Mac wake and display reconnection
- [ ] End-to-end latency (target < 3 s, not guaranteed)
- [ ] OSD manual recovery still available

Record results here with date, command, outcome and what the screen showed.
