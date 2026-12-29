"""Malamute Remote server: receive audio, spectrum and tuning for one phone on the home network."""

import argparse
import asyncio
import collections
import contextlib
import ctypes
import http
import ipaddress
import json
import logging
import socket

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

import protocol
import settings
from receiver import Receiver
from rig import NoRig, Rig, SimRig
from source import Source

TCP_PORT, UDP_PORT = 8073, 8074
TICK_S = 0.1            # spectrum rows and state
MAX_BACKLOG_S = 1.0     # sound waiting for a slow link; older sound is dropped
DEFAULT_BW = {"CW": 500, "LSB": 2700, "USB": 2700}
NO_CONTROL = "Керування недоступне: немає зв'язку з трансивером по CAT"

log = logging.getLogger("server")

_LOCAL = [ipaddress.ip_network(n) for n in
          ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
           "::1/128", "fe80::/10", "fc00::/7")]


def is_local(host):
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip.version == n.version and ip in n for n in _LOCAL)


class Phone:
    """Outgoing side of one connection. Sound has a bounded queue, the rest keeps only the newest."""

    def __init__(self, ws):
        self.ws = ws
        self.listen = False
        self.view = None
        self.seq = 0
        self.audio = collections.deque()
        self.queued = 0      # samples in self.audio
        self.texts = collections.deque(maxlen=20)
        self.state = None
        self.row = None
        self.wake = asyncio.Event()

    def push_audio(self, samples, rate):
        self.audio.append((self.seq, samples))
        self.seq += 1
        self.queued += len(samples)
        while self.queued > MAX_BACKLOG_S * rate:
            self.queued -= len(self.audio.popleft()[1])
        self.wake.set()

    def set_listen(self, on):
        self.listen = on
        if not on:
            self.audio.clear()
            self.queued = 0

    async def writer(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            while True:
                if self.texts:
                    await self.ws.send(self.texts.popleft())
                elif self.state is not None:
                    text, self.state = self.state, None
                    await self.ws.send(text)
                elif self.audio:
                    seq, samples = self.audio.popleft()
                    self.queued -= len(samples)
                    await self.ws.send(protocol.audio_frame(seq, samples))
                elif self.row is not None:
                    row, self.row = self.row, None
                    await self.ws.send(row)
                else:
                    break


class RadioServer:
    def __init__(self, make_source, rig, cfg):
        self.source = make_source(self._on_block)
        self.rate = self.source.rate
        self.rig = rig
        self.lo_offset = cfg["lo_offset"]
        self.rx = Receiver(self.rate, swap=cfg["swap_iq"], s_cal=cfg["s_cal"])
        self.bw = dict(DEFAULT_BW)
        self.mode = "CW"
        self.offset = 0
        self.vfo = None         # None = CAT gives no frequency
        self.phone = None
        self.rig_open = False
        self.rig_lock = asyncio.Lock()
        self.loop = None
        self._apply()

    # ---------- radio side ----------

    def _on_block(self, block):  # sound thread
        audio = self.rx.process(block)
        if self.loop is not None:
            with contextlib.suppress(RuntimeError):  # loop closed on shutdown
                self.loop.call_soon_threadsafe(self._deliver, audio)

    def _deliver(self, audio):
        if self.phone is not None and self.phone.listen:
            self.phone.push_audio(audio, self.rate)

    def backlog_s(self):
        return self.phone.queued / self.rate if self.phone else 0.0

    def _apply(self):
        self.rx.set(offset=float(self.offset), mode=self.mode, bw=float(self.bw[self.mode]))

    @property
    def center(self):
        return None if self.vfo is None else self.vfo + self.lo_offset[self.mode]

    def _follow_rig(self):
        """Take frequency and mode from the radio."""
        st = self.rig.state()
        if st.cat != "ok":
            self.vfo = None
            return st
        old = (self.center, self.mode, self.offset)
        self.mode = st.mode or self.mode
        self.vfo = st.hz
        self.offset = -self.lo_offset[self.mode]
        if (self.center, self.mode, self.offset) != old:
            if self.center != old[0]:
                self.rx.flush()
            self._apply()
        return st

    async def _sync_rig_port(self):
        """The COM port is held only while a phone is connected."""
        async with self.rig_lock:
            want = self.phone is not None
            if want != self.rig_open:
                self.rig_open = want
                await asyncio.to_thread(self.rig.open if want else self.rig.close)

    # ---------- phone side ----------

    def _state(self):
        st = self._follow_rig()
        radio = "none" if not self.source.ok else "mono" if self.rx.is_mono() else "ok"
        dbm, s = self.rx.smeter() if radio != "none" else (-200, "S0")
        return {"t": "state", "v": protocol.VERSION, "rate": round(self.rate), "radio": radio,
                "cat": st.cat, "center": self.center, "offset": self.offset, "mode": self.mode,
                "bw": self.bw[self.mode], "dbm": round(dbm), "s": s, "tx": st.tx}

    async def _ticker(self, phone):
        last = None
        while True:
            state = self._state()
            if state != last:
                last = state
                phone.state = json.dumps(state)
                phone.wake.set()
            if phone.view and state["radio"] != "none":
                lo, hi, n = phone.view
                phone.row = protocol.spectrum_frame(lo, hi, self.rx.spectrum(lo, hi, n))
                phone.wake.set()
            await asyncio.sleep(TICK_S)

    def _command(self, phone, c):
        """Run one checked command. Returns an error text or None."""
        kind = c["t"]
        if kind == "listen":
            phone.set_listen(c["on"])
        elif kind == "view":
            phone.view = (c["lo"], c["hi"], c["n"]) if c["on"] else None
            if not c["on"]:
                phone.row = None
        elif kind == "bw":
            self.bw[c["mode"]] = c["hz"]
            self._apply()
        elif kind == "mode":
            if self.vfo is not None:
                self.rig.set_mode(c["mode"])
                self._follow_rig()
            else:
                self.mode = c["mode"]
                self._apply()
        elif kind == "offset":
            if self.vfo is None:
                self.offset = round(self._snap(c["hz"], c["snap"]))
                self._apply()
        elif kind in ("tune", "tap"):
            if self.vfo is None:
                return NO_CONTROL
            hz = c["hz"]
            if kind == "tap" and abs(hz - self.center) <= protocol.SPAN:
                hz = self.center + round(self._snap(hz - self.center, c["snap"]))
            self.rig.tune(hz)
            self._follow_rig()
        return None

    def _snap(self, offset, width):
        return self.rx.snap(offset, width) if self.mode == "CW" and width else offset

    async def _handle(self, ws):
        phone = Phone(ws)
        greeted = False
        tasks = [asyncio.create_task(phone.writer())]
        try:
            async for text in ws:
                try:
                    c = protocol.parse(text)
                    if not greeted:
                        if c["t"] != "hello":
                            raise ValueError("hello first")
                        if c["v"] != protocol.VERSION:
                            await ws.send(json.dumps({"t": "error", "text":
                                "Різні версії застосунку й сервера, оновіть застосунок"}))
                            await ws.close(4002, "version")
                            return
                        greeted = True
                        old, self.phone = self.phone, phone
                        if old is not None:
                            asyncio.create_task(old.ws.close(4001, "replaced"))
                        log.info("phone connected: %s", ws.remote_address[0])
                        await self._sync_rig_port()
                        tasks.append(asyncio.create_task(self._ticker(phone)))
                        continue
                    if self.phone is not phone:
                        continue
                    problem = self._command(phone, c)
                except (ValueError, RuntimeError) as e:
                    log.warning("command refused: %s", e)
                    problem = f"Команду не прийнято: {e}"
                if problem:
                    phone.texts.append(json.dumps({"t": "error", "text": problem}))
                    phone.wake.set()
        except ConnectionClosed:
            pass
        finally:
            for t in tasks:
                t.cancel()
            if self.phone is phone:
                self.phone = None
                log.info("phone disconnected")
            await self._sync_rig_port()

    @staticmethod
    def _guard(ws, request):
        if not is_local(ws.remote_address[0]):
            return ws.respond(http.HTTPStatus.FORBIDDEN, "home network only\n")
        ws.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
        return None

    @contextlib.asynccontextmanager
    async def serve(self, host, port):
        self.loop = asyncio.get_running_loop()
        self.source.start()
        try:
            # origins=[None]: web pages (which always send Origin) are refused.
            async with serve(self._handle, host, port, process_request=self._guard, origins=[None],
                             compression=None, max_size=65536, write_limit=8192,
                             ping_interval=5, ping_timeout=10) as server:
                yield server.sockets[0].getsockname()[1]
        finally:
            self.loop = None
            await asyncio.to_thread(self.source.stop)
            await self._sync_rig_port()


class _Discovery(asyncio.DatagramProtocol):
    def __init__(self, tcp_port):
        self.answer = f"MALAMUTE {protocol.VERSION} {tcp_port}".encode()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data == b"MALAMUTE?" and is_local(addr[0]):
            self.transport.sendto(self.answer, addr)


@contextlib.asynccontextmanager
async def discovery(host, port, tcp_port):
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: _Discovery(tcp_port), local_addr=(host, port))
    try:
        yield transport.get_extra_info("sockname")[1]
    finally:
        transport.close()


