"""Wire format, version 1. Commands from the phone are checked here and nowhere else."""

import json
import struct

from iqviz import iq_viewer as iq
from rig import MODES

VERSION = 1
SPAN = 24000        # Hz either side of the centre
MAX_POINTS = 1024


def _int(lo, hi):
    return lambda v: type(v) is int and lo <= v <= hi


_freq, _off, _snap = _int(iq.FREQ_MIN, iq.FREQ_MAX), _int(-SPAN, SPAN), _int(0, 3000)
_bool, _mode = (lambda v: type(v) is bool), (lambda v: type(v) is str and v in MODES)

COMMANDS = {
    "hello": {"v": _int(0, 1 << 30)},
    "tune": {"hz": _freq},
    "tap": {"hz": _freq, "snap": _snap},
    "offset": {"hz": _off, "snap": _snap},
    "mode": {"mode": _mode},
    "bw": {"mode": _mode, "hz": _int(50, 5000)},
    "listen": {"on": _bool},
    "view": {"on": _bool, "lo": _off, "hi": _off, "n": _int(1, MAX_POINTS)},
}


def parse(text):
    """JSON text -> checked dict; ValueError for anything else."""
    if not isinstance(text, str):
        raise ValueError("binary command")
    try:
        msg = json.loads(text)
    except RecursionError:
        raise ValueError("nested too deep") from None
    kind = msg.get("t") if isinstance(msg, dict) else None
    if not isinstance(kind, str) or kind not in COMMANDS:
        raise ValueError("unknown command")
    out = {"t": kind}
    for key, good in COMMANDS[kind].items():
        if key not in msg or not good(msg[key]):
            raise ValueError(f"{kind}: bad {key}")
        out[key] = msg[key]
    if kind == "view" and out["lo"] >= out["hi"]:
        raise ValueError("view: lo >= hi")
    return out


def audio_frame(seq, samples):
    return struct.pack("<BI", 1, seq & 0xFFFFFFFF) + samples.astype("<i2").tobytes()


def spectrum_frame(lo, hi, row):
    return struct.pack("<BiiH", 2, lo, hi, len(row)) + row
