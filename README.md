# ZAP — Zero-friction Automated Peripheral switching

*One click. Any device.*

A small local service on the Mac that switches the monitor's video input over
DDC/CI (via [m1ddc](https://github.com/waydabber/m1ddc)), driven by a Flic 2
button, the `zap` CLI or any HTTP client.

```text
Flic 2 --BLE--> iPhone/Flic app --HTTP POST + Bearer--> ZAP (Mac, launchd)
CLI ----------------------------------------------------^      |
                                         serialized controller -> m1ddc -> monitor
```

> **Hardware status:** Mac (DP, 15) ↔ Dell laptop (USB-C, 27) switching is
> verified on a Dell U4919DW, including readback while the Mac input is
> inactive and switching from the LaunchAgent service (~1 s per switch).
> PS5, sleep/wake and Flic tests are **pending**. See
> [docs/hardware-validation.md](docs/hardware-validation.md).

## Requirements

- Apple Silicon Mac, macOS 12+ (developed on macOS 26.4.1)
- Python ≥ 3.11 (Homebrew `python@3.12` recommended)
- m1ddc: `brew install m1ddc` (tested with 1.3.4)
- DDC/CI enabled in the monitor OSD

## Install

```bash
# 1. Find the monitor's stable identifier (AN Serial)
m1ddc display list detailed

# 2. Install (venv + config + token + LaunchAgent). Replace the placeholder.
scripts/install.sh --display serial=<YOUR_AN_SERIAL>

# 3. Check
~/.local/share/zap/venv/bin/zap --config ~/.config/zap/zap.toml doctor
```

Optional, to type just `zap`: add `~/.local/share/zap/venv/bin` to your `PATH`
(e.g. in `~/.zshrc`: `export PATH="$HOME/.local/share/zap/venv/bin:$PATH"`).
The commands below assume that. The CLI reads `~/.config/zap/zap.toml` by
default (or `$ZAP_CONFIG`).

The installer is re-runnable, never overwrites an existing config or token,
and does not start the service if the configuration is invalid.
Uninstall: `scripts/uninstall.sh` (add `--purge` to also delete config, token and logs).

| What | Where |
|---|---|
| Config | `~/.config/zap/zap.toml` ([example](config/zap.example.toml)) |
| Token | `~/.config/zap/token` (chmod 600; or `ZAP_TOKEN` env var) |
| venv | `~/.local/share/zap/venv` |
| LaunchAgent | `~/Library/LaunchAgents/com.zap.server.plist` |
| Logs | `~/Library/Logs/zap/` (`zap.log`, `launchd.*.log`, `diagnose-*.log`) |

## Usage

```bash
zap select dell      # also: mac, ps5
zap status           # live readback (hardware-confirmed) + cached requested/commanded state
zap sources
zap cycle            # next source; refuses if the current input cannot be read
zap cycle --from-last  # cycles from last *commanded* source, with a warning
zap doctor           # local, read-only diagnostics
zap check-config
```

`select` exits 0 when the monitor readback confirms the switch, 3 when the
command was accepted but not confirmed. The CLI always goes through the
running service, so all hardware commands are serialized.

### HTTP API (default port 18765)

All endpoints except `/health` require `Authorization: Bearer <token>`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness only (`{"status":"ok"}`) |
| GET | `/api/v1/status` | Backend info, live readback, requested/commanded/confirmed state |
| GET | `/api/v1/sources` | Configured sources |
| POST | `/api/v1/sources/{source}/select` | Select a source |
| POST | `/api/zap/{source}` | Flic-friendly alias (`dell`, `mac`, `ps5`) |

```bash
curl -X POST http://<MAC_LAN_IP>:18765/api/zap/ps5 -H "Authorization: Bearer $ZAP_TOKEN"
```

Illustrative response (not a recorded result):

```json
{"requested_source":"ps5","input_value":17,"command_succeeded":true,"verified":true,
 "readback":"confirmed","current_source":"ps5","current_input":17,"duration_ms":890,
 "request_id":"3f2a…","coalesced":false,"warnings":[]}
```

`command_succeeded` means m1ddc accepted the command. `verified` is true only
when reading the input back from the monitor returned the requested value
(`readback`: `confirmed` / `mismatch` / `unavailable` / `disabled`).

Errors: `{"error":{"code","message","request_id"}}` with 401 (auth),
404 (unknown source), 405 (GET on a switch route), 409 (`ambiguous_display`
or `busy`), 502 (`backend_protocol_error`: unexpected m1ddc output),
503 (`backend_unavailable`), 504 (`backend_timeout`), 500 (opaque internal error).

## Service management (launchd)

```bash
launchctl print gui/$(id -u)/com.zap.server                    # state
launchctl kickstart -k gui/$(id -u)/com.zap.server             # restart (after config change)
launchctl bootout gui/$(id -u)/com.zap.server                  # stop / unload
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.zap.server.plist  # load
tail -f ~/Library/Logs/zap/zap.log
```

Foreground run (stop the agent first): `zap serve --log-level DEBUG`.

Behavior: `RunAtLoad`; restarted after a crash (throttled to 30 s); **not**
restarted on a configuration error (exits 0 with a message in `launchd.err.log`).
The service **never changes the input at startup**. The Mac must be awake for
the service to answer; ZAP does not change power settings.

## LAN access for the Flic

By default the service listens on `127.0.0.1` only. For the iPhone:

1. Reserve a fixed IP for the Mac in the router (DHCP reservation).
2. Set `[server] host = "<MAC_LAN_IP>"` and restart the agent.
3. Allow incoming connections for the venv Python if the macOS firewall asks.
4. Never forward the port on the router; no tunnel/cloud exposure.

Full instructions: [docs/flic-setup.md](docs/flic-setup.md).

### HTTPS (optional)

Plain HTTP on the LAN lets anyone sniffing the network read the token. On a
trusted home network this is usually acceptable. Otherwise, put a local TLS
reverse proxy (e.g. Caddy with an internal CA, installed and trusted on the
iPhone) in front of ZAP bound to `127.0.0.1`. Not set up by default.

## Configuration

See [config/zap.example.toml](config/zap.example.toml). Key points:

- `display.identifier`: stable selector (`serial=`, `uuid=`, `edid=`, `id=`).
  ZAP refuses to start with the placeholder and refuses to switch if the
  identifier matches zero or several displays (no "first monitor" guess).
- `sources.<name>.input`: VCP 0x60 value in decimal, 1..255, unique per source.
  Verified on the U4919DW: DP = 15, USB-C = 27. HDMI values are unverified.
- Readback after a switch: `readback`, `readback_delay_seconds`, `readback_attempts`.
- Queueing: `server.max_pending_requests` (default 4), `server.lock_wait_seconds`.
- Unknown keys are rejected (typos are caught at startup).

## Design notes

- **Serialization:** one Uvicorn worker; a FIFO lock serializes hardware access,
  so queued requests run in arrival order (the last request wins). Identical
  concurrent requests are coalesced only when no different request was queued
  after them; distinct requests are never dropped. Queue length and wait are bounded.
- **No blind retries:** a failed `set input` is not retried (the outcome may be
  ambiguous). Readback is retried a bounded number of times, logged.
- **Input validation:** m1ddc 1.3.4 writes 0 for non-numeric values, so ZAP
  validates every value (int 1..255) before calling it; subprocess uses an
  argument list, no shell, explicit timeout, absolute binary path, minimal env.
- **State:** `requested`, `last_commanded` (cached intent) and `last_confirmed`
  (hardware readback only) are kept separate; nothing is persisted, so a restart
  never replays a switch.
- **Logs:** timestamp, request ID, client, path, status, latency, source,
  result. Headers are never logged; a redaction filter scrubs bearer tokens as
  a second line of defense. No telemetry. (`opentelemetry-api` is pulled in by
  FastAPI as a no-op API; nothing is configured to export data.)

## Development

```bash
/opt/homebrew/bin/python3.12 -m venv .venv
.venv/bin/pip install -r requirements.lock -e '.[dev]'
.venv/bin/pytest                    # no hardware needed (mock backend, mocked subprocess)
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests
scripts/diagnose.sh --display serial=<YOUR_AN_SERIAL>     # read-only hardware check
```

A mock backend (`[display] backend = "mock"`) runs the full service without
hardware.

### Reproducible installs

`requirements.lock` pins the exact runtime versions tested. To update:

```bash
python3.12 -m venv /tmp/lock && /tmp/lock/bin/pip install fastapi uvicorn && /tmp/lock/bin/pip freeze
```

then paste the result into `requirements.lock`, run the tests, and reinstall.

## Repository layout and deviations from the spec

As specified, plus:
- `src/zap/errors.py`: error hierarchy mapped to HTTP codes.
- `tests/test_cli.py`, `tests/conftest.py`: CLI and shared fixtures.
- `requirements.lock`: pinned runtime dependencies.
- The spec file is `SPECS.md` (not `specs.md`) and is left untouched.
- HTTP 502 added for unexpected m1ddc output; 405 for GET on switch routes.
- Default port 18765 instead of 8765: on the development Mac, 8765 and 8766 were
  already used by another local program. `/health` returns `"service":"zap"` so
  `zap doctor` can tell when another program answers on the configured port.
- Monitor is a **U4919DW**, not U4924DW; source mapping follows the actual
  cabling (Mac on DP, laptop on USB-C).

No license file: to be chosen by the owner.
