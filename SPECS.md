# ZAP — Technical specification and implementation prompt

**Zero-friction Automated Peripheral switching**  
*One click. Any device.*

## 1. Mission

Act as a senior Python/macOS engineer. Implement ZAP, a lightweight local service that switches the video input of a Dell U4924DW monitor through DDC/CI. Deliver working code, tests, installation scripts and documentation, not merely an architecture proposal. Do not claim hardware validation without actual test results. If hardware is unavailable, clearly distinguish simulated tests from pending physical validation.

## 2. Target environment

- Host: Mac Studio 2022, Apple M1 Ultra, macOS (exact version to be detected).
- Monitor: Dell U4924DW, 49-inch, 5120 × 1440 at 60 Hz.
- Windows computer: Dell laptop connected through a Dell WD25TB5 dock.
- Console: PlayStation 5.
- Trigger: Flic 2 paired with an iPhone, using local HTTP requests if supported by the installed Flic app.
- Proposed cabling: dock to monitor DisplayPort; Mac to monitor USB-C video; PS5 to monitor HDMI 1. Verify actual cabling before relying on these assignments.
- No additional KVM or cloud service required for the initial scope.

## 3. Mandatory feasibility gate (P0)

Before implementing the production backend, inspect the installed m1ddc version and its documented CLI syntax. Verify DDC/CI is enabled in the monitor OSD. Identify the target display unambiguously using available stable identifiers. Do not select an arbitrary first monitor.

Candidate VCP input selector is 0x60. Candidate input values are DisplayPort 15 (0x0F), HDMI 1 17 (0x11), HDMI 2 18 (0x12), USB-C 27 (0x1B). These are starting points, not verified U4924DW mappings. Confirm the actual values and whether m1ddc accepts decimal or hexadecimal arguments. Check whether input readback is supported.

Create a diagnostic command and document a safe test procedure:

1. Start with the Mac input active. Enumerate monitors and query the current input if supported.
2. Switch to the PS5 input and attempt to switch back to the Mac after five seconds, using a local script or SSH session independent of the visible screen.
3. Repeat with the Dell input and test switching directly between both non-Mac inputs.
4. Repeat with the other devices asleep or disconnected, and after Mac sleep/wake.
5. Record command exit status, stderr, duration, display enumeration and actual visible result. A successful process exit does not prove a physical switch.
6. Keep the monitor's physical OSD available for recovery.

If DDC/CI is unavailable from the inactive Mac input, report the limitation explicitly. Do not pretend retries solve a missing hardware communication path. Investigate documented alternatives (including Dell software or supported hardware control paths) and present options for approval before changing architecture or requiring additional purchases. If physical hardware cannot be tested, deliver a mock backend and a runnable diagnostic, mark the gate pending, and keep production readiness conditional.

## 4. Functional requirements

- Single Flic click selects Dell; double click selects Mac; hold selects PS5.
- Explicit source selection, not blind cycling, is the primary operation.
- Configurable source aliases and numeric input values.
- Optional CLI cycling through configured sources, only when current source can be determined or explicitly using last-requested state with a warning.
- REST API and CLI share the same switching logic; CLI should normally call the running service to preserve serialization.
- Support manual switching from a terminal or HTTP client without the Flic.
- Distinguish requested, last successfully commanded and hardware-confirmed input. Never present cached state as verified current input.
- No changes to display resolution, refresh rate, charging, USB routing or PBP in the MVP. Monitor KVM USB routing is configured separately in its OSD; do not promise PS5 peripheral sharing.

## 5. Architecture

```text
Flic 2 -- Bluetooth --> iPhone / Flic app
                              |
                       authenticated HTTP(S), LAN
                              |
CLI --------------------> ZAP REST service (Mac)
                              |
                     serialized switch controller
                              |
                    DDC backend (m1ddc adapter)
                              |
                       Dell U4924DW
```

Use Python 3.11+ (verify available runtime), FastAPI, Uvicorn, typed configuration, pytest and standard Python logging. Keep dependencies minimal. Define a backend interface with enumerate_displays(), get_input(), set_input(value), and health/diagnostic capabilities. Implement M1DDCBackend and MockBackend. Use subprocess with an argument list, no shell interpolation, explicit timeout and validated input values. Resolve the executable path at installation; account for Apple Silicon Homebrew paths and launchd's limited PATH.

## 6. API contract

Default proposed port: 8765, configurable. Versioned API with convenience aliases if desired.

| Method | Path | Purpose |
|---|---|---|
| GET | /health | Service liveness, no sensitive details |
| GET | /api/v1/status | Backend availability and source state |
| GET | /api/v1/sources | Configured sources |
| POST | /api/v1/sources/{source}/select | Select dell, mac or ps5 |
| POST | /api/zap/dell | Flic-friendly alias |
| POST | /api/zap/mac | Flic-friendly alias |
| POST | /api/zap/ps5 | Flic-friendly alias |

Example successful command response (illustrative, not a physical verification):

```json
{"requested_source":"ps5","input_value":17,"command_succeeded":true,"verified":false,"current_source":null,"duration_ms":120}
```

Use 401 for missing/invalid credentials, 404 for unknown sources, 409 for ambiguous display selection or conflicting state, 503 for unavailable backend, 504 for command timeout. Return structured errors without secrets or raw internal stack traces. If readback is supported, distinguish confirmed selection from command acceptance. If switching makes the display unreachable, return an explicit unverified result rather than falsely reporting success at the hardware level.

## 7. Configuration

Provide a documented example TOML file, with these provisional defaults:

```toml
[server]
host = "127.0.0.1"
port = 8765

[display]
backend = "m1ddc"
identifier = "REPLACE_WITH_DISCOVERED_ID"
command_timeout_seconds = 5

[sources.dell]
input = 15

[sources.mac]
input = 27

[sources.ps5]
input = 17
```

