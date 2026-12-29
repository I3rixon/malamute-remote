"""CAT to the Malamute: reads frequency, mode and TX flag, sets frequency and mode.

Receive only: nothing here can key the transmitter. IQViz/cat.py opens the port with
DTR and RTS low (the radio keys TX on them), and only FA / MD are ever written.
"""

import queue
import time
from dataclasses import dataclass

from iqviz import cat, iq_viewer

VID, PID = 0x0483, 0x5743
MODES = ("CW", "LSB", "USB")
SETTLE_S = 0.5  # answers that contradict a fresh command are ignored this long


@dataclass
class RigState:
    cat: str = "none"          # "ok", "busy" (another program has the port) or "none"
    hz: int | None = None
    mode: str | None = None    # CW / LSB / USB, None for anything else
    tx: bool = False


def find_port():
    from serial.tools import list_ports
    for p in list_ports.comports():
        if (p.vid, p.pid) == (VID, PID):
            return p.device
    return None


class _Client(cat.CatClient):
    """CatClient that looks the port up on every open and shields fresh commands."""

    def __init__(self, opener, find):
        super().__init__(opener)
        self.find = find
        self.fault = "none"
        self.fresh = {}  # "freq"/"mode" -> (value, time it was commanded)

    def _open(self):
        self.port = self.find()
        if self.port is None:
            self.fault = "none"
            raise OSError("radio port not found")
        while not self.writes.empty():  # commands meant for the lost connection
            self.writes.get_nowait()
        self.fault = "busy"
        port = super()._open()
        self.fault = "none"
        return port

    def command(self, kind, value, send):
        with self.lock:
            self.fresh[kind] = (value, time.monotonic())
            setattr(self, kind, value)
        send(value)

    def _handle(self, msg):
        r = cat.parse(msg)
        if r and r[0] in self.fresh:
            value, when = self.fresh[r[0]]
            if r[1] != value and time.monotonic() - when < SETTLE_S:
                return
        super()._handle(msg)


class Rig:
    def __init__(self, opener=None, find_port=find_port, poll=2.0, stale=6.0):
        cat.POLL_S = poll    # frequent CAT traffic adds spurs to the panorama
        cat.STALE_S = stale
        self.client = _Client(opener, find_port)

    def open(self):
        self.client.start(None, 9600)

    def close(self):
        self.client.stop()
        self.client.fault = "none"
        while True:
            try:
                self.client.writes.get_nowait()
            except queue.Empty:
                return

    def tune(self, hz):
        if type(hz) is not int or not iq_viewer.FREQ_MIN <= hz <= iq_viewer.FREQ_MAX:
            raise ValueError(f"bad frequency: {hz!r}")
        self._need_link()
        self.client.command("freq", hz, self.client.set_freq)

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError(f"bad mode: {mode!r}")
        self._need_link()
        self.client.command("mode", mode, self.client.set_mode)

    def _need_link(self):
        if not self.client.connected:
            raise RuntimeError("no CAT connection")

    def state(self):
        freq, mode, tx, connected, _ = self.client.state()
        if not connected or freq is None:
            return RigState(cat=self.client.fault)
        mode = "CW" if mode == "CW-R" else mode
        return RigState("ok", freq, mode if mode in MODES else None, tx)


class SimRig:
    """Stands in for the radio with --test and --wav."""

    def __init__(self):
        self.cat, self.hz, self.mode, self.tx = "ok", 14025000, "CW", False

    def open(self):
        pass

    def close(self):
        pass

    def tune(self, hz):
        self.hz = hz

    def set_mode(self, mode):
        self.mode = mode

    def state(self):
        return RigState("ok", self.hz, self.mode, self.tx) if self.cat == "ok" else RigState(self.cat)


class NoRig(SimRig):
    """--no-cat: listen inside the +-24 kHz only."""

    def __init__(self):
        super().__init__()
        self.cat = "none"
