from __future__ import annotations

from pathlib import Path

import pytest

from zap.config import load_config, parse_config
from zap.errors import ConfigError

from .conftest import BASE, make_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "zap.example.toml"


def test_valid_config(config):
    assert list(config.sources) == ["dell", "mac", "ps5"]
    assert config.source("ps5").input == 17
    assert config.source_for_input(15) == "mac"
    assert config.source_for_input(99) is None


def test_example_file_is_rejected_until_identifier_is_set():
    with pytest.raises(ConfigError, match="identifier"):
        load_config(EXAMPLE)


def test_example_file_valid_once_identifier_set(tmp_path):
    text = EXAMPLE.read_text().replace("REPLACE_WITH_DISCOVERED_ID", "serial=ABC123")
    p = tmp_path / "zap.toml"
    p.write_text(text)
    cfg = load_config(p)
    assert cfg.display.identifier == "serial=ABC123"
    assert {s.name: s.input for s in cfg.sources.values()} == {"dell": 27, "mac": 15, "ps5": 17}


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_invalid_toml(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text("[server\nport=")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(p)


@pytest.mark.parametrize(
    "sections, match",
    [
        ({"server": {"port": 70000}}, "server.port"),
        ({"server": {"port": True}}, "server.port"),
        ({"server": {"bogus": 1}}, "unknown key"),
        ({"display": {"backend": "ddcutil"}}, "backend"),
        (
            {"display": {"backend": "m1ddc", "identifier": "REPLACE_WITH_DISCOVERED_ID"}},
            "identifier",
        ),
        ({"display": {"identifier": "serial=x;rm -rf /"}}, "identifier"),
        ({"display": {"identifier": "first"}}, "identifier"),
        ({"display": {"m1ddc_path": "m1ddc"}}, "absolute"),
        ({"display": {"command_timeout_seconds": 0}}, "command_timeout"),
        ({"display": {"readback": "yes"}}, "readback"),
        ({"sources": {}}, "at least one"),
        ({"sources": {"Dell": {"input": 27}}}, "invalid source name"),
        ({"sources": {"dell": {"input": 0}}}, "between 1 and 255"),
        ({"sources": {"dell": {"input": 256}}}, "between 1 and 255"),
        ({"sources": {"dell": {"input": "27"}}}, "integer"),
        ({"sources": {"dell": {"input": 1.5}}}, "integer"),
        ({"sources": {"dell": {}}}, "requires 'input'"),
        ({"sources": {"dell": {"input": 27}, "mac": {"input": 27}}}, "duplicates"),
        ({"sources": {"dell": {"input": 27, "colour": "red"}}}, "unknown key"),
    ],
)
def test_invalid_values(sections, match):
    with pytest.raises(ConfigError, match=match):
        make_config(**sections)


def test_unknown_section():
    data = dict(BASE)
    data["extra"] = {}
    with pytest.raises(ConfigError, match="unknown top-level"):
        parse_config(data)


def test_m1ddc_requires_identifier():
    with pytest.raises(ConfigError, match="identifier"):
        make_config(display={"backend": "m1ddc", "identifier": None})


def test_selector_forms_accepted():
    for ident in ("serial=ABC1234", "uuid=00000000-1111-2222-3333-444444444444", "id=8"):
        assert make_config(display={"backend": "m1ddc", "identifier": ident}).display.identifier


def test_tilde_expansion():
    cfg = make_config(auth={"token_file": "~/x/token"})
    assert cfg.auth.token_file is not None and "~" not in str(cfg.auth.token_file)
