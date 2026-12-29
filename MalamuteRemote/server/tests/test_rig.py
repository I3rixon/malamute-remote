import re
import threading
import time

import pytest
import serial

from rig import Rig

ALLOWED = re.compile(r"^(FA;|MD;|IF;|FA\d{11};|MD[1-3];)*$")


def wait(cond, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class FakeRadio:
    """TS-480 answers as the Malamute gives them."""

    def __init__(self):
        self.hz, self.mode, self.tx = 14025000, "3", "0"
        self.sent = ""
        self.out = b""
        self.lock = threading.Lock()
        self.dead = False
        self.closed = False

    def write(self, data):
        if self.dead:
            raise OSError("device gone")
        with self.lock:
            for cmd in data.decode().split(";")[:-1]:
                self.sent += cmd + ";"
                if cmd == "FA":
                    self.say(f"FA{self.hz:011d};")
                elif cmd == "MD":
                    self.say(f"MD{self.mode};")
                elif cmd == "IF":
                    body = f"IF{self.hz:011d}"
                    self.say(body.ljust(28, "0") + self.tx + self.mode + "0000000;")
                elif cmd.startswith("FA"):
                    self.hz = int(cmd[2:])
                elif cmd.startswith("MD"):
                    self.mode = cmd[2:]

    def say(self, text):
        self.out += text.encode()

    def read(self, n):
        if self.dead:
            raise OSError("device gone")
        time.sleep(0.005)
        with self.lock:
            data, self.out = self.out[:n], self.out[n:]
        return data

    def close(self):
        self.closed = True


@pytest.fixture
def radio():
    return FakeRadio()


@pytest.fixture
def rig(radio):
    r = Rig(opener=lambda port, baud: radio, find_port=lambda: "COM6", poll=0.05)
    r.open()
    yield r
    r.close()


def test_reads_frequency_mode_and_tx(rig, radio):
    assert wait(lambda: rig.state().cat == "ok" and rig.state().mode == "CW")
    assert rig.state().hz == 14025000
    assert rig.state().tx is False
    radio.hz, radio.mode, radio.tx = 7100000, "1", "1"
    assert wait(lambda: rig.state().tx)
    assert wait(lambda: (rig.state().hz, rig.state().mode) == (7100000, "LSB"))


def test_tune_and_mode_write_exact_commands(rig, radio):
    assert wait(lambda: rig.state().cat == "ok")
    rig.tune(14025300)
    rig.set_mode("USB")
    assert rig.state().hz == 14025300 and rig.state().mode == "USB"  # shown at once
    assert wait(lambda: "FA00014025300;" in radio.sent and "MD2;" in radio.sent)
    assert ALLOWED.match(radio.sent)


@pytest.mark.parametrize("hz", [29_999, 60_000_001, -1, 14025000.5, float("nan"), "14025000", True, None])
def test_bad_frequency_is_refused(rig, radio, hz):
    with pytest.raises(ValueError):
        rig.tune(hz)
    time.sleep(0.15)
    assert not re.search(r"FA\d", radio.sent)


@pytest.mark.parametrize("mode", ["TX", "AM", "", None, "CW;TX"])
def test_bad_mode_is_refused(rig, radio, mode):
    with pytest.raises(ValueError):
        rig.set_mode(mode)
    time.sleep(0.15)
    assert not re.search(r"MD\d", radio.sent)


def test_stale_answer_right_after_tuning_is_ignored(rig, radio):
    assert wait(lambda: rig.state().cat == "ok")
    rig.tune(14025300)
    with radio.lock:
        radio.say("FA00014025000;")  # was already on its way
    seen = set()
    end = time.monotonic() + 0.3
    while time.monotonic() < end:
        seen.add(rig.state().hz)
        time.sleep(0.002)
    assert seen == {14025300}


def test_refused_change_shows_the_real_frequency_later(rig, radio):
    assert wait(lambda: rig.state().cat == "ok")
    rig.tune(14025300)
    wait(lambda: radio.hz == 14025300)
    radio.hz = 14000000  # the knob was turned
    assert wait(lambda: rig.state().hz == 14000000, 2)


def test_no_port_and_busy_port():
    r = Rig(opener=None, find_port=lambda: None, poll=0.05)
    r.open()
    assert r.state().cat == "none"
    r.close()

    def busy(port, baud):
        raise serial.SerialException("could not open port 'COM6': PermissionError(13, 'Access is denied.')")

    r = Rig(opener=busy, find_port=lambda: "COM6", poll=0.05)
    r.open()
    assert wait(lambda: r.state().cat == "busy")
    r.close()


def test_reconnects_under_a_new_port_number(radio):
    radios, ports = {"COM6": radio}, ["COM6"]
    opened = []

    def opener(port, baud):
        opened.append(port)
        return radios[port]

    r = Rig(opener=opener, find_port=lambda: ports[0], poll=0.05, stale=0.4)
    r.open()
    assert wait(lambda: r.state().cat == "ok")
    radio.dead, ports[0] = True, None
    assert wait(lambda: r.state().cat == "none")
    radios["COM4"], ports[0] = FakeRadio(), "COM4"
    assert wait(lambda: r.state().cat == "ok")
    assert opened[-1] == "COM4"
    r.close()


def test_closed_rig_frees_the_port(radio):
    r = Rig(opener=lambda p, b: radio, find_port=lambda: "COM6", poll=0.05)
    r.open()
    assert wait(lambda: r.state().cat == "ok")
    r.close()
    assert radio.closed
    n = len(radio.sent)
    time.sleep(0.15)
    assert len(radio.sent) == n
    assert r.state().cat == "none"


def test_dtr_and_rts_are_low_before_the_port_opens(monkeypatch):
    """They key the transmitter."""
    at_open = []

    class Spy(FakeRadio):
        dtr = rts = True  # pyserial's default

        def open(self):
            at_open.append((self.port, self.dtr, self.rts))

    monkeypatch.setattr(serial, "Serial", Spy)
    r = Rig(find_port=lambda: "COM6", poll=0.05)
    r.open()
    assert wait(lambda: r.state().cat == "ok")
    r.close()
    assert at_open == [("COM6", False, False)]
