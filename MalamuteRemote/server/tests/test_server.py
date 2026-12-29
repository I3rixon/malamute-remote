import asyncio
import json
import socket
import struct
import time
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

import settings
from malamute_server import RadioServer, discovery, is_local
from rig import SimRig
from source import Source


class CountingRig(SimRig):
    def __init__(self):
        super().__init__()
        self.is_open, self.opened = False, 0

    def open(self):
        self.is_open, self.opened = True, self.opened + 1
        super().open()

    def close(self):
        self.is_open = False
        super().close()


@asynccontextmanager
async def running(rig=None, **over):
    rig = rig or CountingRig()
    srv = RadioServer(lambda cb: Source("test", cb), rig,
                      {**settings.DEFAULTS, "swap_iq": False, **over})
    async with srv.serve("127.0.0.1", 0) as port:
        yield srv, rig, f"ws://127.0.0.1:{port}"


async def say(ws, **cmd):
    await ws.send(json.dumps(cmd))


async def state(ws, cond=lambda s: True, timeout=5):
    async with asyncio.timeout(timeout):
        while True:
            m = await ws.recv()
            if isinstance(m, str):
                s = json.loads(m)
                if s["t"] == "state" and cond(s):
                    return s


async def error(ws):
    async with asyncio.timeout(3):
        while True:
            m = await ws.recv()
            if isinstance(m, str) and json.loads(m)["t"] == "error":
                return json.loads(m)["text"]


async def frames(ws, kind, seconds):
    out, end = [], time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        try:
            m = await asyncio.wait_for(ws.recv(), left)
        except TimeoutError:
            break
        if isinstance(m, bytes) and m[0] == kind:
            out.append(m)
    return out


async def hello(ws):
    await say(ws, t="hello", v=1)
    return await state(ws, lambda s: s["cat"] == "ok" and s["radio"] == "ok")


def run(coro):
    asyncio.run(coro)


def test_hello_gives_the_state():
    async def go():
        async with running() as (_, _, url), connect(url) as ws:
            s = await hello(ws)
            assert s["v"] == 1 and s["rate"] == 48000
            assert s["center"] == 14025000 and s["offset"] == 0 and s["mode"] == "CW"
            assert s["bw"] == 500 and s["tx"] is False and s["s"].startswith("S")
    run(go())


def test_other_version_is_refused():
    async def go():
        async with running() as (_, rig, url), connect(url) as ws:
            await say(ws, t="hello", v=2)
            assert "версії" in await error(ws)
            with pytest.raises(ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 3)
            assert rig.opened == 0
    run(go())


def test_tune_tap_mode_bandwidth():
    async def go():
        async with running() as (_, rig, url), connect(url) as ws:
            await hello(ws)
            await say(ws, t="tune", hz=7020000)
            await state(ws, lambda s: s["center"] == 7020000)
            await asyncio.sleep(1)  # the test signal at +5000 Hz fills the averaging window
            await say(ws, t="tap", hz=7024900, snap=300)
            s = await state(ws, lambda s: s["center"] != 7020000)
            assert abs(s["center"] - 7025000) <= 6
            await say(ws, t="bw", mode="USB", hz=2400)
            await say(ws, t="mode", mode="USB")
            s = await state(ws, lambda s: s["mode"] == "USB")
            assert s["bw"] == 2400
            await say(ws, t="tap", hz=7030123, snap=300)  # no snapping in SSB
            await state(ws, lambda s: s["center"] == 7030123)
    run(go())


def test_lo_offset_keeps_the_listening_point_on_the_vfo():
    async def go():
        async with running(lo_offset={"CW": -600, "LSB": 0, "USB": 100}) as (_, rig, url), connect(url) as ws:
            s = await hello(ws)
            assert (s["center"], s["offset"]) == (14024400, 600)
            await say(ws, t="mode", mode="USB")
            s = await state(ws, lambda s: s["mode"] == "USB")
            assert (s["center"], s["offset"]) == (14025100, -100)
    run(go())


def test_knob_on_the_radio_is_followed():
    async def go():
        async with running() as (_, rig, url), connect(url) as ws:
            await hello(ws)
            rig.hz, rig.mode = 3530000, "LSB"
            s = await state(ws, lambda s: s["center"] == 3530000)
            assert s["mode"] == "LSB" and s["bw"] == 2700
    run(go())


def test_without_cat_only_the_listening_point_moves():
    async def go():
        rig = CountingRig()
        rig.cat = "busy"
        async with running(rig) as (_, _, url), connect(url) as ws:
            await say(ws, t="hello", v=1)
            s = await state(ws, lambda s: s["radio"] == "ok")
            assert s["cat"] == "busy" and s["center"] is None
            await say(ws, t="tune", hz=7000000)
            assert "недоступне" in await error(ws)
            await say(ws, t="mode", mode="LSB")
            await say(ws, t="offset", hz=-8000, snap=60)
            await state(ws, lambda s: s["offset"] == -8000 and s["mode"] == "LSB")
            assert rig.hz == 14025000 and rig.mode == "CW"
    run(go())