def keep_awake():
    """Windows does not sleep while this thread lives (the screen still may turn off)."""
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def raise_priority():
    """Sound keeps flowing while other programs load the PC."""
    ABOVE_NORMAL = 0x8000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    if not kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), ABOVE_NORMAL):
        log.warning("priority not raised: error %d", ctypes.get_last_error())


def home_addresses():
    infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    return sorted({i[4][0] for i in infos if is_local(i[4][0]) and not i[4][0].startswith(("127.", "169.254."))})


async def main_async(args):
    kind = "wav" if args.wav else "test" if args.test else "device"
    rig = NoRig() if args.no_cat else Rig() if kind == "device" else SimRig()
    cfg = settings.load()
    if kind == "test":
        cfg["swap_iq"] = False
    server = RadioServer(lambda cb: Source(kind, cb, wav=args.wav), rig, cfg)
    async with server.serve(args.host, TCP_PORT), discovery(args.host, UDP_PORT, TCP_PORT):
        for ip in home_addresses():
            log.info("address for the phone: %s:%d", ip, TCP_PORT)
        await asyncio.Future()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--test", action="store_true", help="synthetic signal and radio")
    ap.add_argument("--wav", help="stereo IQ recording instead of the radio")
    ap.add_argument("--no-cat", action="store_true", help="leave the COM port alone")
    ap.add_argument("--host", default="0.0.0.0", help="127.0.0.1 = this PC only")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    keep_awake()
    raise_priority()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
