"""Kenwood TS-480 CAT client: polls FA (VFO A) and MD (mode) in a background thread.

Commands are ASCII, terminated by ';':
  FA;               -> FA00007091040;   VFO A frequency, 11 digits, Hz
  MD;               -> MD3;             mode digit (see RIG_MODES)
  IF;               -> IF<37 chars>;    status; [2:13] freq, [28] TX flag, [29] mode
  FA00014025000;    set VFO A
"""

import queue
import threading
import time

RIG_MODES = {"1": "LSB", "2": "USB", "3": "CW", "4": "FM", "5": "AM",
             "6": "FSK", "7": "CW-R", "9": "FSK-R"}
POLL_S = 0.25
STALE_S = 2.0  # no valid reply for this long = rig not responding


def list_serial_ports():
    from serial.tools import list_ports
    return [(p.device, p.description) for p in sorted(list_ports.comports(), key=lambda p: p.device)]


def parse(msg):
    """One reply without ';' -> ("freq", hz) / ("mode", name) / None."""
    if msg.startswith("FA") and len(msg) == 13 and msg[2:].isdigit():
        return "freq", int(msg[2:])
    if msg.startswith("MD") and len(msg) == 3:
        return "mode", RIG_MODES.get(msg[2], msg[2])
    if msg.startswith("IF") and len(msg) == 37 and msg[2:13].isdigit():
        return "tx", msg[28] == "1"
    return None


class CatClient:
    def __init__(self, opener=None):
        self.opener = opener  # for tests; default serial.Serial
        self.lock = threading.Lock()
        self.writes = queue.SimpleQueue()
        self.thread = None
        self.stop_evt = threading.Event()
        self.port = None
        self.baud = 9600
        self.freq = None
        self.mode = None
        self.tx = False
        self.error = ""
        self.last_rx = 0.0

    @property
    def connected(self):
        return self.thread is not None and time.monotonic() - self.last_rx < STALE_S

    def start(self, port, baud):
        self.stop()
        self.port, self.baud = port, baud
        self.freq = self.mode = None
        self.tx = False
        self.error = ""
        self.last_rx = 0.0
        self.stop_evt.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        if self.thread is not None:
            self.stop_evt.set()
            self.thread.join(timeout=2)
            self.thread = None

    def set_freq(self, hz):
        self.writes.put(f"FA{int(round(hz)):011d};")

    def set_mode(self, name):
        digit = {v: k for k, v in RIG_MODES.items()}.get(name)
        if digit:
            self.writes.put(f"MD{digit};")

    def _open(self):
        if self.opener is not None:
            return self.opener(self.port, self.baud)
        import serial
        # DTR/RTS must stay low: the Malamute keys TX on them, and pyserial
        # raises both on open by default. Set before open() so they never pulse.
        s = serial.Serial()
        s.port = self.port
        s.baudrate = self.baud
        s.timeout = 0.05
        s.write_timeout = 0.5
        s.dtr = False
        s.rts = False
        s.open()
        return s

    def _run(self):
        while not self.stop_evt.is_set():
            try:
                s = self._open()
            except Exception as e:  # port missing or busy (another program has it)
                self.error = str(e)
                self.stop_evt.wait(2.0)
                continue
            self.error = ""
            buf = ""
            last_poll = 0.0
            try:
                while not self.stop_evt.is_set():
                    while True:
                        try:
                            s.write(self.writes.get_nowait().encode())
                        except queue.Empty:
                            break
                    now = time.monotonic()
                    if now - last_poll >= POLL_S:
                        s.write(b"FA;MD;IF;")
                        last_poll = now
                    data = s.read(256)  # returns after the 50 ms timeout
                    if data:
                        buf += data.decode("ascii", "replace")
                    while ";" in buf:
                        msg, buf = buf.split(";", 1)
                        self._handle(msg.strip())
                    if len(buf) > 512:  # garbage without terminators
                        buf = ""
            except Exception as e:  # unplugged mid-session
                self.error = str(e)
            finally:
                try:
                    s.close()
                except Exception:
                    pass
            self.stop_evt.wait(1.0)

    def _handle(self, msg):
        r = parse(msg)
        if r is None:
            return
        with self.lock:
            if r[0] == "freq":
                self.freq = r[1]
            elif r[0] == "mode":
                self.mode = r[1]
            else:
                self.tx = r[1]
            self.last_rx = time.monotonic()

    def state(self):
        with self.lock:
            return self.freq, self.mode, self.tx, self.connected, self.error