def test_audio_rate():
    async def go():
        async with running() as (_, _, url), connect(url) as ws:
            await hello(ws)
            assert await frames(ws, 1, 0.3) == []
            await say(ws, t="listen", on=True)
            got = await frames(ws, 1, 3)
            samples = sum((len(f) - 5) // 2 for f in got)
            assert abs(samples / 3 - 48000) < 48000 * 0.07
            seq = [struct.unpack_from("<I", f, 1)[0] for f in got]
            assert seq == list(range(seq[0], seq[0] + len(seq)))
    run(go())


def test_spectrum_rate_and_view():
    async def go():
        async with running() as (_, _, url), connect(url) as ws:
            await hello(ws)
            await say(ws, t="view", on=True, lo=4000, hi=6000, n=200)
            got = await frames(ws, 2, 2)
            assert 14 <= len(got) <= 26
            assert struct.unpack_from("<iiH", got[-1], 1) == (4000, 6000, 200)
            assert len(got[-1]) == 11 + 200
            await say(ws, t="view", on=False, lo=0, hi=1, n=1)
            await asyncio.sleep(0.3)
            await frames(ws, 2, 0.1)
            assert await frames(ws, 2, 0.5) == []
    run(go())


def test_garbage_does_not_break_the_link():
    async def go():
        async with running() as (_, _, url), connect(url) as ws:
            await hello(ws)
            for junk in ("x", '{"t":"tx"}', b"\x00", '{"t":"tune","hz":1e9}'):
                await ws.send(junk)
                await error(ws)
            await say(ws, t="tune", hz=7000000)
            await state(ws, lambda s: s["center"] == 7000000)
    run(go())


def test_second_phone_replaces_the_first():
    async def go():
        async with running() as (_, rig, url), connect(url) as a, connect(url) as b:
            await hello(a)
            await hello(b)
            with pytest.raises(ConnectionClosed) as e:
                while True:
                    await asyncio.wait_for(a.recv(), 3)
            assert e.value.rcvd.code == 4001
            await asyncio.sleep(0.3)
            assert rig.is_open
            await say(b, t="tune", hz=7000000)
            await state(b, lambda s: s["center"] == 7000000)
    run(go())


def test_cat_port_is_open_only_with_a_phone():
    async def go():
        async with running() as (_, rig, url):
            assert not rig.is_open
            for _ in range(2):
                async with connect(url) as ws:
                    await hello(ws)
                    assert rig.is_open
                for _ in range(50):
                    if not rig.is_open:
                        break
                    await asyncio.sleep(0.05)
                assert not rig.is_open
    run(go())


def test_stalled_wifi_drops_old_sound():
    async def go():
        async with running() as (srv, _, url):
            sock = socket.socket()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
            sock.connect(("127.0.0.1", int(url.rsplit(":", 1)[1])))
            async with connect(url, sock=sock, max_queue=2) as ws:
                await hello(ws)
                await say(ws, t="listen", on=True)
                await frames(ws, 1, 0.5)
                await asyncio.sleep(4)  # nobody reads
                assert srv.backlog_s() <= 1.0
                got = await frames(ws, 1, 1.5)
                seq = [struct.unpack_from("<I", f, 1)[0] for f in got]
                gaps = [b - a for a, b in zip(seq, seq[1:]) if b != a + 1]
                assert gaps and sum(gaps) * 1024 / 48000 > 2
    run(go())


def test_only_the_home_network():
    assert all(map(is_local, ("192.168.1.20", "10.0.0.5", "172.16.3.4", "127.0.0.1", "::ffff:192.168.1.20", "fe80::1%5")))
    assert not any(map(is_local, ("8.8.8.8", "172.32.0.1", "2a00:1450::1", "", "x")))


def test_web_pages_cannot_connect():
    async def go():
        async with running() as (_, _, url):
            with pytest.raises(InvalidStatus):
                async with connect(url, origin="http://example.com"):
                    pass
    run(go())


def test_discovery_answers_with_the_port():
    async def go():
        async with discovery("127.0.0.1", 0, 8073) as port:
            loop = asyncio.get_running_loop()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setblocking(False)
                await loop.sock_sendto(s, b"junk", ("127.0.0.1", port))
                await loop.sock_sendto(s, b"MALAMUTE?", ("127.0.0.1", port))
                data, _ = await asyncio.wait_for(loop.sock_recvfrom(s, 100), 2)
                assert data == b"MALAMUTE 1 8073"
    run(go())
