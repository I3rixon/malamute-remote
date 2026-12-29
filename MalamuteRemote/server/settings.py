"""Server settings: settings.json next to this file, defaults for missing keys."""

import json
from pathlib import Path

PATH = Path(__file__).with_name("settings.json")
DEFAULTS = {
    "lo_offset": {"CW": 0, "LSB": 0, "USB": 0},  # IQ centre = rig VFO + offset, Hz
    "swap_iq": True,   # the radio's left channel is Q (ExtIO_Malamute/README.md)
    "s_cal": -25.0,    # dBm = dBFS + s_cal
}


def load(path=PATH):
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    out = {**DEFAULTS, **data}
    out["lo_offset"] = {**DEFAULTS["lo_offset"], **data.get("lo_offset", {})}
    return out
