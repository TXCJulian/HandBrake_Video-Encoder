import json

import pytest

from app import config, encoder_map
from app.encoder_map import EncoderMapError, Target

HDR = "/usr/local/bin/HandBrakeCLI-hdr"
DOC = {
    "schema": 1,
    "handbrake_version": "1.11.2",
    "svt_av1_hdr_version": "4.3.1",
    "default_binary": "/usr/local/bin/HandBrakeCLI",
    "virtual_encoders": {
        "svt_av1_hdr": {"binary": HDR, "encoder": "svt_av1"},
        "svt_av1_hdr_10bit": {"binary": HDR, "encoder": "svt_av1_10bit"},
    },
}


@pytest.fixture(autouse=True)
def _fresh_map():
    encoder_map.reset_cache()
    yield
    encoder_map.reset_cache()


@pytest.fixture
def map_file(tmp_path, monkeypatch):
    """Point the service at a map file; write() replaces its content."""
    path = tmp_path / "encoders.json"
    monkeypatch.setattr(config, "ENCODER_MAP_PATH", str(path))

    def write(content) -> None:
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        encoder_map.reset_cache()

    return write


def test_resolve_virtual_returns_hdr_target(map_file):
    map_file(DOC)
    assert encoder_map.resolve("svt_av1_hdr_10bit") == Target(HDR, "svt_av1_10bit")


def test_resolve_unknown_uses_stock_binary(map_file, monkeypatch):
    map_file(DOC)
    monkeypatch.setattr(config, "HANDBRAKE_BIN", "/opt/stock/HandBrakeCLI")
    assert encoder_map.resolve("x264") == Target("/opt/stock/HandBrakeCLI", "x264")


def test_virtual_encoders_lists_the_map_in_order(map_file):
    map_file(DOC)
    assert list(encoder_map.virtual_encoders()) == ["svt_av1_hdr", "svt_av1_hdr_10bit"]


def test_missing_file_means_no_virtual_and_no_error(map_file):
    # map_file fixture points at a path that was never written.
    assert encoder_map.virtual_encoders() == {}
    assert encoder_map.load_error() is None
    assert encoder_map.resolve("svt_av1_hdr").encoder == "svt_av1_hdr"


def test_malformed_json_sets_load_error_and_offers_nothing(map_file):
    map_file("{not json")
    assert encoder_map.virtual_encoders() == {}
    assert encoder_map.load_error()


def test_a_broken_map_never_falls_back_to_stock_for_known_names(map_file, monkeypatch):
    # Not a fallback: with no map, the name stays as given, so HandBrake (and
    # the availability check before it) rejects it instead of encoding with
    # stock SVT-AV1.
    map_file("{not json")
    target = encoder_map.resolve("svt_av1_hdr")
    assert target.encoder == "svt_av1_hdr"


def test_entry_without_encoder_is_rejected():
    with pytest.raises(EncoderMapError):
        encoder_map.parse({"schema": 1, "virtual_encoders": {"svt_av1_hdr": {"binary": HDR}}})


def test_parse_rejects_non_string_binary():
    with pytest.raises(EncoderMapError):
        encoder_map.parse(
            {"schema": 1, "virtual_encoders": {"svt_av1_hdr": {"binary": 5, "encoder": "svt_av1"}}}
        )


def test_parse_rejects_unknown_schema():
    with pytest.raises(EncoderMapError):
        encoder_map.parse({**DOC, "schema": 2})


def test_hdr_version_is_read_from_the_map(map_file):
    map_file(DOC)
    assert encoder_map.svt_av1_hdr_version() == "4.3.1"
