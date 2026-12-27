# Flic 2 setup

Gestures (configurable in `[flic]`): **click → dell**, **double click → mac**,
**hold → ps5** by default; set `hold = "pbp"` (with a `[pbp]` section) to
toggle picture-by-picture instead, as in `config/zap.example.toml`.

The recommended setup pairs the Flic 2 **directly with the Mac over
Bluetooth**: no iPhone, no Flic app, no Flic Hub, no LAN exposure. ZAP
implements the open
[Flic 2 protocol](https://github.com/50ButtonsEach/flic2-documentation/wiki/Flic-2-Protocol-Specification)
itself (pairing, genuineness check, signed session, button events).

```text
Flic 2 --BLE--> ZapFlic.app launcher -> `zap flic run` --HTTP 127.0.0.1--> ZAP service -> m1ddc
```

## How it works

- **Pairing** (`zap flic pair`): the button must be in Public mode (held 6+ s).
  ZAP verifies the button is a genuine Flic (Ed25519 signature with Flic's
  public key), does an X25519 key exchange and stores a pairing id + 128-bit
  pairing key in `~/.config/zap/flic.json` (chmod 600, never logged).
- **Sessions** (`zap flic run`): on each connection ZAP runs the protocol's
  "quick verify"; every packet is then authenticated with Chaskey-LTS. Packets
  with a bad signature end the session.
- **Events**: click / double click / hold are decoded as in the spec and
  acknowledged. The button is told not to auto-disconnect, for low latency.
  When it reconnects (after sleep or range loss), the press that woke it is
  still delivered if it is less than `max_queued_age_seconds` old (default 10).
- **Bridge → ZAP**: each gesture becomes
  `POST /api/v1/sources/<source>/select` on the local service, one at a time,
  in press order. The token is read from `~/.config/zap/token`.
- **Bluetooth permission**: macOS only grants Bluetooth to an app that
  declares it. `scripts/install.sh --flic` builds a tiny launcher,
  `~/.local/share/zap/ZapFlic.app` (Swift, ad-hoc signed), that declares
  `NSBluetoothAlwaysUsageDescription` and starts the Python bridge as a child
  process. macOS asks once: "ZAP Flic would like to use Bluetooth" → Allow.

## Setup

1. **Free the button**: a Flic 2 connected to a phone does not advertise, so
   the Mac cannot reach it. Remove it from the Flic app on the phone (or turn
   the phone's Bluetooth off while pairing).
2. Put the button near the Mac, then:

   ```bash
   zap flic pair            # then hold the button ~7 s and release
   ```

   Expected: `Paired: serial XXXX-XXXXXX, firmware N, battery 3.0 V`.
3. Install the background bridge (and the launcher):

   ```bash
   scripts/install.sh --flic
   ```

   Allow Bluetooth for "ZAP Flic" if macOS asks, then press the button once.
4. Check:

   ```bash
   zap flic status
   launchctl print gui/$(id -u)/com.zap.flic | grep state
   tail -f ~/Library/Logs/zap/flic.log      # gesture=... source=... verified=...
   ```

To change the mapping, edit `[flic]` in `~/.config/zap/zap.toml` and restart:
`launchctl kickstart -k gui/$(id -u)/com.zap.flic`.

## Limits

- **The Mac must be awake.** On wake, the bridge reconnects at the next press
  (typically 0.5–2.5 s), and that press is delivered.
- **Range**: Bluetooth LE, same room recommended.
- **One central at a time**: if the phone app reconnects to the button, the Mac
  loses it until the phone lets go.
- **Battery**: the button stays connected (like with the phone app). Check the
  voltage with `zap flic pair` output or the `battery` lines in `flic.log`; below
  ~2.6 V, replace the CR2032.
- **Firmware updates** are not implemented (the official apps do them).
- **Unpairing**: `zap flic forget` deletes the Mac side. To also clear the
  button, factory-reset it (remove battery, reinsert, within 5 s hold 10 s).

## Measured (2026-12-27, Mac Studio, firmware 10)

| Step | Result |
|---|---|
| Pairing (genuineness check + key exchange) | OK; ~0.2 s after connection |
| BLE connection | 0.45–2.6 s |
| Reconnection after idle, first press delivered | OK (double click delivered, 453 ms connect) |
| Click → Dell, double click → Mac, via LaunchAgent | OK, readback-confirmed, ~0.9 s service time |
| Hold → PS5 | **PENDING** (PS5 not connected) |
| Mac sleep/wake | **PENDING** |

A first pairing attempt failed with "button left public mode": the button was
found but had already left pairing mode when the key exchange finished. Holding
~7 s and releasing immediately worked.

## Alternative: iPhone + Flic app (not used)

The Flic app's "Internet Request" action can POST to ZAP with an
`Authorization: Bearer <token>` header. That requires binding ZAP to the Mac's
LAN address (`[server] host = "<MAC_LAN_IP>"`), a DHCP reservation, the iOS
Local Network permission, and exposes the token on the Wi‑Fi (plain HTTP). It
was abandoned in favor of the direct Bluetooth bridge.
