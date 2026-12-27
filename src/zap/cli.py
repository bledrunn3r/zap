"""`zap` command line.

`serve` runs the service. `doctor` and `check-config` work locally and never
change the monitor input. `sources`, `status`, `select` and `cycle` call the
running service so that every hardware command goes through its single,
serialized controller.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import sys
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, load_config, resolve_config_path
from .errors import ConfigError, ZapError
from .security import RedactingFilter, load_token

EX_CONFIG = 78
DEFAULT_LOG_DIR = Path("~/Library/Logs/zap")

PENDING_HARDWARE_TESTS = [
    "PS5 on HDMI: input value and switching to/from PS5 (PS5 not connected yet)",
    "Switching while the target device is asleep or disconnected",
    "Mac sleep/wake, then switching from the LaunchAgent",
    "Flic hold -> PBP toggle (click and double click verified over Bluetooth)",
    "Flic bridge after Mac sleep/wake",
]


# ------------------------------------------------------------------ logging


def setup_logging(
    level: str = "INFO", secrets_to_hide: list[str] | None = None, filename: str = "zap.log"
) -> Path:
    log_dir = Path(os.environ.get("ZAP_LOG_DIR", DEFAULT_LOG_DIR)).expanduser()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / filename
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%dT%H:%M:%S%z")
    redactor = RedactingFilter(secrets_to_hide)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    for h in (
        RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ):
        h.setFormatter(fmt)
        h.addFilter(redactor)
        root.addHandler(h)
    return log_file


# ------------------------------------------------------------------ HTTP client


class ServiceError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def service_url(config: Config) -> str:
    env = os.environ.get("ZAP_URL")
    if env:
        return env.rstrip("/")
    host = config.server.host
    if host in ("0.0.0.0", "::", ""):  # noqa: S104 - client side mapping only
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config.server.port}"


def call(
    config: Config, method: str, path: str, *, auth: bool = True, timeout: float | None = None
) -> dict[str, Any]:
    url = service_url(config) + path
    if not url.startswith(("http://", "https://")):
        raise ServiceError("ZAP_URL must start with http:// or https://")
    req = urllib.request.Request(url, method=method)  # noqa: S310 - scheme checked above
    if auth:
        req.add_header("Authorization", f"Bearer {load_token(config)}")
    if timeout is None:
        timeout = config.server.lock_wait_seconds + config.display.command_timeout_seconds * 4 + 5
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8")).get("error", {})
            msg = f"{err['code']}: {err.get('message', '')}"
        except (ValueError, AttributeError, KeyError, TypeError):
            msg = (
                f"HTTP {e.code} from a server that does not look like ZAP "
                f"(another program on {service_url(config)}?)"
            )
        raise ServiceError(msg, e.code) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        reason = getattr(e, "reason", e)
        raise ServiceError(
            f"cannot reach ZAP service at {service_url(config)} ({reason}). "
            "Is it running? See `launchctl print gui/$(id -u)/com.zap.server`."
        ) from None


# ------------------------------------------------------------------ commands


def _print(data: Any, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2) if as_json else text)


def _fmt_state(s: dict[str, Any] | None) -> str:
    if not s:
        return "-"
    return f"{s.get('source') or '?'} (input {s.get('input_value')}) at {s.get('at')}"


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        token = load_token(config)
    except ConfigError as e:
        print(f"zap: configuration error: {e.message}", file=sys.stderr)
        if args.launchd:
            # Exit 0 so launchd (KeepAlive SuccessfulExit=false) does not loop.
            print(
                "zap: not restarting; fix the configuration, then "
                "`launchctl kickstart -k gui/$(id -u)/com.zap.server`",
                file=sys.stderr,
            )
            return 0
        return EX_CONFIG
    setup_logging(args.log_level, [token])
    import uvicorn

    from .api import create_app

    app = create_app(config, token)
    logging.getLogger("zap").info(
        "starting zap %s on %s:%d backend=%s (no input change at startup)",
        __version__,
        config.server.host,
        config.server.port,
        config.display.backend,
    )
    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        workers=1,
        log_config=None,
        access_log=False,
        server_header=False,
    )
    return 0


def cmd_check_config(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        load_token(config)
    except ConfigError as e:
        print(f"invalid: {e.message}", file=sys.stderr)
        return EX_CONFIG
    print(f"ok: {config.path} ({len(config.sources)} sources, backend={config.display.backend})")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .backends import create_backend

    ok = True
    print(f"zap {__version__}")
    print(f"runtime:   Python {platform.python_version()} ({sys.executable})")
    print(f"platform:  macOS {platform.mac_ver()[0] or '?'} {platform.machine()}")
    path = resolve_config_path(args.config)
    try:
        config = load_config(path)
    except ConfigError as e:
        print(f"config:    INVALID {e.message}")
        return 1
    print(f"config:    ok {path}")
    try:
        load_token(config)
        print("token:     ok (not shown)")
    except ConfigError as e:
        ok = False
        print(f"token:     INVALID {e.message}")

    backend = create_backend(config)
    diag = backend.diagnostics()
    if diag.get("simulated"):
        print("backend:   mock (SIMULATED - no hardware is controlled)")
    else:
        found = "ok" if diag.get("executable_ok") else "MISSING/NOT EXECUTABLE"
        print(
            f"backend:   m1ddc {diag.get('version') or 'version unknown'} "
            f"at {diag.get('executable')} [{found}]"
        )
        if not diag.get("executable_ok"):
            ok = False
            print("           install with: brew install m1ddc")
    print(f"target:    {config.display.identifier}")
    try:
        displays = backend.enumerate_displays()
        for d in displays:
            print(f"display:   [{d.index}] {d.name} serial={d.serial} uuid={d.uuid}")
        if not displays:
            print("display:   none detected")
        target = backend.check_target()
        print(f"match:     ok [{target.index}] {target.name}")
    except ZapError as e:
        ok = False
        print(f"match:     FAILED {e.code}: {e.message}")
    try:
        value = backend.get_input()
        print(
            f"readback:  supported, current input {value} "
            f"({config.source_for_input(value) or 'not a configured source'})"
        )
    except ZapError as e:
        print(f"readback:  UNAVAILABLE {e.code}: {e.message}")
    try:
        health = call(config, "GET", "/health", auth=False, timeout=3)
        if health.get("service") == "zap":
            print(f"service:   reachable at {service_url(config)}")
        else:
            ok = False
            print(
                f"service:   {service_url(config)} answers but is NOT ZAP "
                "(port used by another program?)"
            )
    except ServiceError as e:
        print(f"service:   not reachable ({e})")
    print("sources:   " + ", ".join(f"{s.name}={s.input}" for s in config.sources.values()))
    print("pending physical validation (see docs/hardware-validation.md):")
    for t in PENDING_HARDWARE_TESTS:
        print(f"  - {t}")
    print("note: doctor never changes the input; use scripts/diagnose.sh --switch-to for that.")
    return 0 if ok else 1


def cmd_sources(args: argparse.Namespace, config: Config) -> int:
    data = call(config, "GET", "/api/v1/sources")
    text = "\n".join(
        f"{s['name']:<10} input={s['input']:<4} {s.get('label') or ''}" for s in data["sources"]
    )
    _print(data, args.json, text)
    return 0


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    data = call(config, "GET", "/api/v1/status")
    hw = data.get("hardware") or {}
    if hw.get("verified"):
        name = hw.get("current_source") or "unknown source"
        current = f"{name} (input {hw.get('current_input')}) [hardware-confirmed]"
    else:
        current = f"UNKNOWN (readback failed: {hw.get('error')})"
    text = "\n".join(
        [
            f"current:         {current}",
            f"last requested:  {_fmt_state(data.get('requested'))}",
            f"last commanded:  {_fmt_state(data.get('last_commanded'))}  (cached, not verified)",
            f"last error:      {data.get('last_error') or '-'}",
        ]
    )
    _print(data, args.json, text)
    return 0


def _print_result(r: dict[str, Any], as_json: bool) -> int:
    if r.get("verified"):
        state = "confirmed by monitor readback"
    elif r.get("readback") == "mismatch":
        state = f"NOT confirmed: monitor reports input {r.get('current_input')}"
    else:
        state = f"command accepted, NOT verified (readback {r.get('readback')})"
    text = (
        f"{r['requested_source']} (input {r['input_value']}): {state}"
        f" in {r['duration_ms']} ms" + (" [coalesced]" if r.get("coalesced") else "")
    )
    for w in r.get("warnings", []):
        text += f"\n  warning: {w}"
    _print(r, as_json, text)
    return 0 if r.get("verified") or r.get("readback") == "disabled" else 3


def cmd_select(args: argparse.Namespace, config: Config) -> int:
    r = call(config, "POST", f"/api/v1/sources/{args.source}/select")
    return _print_result(r, args.json)


def cmd_pbp(args: argparse.Namespace, config: Config) -> int:
    if args.action == "status":
        data = call(config, "GET", "/api/v1/pbp")
        if not data.get("configured"):
            text = "PBP not configured (add a [pbp] section)"
        elif data.get("pbp") is None:
            text = "PBP state unknown (readback failed)"
        else:
            state = "ON" if data["active"] else "off"
            text = f"PBP {state} (value {data['pbp']}) [hardware-confirmed]"
        _print(data, args.json, text)
        return 0
    r = call(config, "POST", f"/api/v1/pbp/{args.action}")
    if r.get("verified"):
        state = "confirmed by monitor readback"
    else:
        state = f"NOT confirmed (readback {r.get('readback')}, value {r.get('current_pbp')})"
    text = f"PBP {r['requested']}: {state} in {r['duration_ms']} ms"
    if r.get("mac_mode"):
        text += f"; Mac display {r['mac_mode']}"
    for w in r.get("warnings", []):
        text += f"\n  warning: {w}"
    _print(r, args.json, text)
    return 0 if r.get("verified") else 3


def cmd_cycle(args: argparse.Namespace, config: Config) -> int:
    names = list(config.sources)
    status = call(config, "GET", "/api/v1/status")
    hw = status.get("hardware") or {}
    current = hw.get("current_source") if hw.get("verified") else None
    if current is None:
        last = (status.get("last_commanded") or {}).get("source")
        if not args.from_last:
            print(
                "zap: current input cannot be read from the monitor; refusing to cycle blindly."
                "\n     Use `zap select <source>`, or `zap cycle --from-last` to cycle from the"
                " last commanded source.",
                file=sys.stderr,
            )
            return 2
        if last not in names:
            print(
                "zap: no last commanded source known; use `zap select <source>`.", file=sys.stderr
            )
            return 2
        print(
            f"warning: cycling from last COMMANDED source '{last}', not a verified reading",
            file=sys.stderr,
        )
        current = last
    nxt = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
    r = call(config, "POST", f"/api/v1/sources/{nxt}/select")
    return _print_result(r, args.json)


def cmd_flic(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"zap: configuration error: {e.message}", file=sys.stderr)
        return EX_CONFIG
    from .flic.store import load_pairing

    path = config.flic.pairing_file
    if args.flic_command == "status":
        try:
            p = load_pairing(path)
        except ConfigError as e:
            print(f"pairing:  INVALID {e.message}")
            return 1
        if p is None:
            print(f"pairing:  none ({path}); run `zap flic pair`")
        else:
            print(f"pairing:  serial {p.serial} firmware {p.firmware} address {p.address}")
            print(f"          ble id {p.ble_id}, stored in {path}")
        m = config.flic
        print(
            f"gestures: click={m.click or '-'} double_click={m.double_click or '-'} "
            f"hold={m.hold or '-'}"
        )
        return 0 if p else 1
    if args.flic_command == "forget":
        if path.exists():
            path.unlink()
            print(
                f"deleted {path}. To remove the pairing from the button itself, "
                "factory-reset it (see docs/flic-setup.md)."
            )
        else:
            print("no pairing stored")
        return 0

    import asyncio

    from .flic.ble import BluetoothError

    if args.flic_command == "pair":
        from .flic.bridge import pair

        logging.basicConfig(
            level=logging.DEBUG, format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S"
        )
        for noisy in ("bleak", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        try:
            asyncio.run(pair(config, args.timeout))
        except BluetoothError as e:
            print(f"zap: pairing failed: {e}", file=sys.stderr)
            return 1
        print("Next: start the bridge (`zap flic run`, or the com.zap.flic LaunchAgent).")
        return 0

    # run
    try:
        token = load_token(config)
    except ConfigError as e:
        print(f"zap: configuration error: {e.message}", file=sys.stderr)
        return EX_CONFIG
    setup_logging(args.log_level, [token], filename="flic.log")
    from .flic.bridge import run_bridge

    def select(target: str) -> dict[str, Any]:
        if target == "pbp":
            return call(config, "POST", "/api/v1/pbp/toggle")
        return call(config, "POST", f"/api/v1/sources/{target}/select")

    rc = run_bridge(config, select)
    if rc == EX_CONFIG and args.launchd:
        return 0  # no pairing: do not let launchd restart us in a loop
    return rc


# ------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="zap", description="ZAP monitor input switcher")
    p.add_argument("--config", help="config file (default: $ZAP_CONFIG or ~/.config/zap/zap.toml)")
    p.add_argument("--version", action="version", version=f"zap {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the REST service in the foreground")
    s.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    s.add_argument("--launchd", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("check-config", help="validate configuration and token")
    sub.add_parser("doctor", help="local read-only diagnostics")
    f = sub.add_parser("flic", help="Flic 2 button paired directly over Bluetooth")
    fsub = f.add_subparsers(dest="flic_command", required=True)
    fp = fsub.add_parser("pair", help="pair a Flic 2 (hold it 6+ s first)")
    fp.add_argument("--timeout", type=float, default=30.0)
    fr = fsub.add_parser("run", help="run the Flic -> ZAP bridge in the foreground")
    fr.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    fr.add_argument("--launchd", action="store_true", help=argparse.SUPPRESS)
    fsub.add_parser("status", help="show the stored pairing and gesture mapping")
    fsub.add_parser("forget", help="delete the stored pairing on this Mac")
    for name, helptext in (
        ("sources", "list configured sources"),
        ("status", "show source state (live readback)"),
    ):
        c = sub.add_parser(name, help=helptext)
        c.add_argument("--json", action="store_true")
    c = sub.add_parser("select", help="switch to a source")
    c.add_argument("source")
    c.add_argument("--json", action="store_true")
    c = sub.add_parser("pbp", help="picture-by-picture: on, off, toggle, status")
    c.add_argument("action", choices=["on", "off", "toggle", "status"])
    c.add_argument("--json", action="store_true")
    c = sub.add_parser("cycle", help="switch to the next configured source")
    c.add_argument(
        "--from-last",
        action="store_true",
        help="if readback fails, cycle from the last commanded source (unverified)",
    )
    c.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "check-config":
        return cmd_check_config(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "flic":
        return cmd_flic(args)
    try:
        config = load_config(args.config)
        handler = {
            "sources": cmd_sources,
            "status": cmd_status,
            "select": cmd_select,
            "cycle": cmd_cycle,
            "pbp": cmd_pbp,
        }[args.command]
        return handler(args, config)
    except ConfigError as e:
        print(f"zap: configuration error: {e.message}", file=sys.stderr)
        return EX_CONFIG
    except ServiceError as e:
        print(f"zap: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
