"""Typed, validated configuration loaded from TOML."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError

DEFAULT_CONFIG_PATH = Path("~/.config/zap/zap.toml")
SOURCE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Display selectors we can also verify against `m1ddc display list detailed`.
IDENTIFIER_RE = re.compile(r"^(serial|uuid|edid|id)=[A-Za-z0-9._:-]{1,128}$")
PLACEHOLDER = "REPLACE_WITH_DISCOVERED_ID"
BACKENDS = ("m1ddc", "mock")


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 18765
    max_pending_requests: int = 4
    lock_wait_seconds: float = 20.0


@dataclass(frozen=True)
class AuthConfig:
    token_file: Path | None = None


@dataclass(frozen=True)
class DisplayConfig:
    backend: str = "m1ddc"
    identifier: str | None = None
    command_timeout_seconds: float = 5.0
    m1ddc_path: Path = Path("/opt/homebrew/bin/m1ddc")
    readback: bool = True
    readback_delay_seconds: float = 0.5
    readback_attempts: int = 2


@dataclass(frozen=True)
class SourceConfig:
    name: str
    input: int
    label: str | None = None


RESOLUTION_RE = re.compile(r"^\d{3,5}x\d{3,5}$")
RESERVED_NAMES = {"pbp"}
FLIC_ACTIONS = {"pbp"}  # special gesture targets besides source names


@dataclass(frozen=True)
class PbpConfig:
    """Picture-by-picture: `main` on the left (primary input), `secondary` on the right."""

    mode: int = 36  # VCP 0xE9 layout value; 36 = 50/50 verified on the U4919DW
    main: str = "mac"
    secondary: str = "dell"
    mac_resolution: str | None = "1920x1080"  # Mac mode while PBP is on ("" = leave as is)
    mac_resolution_off: str | None = "5120x1440"  # restored when PBP goes off
    refresh_hz: int | None = 60
    helper_path: Path = Path("~/.local/share/zap/bin/zap-display").expanduser()
    settle_seconds: float = 1.5  # max wait for the PBP readback (polled every 0.2 s)


@dataclass(frozen=True)
class FlicConfig:
    """Flic 2 button paired directly to this Mac over Bluetooth (no phone, no Flic app)."""

    pairing_file: Path = Path("~/.config/zap/flic.json").expanduser()
    click: str | None = "dell"
    double_click: str | None = "mac"
    hold: str | None = "ps5"
    max_queued_age_seconds: int = 10


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    auth: AuthConfig
    display: DisplayConfig
    sources: dict[str, SourceConfig]  # insertion order = cycle order
    path: Path | None = None
    flic: FlicConfig = FlicConfig()
    pbp: PbpConfig | None = None

    def source(self, name: str) -> SourceConfig | None:
        return self.sources.get(name)

    def source_for_input(self, value: int | None) -> str | None:
        if value is None:
            return None
        for s in self.sources.values():
            if s.input == value:
                return s.name
        return None


def resolve_config_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("ZAP_CONFIG")
    if env:
        return Path(env).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    p = resolve_config_path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        raise ConfigError(f"configuration file not found: {p}") from None
    except OSError as e:
        raise ConfigError(f"cannot read configuration file {p}: {e.strerror}") from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"invalid TOML in {p}: {e}") from None
    return parse_config(data, path=p)


# ---------------------------------------------------------------- validation


def _table(data: dict[str, Any], key: str, allowed: set[str]) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    unknown = set(value) - allowed
    if unknown:
        raise ConfigError(f"[{key}] unknown key(s): {', '.join(sorted(unknown))}")
    return value


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return value


def _float(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{name} must be a number")
    if not lo <= float(value) <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return float(value)


def _str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false")
    return value


def parse_config(data: dict[str, Any], path: Path | None = None) -> Config:
    unknown = set(data) - {"server", "auth", "display", "sources", "flic", "pbp"}
    if unknown:
        raise ConfigError(f"unknown top-level section(s): {', '.join(sorted(unknown))}")

    s = _table(data, "server", {"host", "port", "max_pending_requests", "lock_wait_seconds"})
    server = ServerConfig(
        host=_str(s.get("host", "127.0.0.1"), "server.host"),
        port=_int(s.get("port", 18765), "server.port", 1, 65535),
        max_pending_requests=_int(
            s.get("max_pending_requests", 4), "server.max_pending_requests", 1, 32
        ),
        lock_wait_seconds=_float(
            s.get("lock_wait_seconds", 20.0), "server.lock_wait_seconds", 1, 300
        ),
    )

    a = _table(data, "auth", {"token_file"})
    token_file = a.get("token_file")
    auth = AuthConfig(
        token_file=Path(_str(token_file, "auth.token_file")).expanduser() if token_file else None
    )

    d = _table(
        data,
        "display",
        {
            "backend",
            "identifier",
            "command_timeout_seconds",
            "m1ddc_path",
            "readback",
            "readback_delay_seconds",
            "readback_attempts",
        },
    )
    backend = _str(d.get("backend", "m1ddc"), "display.backend")
    if backend not in BACKENDS:
        raise ConfigError(f"display.backend must be one of: {', '.join(BACKENDS)}")
    identifier = d.get("identifier")
    if identifier is not None:
        identifier = _str(identifier, "display.identifier")
    if backend == "m1ddc" and (not identifier or identifier == PLACEHOLDER):
        raise ConfigError(
            "display.identifier must be set to a discovered selector "
            "(e.g. serial=XXXXXXX; see `m1ddc display list detailed`)"
        )
    if identifier and identifier != PLACEHOLDER and not IDENTIFIER_RE.match(identifier):
        raise ConfigError(
            "display.identifier must look like serial=..., uuid=..., edid=... or id=... "
            "(letters, digits, '.', '_', ':', '-')"
        )
    m1ddc_path = Path(_str(d.get("m1ddc_path", "/opt/homebrew/bin/m1ddc"), "display.m1ddc_path"))
    m1ddc_path = m1ddc_path.expanduser()
    if not m1ddc_path.is_absolute():
        raise ConfigError("display.m1ddc_path must be an absolute path")
    display = DisplayConfig(
        backend=backend,
        identifier=identifier,
        command_timeout_seconds=_float(
            d.get("command_timeout_seconds", 5.0), "display.command_timeout_seconds", 0.5, 60
        ),
        m1ddc_path=m1ddc_path,
        readback=_bool(d.get("readback", True), "display.readback"),
        readback_delay_seconds=_float(
            d.get("readback_delay_seconds", 0.5), "display.readback_delay_seconds", 0, 10
        ),
        readback_attempts=_int(d.get("readback_attempts", 2), "display.readback_attempts", 1, 5),
    )

    raw_sources = data.get("sources")
    if not isinstance(raw_sources, dict) or not raw_sources:
        raise ConfigError("at least one [sources.<name>] table is required")
    sources: dict[str, SourceConfig] = {}
    seen_inputs: dict[int, str] = {}
    for name, body in raw_sources.items():
        if name in RESERVED_NAMES:
            raise ConfigError(f"source name {name!r} is reserved")
        if not SOURCE_NAME_RE.match(name):
            raise ConfigError(
                f"invalid source name {name!r}: use lowercase letters, digits, '-' or '_' "
                "(max 32, starting with a letter)"
            )
        if not isinstance(body, dict):
            raise ConfigError(f"[sources.{name}] must be a table")
        unknown = set(body) - {"input", "label"}
        if unknown:
            raise ConfigError(f"[sources.{name}] unknown key(s): {', '.join(sorted(unknown))}")
        if "input" not in body:
            raise ConfigError(f"[sources.{name}] requires 'input'")
        value = _int(body["input"], f"sources.{name}.input", 1, 255)
        if value in seen_inputs:
            raise ConfigError(
                f"sources.{name}.input duplicates sources.{seen_inputs[value]}.input ({value}); "
                "readback would be ambiguous"
            )
        seen_inputs[value] = name
        label = body.get("label")
        sources[name] = SourceConfig(
            name=name, input=value, label=_str(label, f"sources.{name}.label") if label else None
        )

    pbp = _parse_pbp(data, sources)
    flic = _parse_flic(data, sources, pbp is not None)
    return Config(
        server=server, auth=auth, display=display, sources=sources, path=path, flic=flic, pbp=pbp
    )


def _resolution(value: Any, name: str) -> str | None:
    if value in (None, ""):
        return None
    value = _str(value, name)
    if not RESOLUTION_RE.match(value):
        raise ConfigError(f"{name} must look like 1920x1080")
    return value


def _parse_pbp(data: dict[str, Any], sources: dict[str, SourceConfig]) -> PbpConfig | None:
    if "pbp" not in data:
        return None
    p = _table(
        data,
        "pbp",
        {
            "mode",
            "main",
            "secondary",
            "mac_resolution",
            "mac_resolution_off",
            "refresh_hz",
            "helper_path",
            "settle_seconds",
        },
    )
    d = PbpConfig()
    main = _str(p.get("main", d.main), "pbp.main")
    secondary = _str(p.get("secondary", d.secondary), "pbp.secondary")
    for key, value in (("main", main), ("secondary", secondary)):
        if value not in sources:
            raise ConfigError(f"pbp.{key} refers to unknown source {value!r}")
    if main == secondary:
        raise ConfigError("pbp.main and pbp.secondary must be different sources")
    helper = Path(_str(p.get("helper_path", str(d.helper_path)), "pbp.helper_path")).expanduser()
    if not helper.is_absolute():
        raise ConfigError("pbp.helper_path must be an absolute path")
    refresh = p.get("refresh_hz", d.refresh_hz)
    return PbpConfig(
        mode=_int(p.get("mode", d.mode), "pbp.mode", 1, 255),
        main=main,
        secondary=secondary,
        mac_resolution=_resolution(p.get("mac_resolution", d.mac_resolution), "pbp.mac_resolution"),
        mac_resolution_off=_resolution(
            p.get("mac_resolution_off", d.mac_resolution_off), "pbp.mac_resolution_off"
        ),
        refresh_hz=None if refresh in (None, 0) else _int(refresh, "pbp.refresh_hz", 24, 240),
        helper_path=helper,
        settle_seconds=_float(
            p.get("settle_seconds", d.settle_seconds), "pbp.settle_seconds", 0, 10
        ),
    )


def _parse_flic(
    data: dict[str, Any], sources: dict[str, SourceConfig], has_pbp: bool = False
) -> FlicConfig:
    f = _table(
        data, "flic", {"pairing_file", "click", "double_click", "hold", "max_queued_age_seconds"}
    )
    defaults = FlicConfig()
    mapping: dict[str, str | None] = {}
    for gesture in ("click", "double_click", "hold"):
        value = f.get(gesture, getattr(defaults, gesture))
        if value in ("", None):
            mapping[gesture] = None
            continue
        value = _str(value, f"flic.{gesture}")
        if value == "pbp":
            if not has_pbp:
                raise ConfigError(f"flic.{gesture} = 'pbp' requires a [pbp] section")
            mapping[gesture] = value
            continue
        if value not in sources:
            if gesture in f:
                raise ConfigError(f"flic.{gesture} refers to unknown source {value!r}")
            value = None  # default mapping to a source that is not configured
        mapping[gesture] = value
    pairing_file = f.get("pairing_file")
    return FlicConfig(
        pairing_file=Path(_str(pairing_file, "flic.pairing_file")).expanduser()
        if pairing_file
        else defaults.pairing_file,
        click=mapping["click"],
        double_click=mapping["double_click"],
        hold=mapping["hold"],
        max_queued_age_seconds=_int(
            f.get("max_queued_age_seconds", 10), "flic.max_queued_age_seconds", 0, 3600
        ),
    )