Keep secrets outside version control, in a permission-restricted environment/config file. Validate configuration at startup. For Flic access, explicitly configure the Mac's LAN bind address or a controlled LAN listener. Document DHCP reservation and firewall requirements. Never hardcode the user's IP, credentials or hardware identifiers.

## 8. Security and reliability

- Require a strong bearer token for all switching and detailed status endpoints. Use constant-time comparison. No unauthenticated state-changing GET requests.
- Verify Flic app support for POST and custom authorization headers on the installed version. If unsupported, document an iOS Shortcut or other supported authenticated intermediary; do not silently disable authentication.
- Restrict access to the trusted LAN. Do not expose the service to the public internet or create a Cloudflare tunnel by default. Plain HTTP does not protect tokens from LAN interception; document this limitation and an optional trusted HTTPS setup.
- Serialize hardware commands with a lock; use one server worker unless a cross-process locking strategy is implemented. Coalesce identical concurrent requests where safe; never silently drop a distinct request. Bound queue and timeout behavior.
- Avoid automatic retries on ambiguous hardware outcomes. Allow bounded retry only for clearly transient errors, with explicit logging.
- Keep no sensitive request headers in logs. Use rotating logs, timestamps, request IDs, source, result and latency. No telemetry or external dependencies at runtime.
- Handle unavailable display, invalid mappings, missing binary, permission errors, sleep/wake and restart gracefully. Do not automatically switch input at startup.

## 9. CLI

Implement and document:

```bash
zap doctor
zap sources
zap status
zap select dell
zap select mac
zap select ps5
zap cycle
```

Doctor reports runtime, backend executable/version, configuration validity, detected displays, readback support and pending hardware tests. Any diagnostic that actually changes the monitor input must require an explicit flag and warn about temporary loss of the visible screen.

## 10. macOS installation

Provide reproducible installation and uninstall scripts. Use a virtual environment and a per-user launchd LaunchAgent (not root). Check prerequisites and explain Homebrew installation of m1ddc if missing. Use absolute paths in the plist, RunAtLoad and sensible restart behavior; avoid restart loops on invalid configuration. Document launchctl bootstrap, kickstart and bootout, log locations, and manual foreground execution. Verify that DDC access works from a LaunchAgent in the logged-in user session; do not assume a system daemon has equivalent display access. The service requires the Mac to be awake and reachable; document this limitation rather than changing power settings automatically.

## 11. Flic 2 integration

Provide exact setup instructions based on verified app capabilities. Map click/double click/hold to the three POST endpoints. Illustrative terminal test:

```bash
curl -X POST http://MAC_LAN_IP:8765/api/zap/ps5 \
  -H "Authorization: Bearer $ZAP_TOKEN"
```

Test with the iPhone locked and the Flic app in the background. Document Bluetooth range, app background limitations and local-network permissions. No Flic Hub purchase in MVP. If an iOS Shortcut is needed, explain the additional interaction or lock-screen restrictions rather than promising seamless background execution.

## 12. Repository layout

```text
zap/
  README.md
  specs.md
  pyproject.toml
  .gitignore
  config/zap.example.toml
  src/zap/
    __init__.py
    api.py
    cli.py
    config.py
    controller.py
    models.py
    security.py
    backends/
      __init__.py
      base.py
      m1ddc.py
      mock.py
  scripts/
    install.sh
    uninstall.sh
    diagnose.sh
  launchd/com.zap.server.plist.template
  tests/
    test_api.py
    test_controller.py
    test_config.py
    test_backend.py
    test_security.py
  docs/
    hardware-validation.md
    flic-setup.md
    troubleshooting.md
```

Adapt the layout if justified; record deviations. Keep README instructions copy-pasteable, with placeholders clearly marked. Include dependency versions or a reproducible lock strategy. Do not invent a license on the owner's behalf.

## 13. Testing and acceptance criteria

Automated tests must run without monitor hardware using the mock backend and mocked subprocess calls. Cover all three aliases, authentication, invalid sources, ambiguous display, missing binary, timeout, malformed output, readback mismatch/unavailability, concurrency, restart behavior and configuration validation. Ensure no shell injection and no secrets in logs.

Physical acceptance (pending actual hardware):

- All six directed transitions among Dell, Mac and PS5 work, including when Mac input is inactive.
- Each Flic gesture selects the intended source, including with iPhone locked if supported.
- Repeated selection is safe; no unintended source changes on service restart.
- Mac and Dell retain native monitor resolution; Dell dock charging is unaffected.
- Service recovers after Mac wake and display reconnection, or reports an actionable error.
- Measure end-to-end switching latency; target under 3 seconds where hardware permits, not a guaranteed SLA.
- Manual OSD recovery remains available.

## 14. Delivery sequence

1. Inspect existing repository and environment without overwriting user work. Read authoritative documentation for m1ddc, Dell monitor and Flic; record versions and source links.
2. Implement and run the diagnostic first; report the feasibility gate status.
3. Implement backend abstraction, configuration, controller, REST API and CLI.
4. Add authentication, logging, failure handling and tests.
5. Add launchd installation and Flic setup documentation.
6. Run available tests and linting; report exact commands, outcomes and remaining failures.
7. Deliver the complete repository and a concise final report: implemented features, decisions, hardware validation status, limitations and next commands to run.

Do not invent successful tests, device capabilities, current IP addresses or installed software. Ask for missing essential information only when it blocks progress. Keep the MVP small, maintainable and independent of Dell-specific naming beyond configuration. No web dashboard, database, cloud integration or automatic peripheral routing unless separately requested.

