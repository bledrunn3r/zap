# Troubleshooting

Logs: `~/Library/Logs/zap/zap.log` (rotating, 5 × 1 MB),
`~/Library/Logs/zap/launchd.err.log` (startup errors),
`~/Library/Logs/zap/diagnose-*.log` (diagnostic script).

**Recovery first:** if the screen is on the wrong input and nothing works, use
the monitor's OSD: Menu → Input Source → DP (Mac).

| Symptom | Likely cause | What to do |
|---|---|---|
| `zap: cannot reach ZAP service` | Service not running, or wrong host/port | `launchctl print gui/$(id -u)/com.zap.server`; check `launchd.err.log` |
| Service starts then stops, `configuration error` in `launchd.err.log` | Invalid config; by design launchd does not restart it | `zap --config ~/.config/zap/zap.toml check-config`, fix, then `launchctl kickstart -k gui/$(id -u)/com.zap.server` |
| `token file ... accessible by group/others` | Token file permissions | `chmod 600 ~/.config/zap/token` |
| HTTP 401 | Missing/wrong `Authorization: Bearer` header | Check token and the single space after `Bearer` |
| HTTP 404 `unknown_source` | Source name not in config | `zap sources` |
| HTTP 405 | Request sent as GET | Use POST (no switching via GET, by design) |
| HTTP 409 `ambiguous_display` | Identifier matches several displays | Use `uuid=...` from `m1ddc display list detailed` |
| HTTP 409 `busy` | Too many queued requests | Wait; raise `max_pending_requests` only if needed |
| HTTP 503 `configured display not found` | Monitor off/asleep, unplugged, or identifier wrong | `m1ddc display list detailed`; compare AN Serial with config |
| HTTP 503 `DDC communication failed` | DDC/CI off in the OSD, display waking up, or cable/port issue | Enable DDC/CI in OSD (Others → DDC/CI); retry after a few seconds |
| HTTP 503 `m1ddc not found` | Wrong `m1ddc_path` or Homebrew removed it | `brew install m1ddc`; set absolute path in config |
| HTTP 504 | m1ddc hung | Check `zap.log`; increase `command_timeout_seconds` only if it is consistently slow |
| `verified: false`, `readback: mismatch` | Monitor ignored the command, or the value is wrong for this port | Check the mapping with `scripts/diagnose.sh`; check the "Auto Select" input setting |
| `verified: false`, `readback: unavailable` | Command sent but readback failed | Look at the screen; run `zap status` again |
| Works from terminal, not from launchd | Different session/PATH | The plist uses absolute paths; check `launchd.err.log`; run `zap doctor` |
| Fails after Mac sleep | Display/DDC not ready yet | Wait a few seconds, retry; record in hardware-validation.md |

## Manual foreground run

```bash
launchctl bootout gui/$(id -u)/com.zap.server   # stop the agent first (port in use)
~/.local/share/zap/venv/bin/zap --config ~/.config/zap/zap.toml serve --log-level DEBUG
```

DEBUG logs each m1ddc call (arguments, exit code, duration, first stderr line).
Headers are never logged.
