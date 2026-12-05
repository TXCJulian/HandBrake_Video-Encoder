"""Shared stand-ins for the base image's encoder map and its two binaries."""

import json

from app import config, encoder_map, encoders

HDR_BIN = "/usr/local/bin/HandBrakeCLI-hdr"

HDR_HELP = """   -e, --encoder <string>  Select video encoder:
                               x264
                               svt_av1
                               svt_av1_10bit
   -q, --quality <float>   Set video quality
"""

SVT_PRESETS = """Available --encoder-preset values for '{encoder}' encoder:
    -1
    0
    4
    13
HandBrake has exited.
"""

MAP = {
    "schema": 1,
    "svt_av1_hdr_version": "4.3.1",
    "virtual_encoders": {
        "svt_av1_hdr": {"binary": HDR_BIN, "encoder": "svt_av1"},
        "svt_av1_hdr_10bit": {"binary": HDR_BIN, "encoder": "svt_av1_10bit"},
    },
}


def write_map(tmp_path, monkeypatch, content=None):
    """Point the service at an encoders.json; *content* defaults to MAP."""
    path = tmp_path / "encoders.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content or MAP))
    monkeypatch.setattr(config, "ENCODER_MAP_PATH", str(path))
    encoder_map.reset_cache()


def fake_binaries(monkeypatch, stock_help, hdr_help=HDR_HELP, hdr_missing=False, seen=None):
    """subprocess.run stand-in for ``app.encoders`` answering per binary (cmd[0])."""

    def _run(cmd, *_a, **_k):
        if seen is not None:
            seen.append(list(cmd))
        if cmd[0] == HDR_BIN:
            if hdr_missing:
                raise FileNotFoundError(HDR_BIN)
            if "--help" in cmd:
                return type("R", (), {"returncode": 0, "stdout": hdr_help, "stderr": ""})()
            # Like the real binary, the header names the encoder asked about.
            presets = SVT_PRESETS.format(encoder=cmd[-1])
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": presets})()
        return type("R", (), {"returncode": 0, "stdout": stock_help, "stderr": ""})()

    monkeypatch.setattr(encoders.subprocess, "run", _run)
