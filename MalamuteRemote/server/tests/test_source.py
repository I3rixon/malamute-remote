import time

import numpy as np

from source import Source


def wait(cond, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class FakeAudio:
    """Stands in for sounddevice: one input that can vanish and come back."""

    def __init__(self):
        self.index = 3
        self.opened = []
        self.rescans = 0

    def find(self):
        return self.index

    def rescan(self):
        self.rescans += 1

    def open(self, index, callback):
        self.opened.append(index)
        self.callback = callback
        return self

    def close(self):
        self.callback = None


def test_reconnects_when_the_radio_comes_back_under_another_index():
    audio, blocks = FakeAudio(), []
    s = Source("device", blocks.append, audio=audio, timeout=0.15, retry=0.05)
    s.start()
    try:
        assert wait(lambda: audio.opened == [3])
        audio.callback(np.zeros((1024, 2), np.float32))
        assert wait(lambda: s.ok and len(blocks) == 1)
        audio.index = None                      # unplugged: blocks stop
        assert wait(lambda: not s.ok)
        time.sleep(0.2)
        assert not s.ok
        audio.index = 7
        assert wait(lambda: audio.opened[-1] == 7)
        audio.callback(np.ones((1024, 2), np.float32))
        assert wait(lambda: s.ok and len(blocks) == 2)
        assert audio.rescans > 0
    finally:
        s.stop()


def test_open_error_is_retried():
    audio, tries = FakeAudio(), []

    def bad_open(index, callback):
        tries.append(index)
        raise OSError("device busy")

    audio.open = bad_open
    s = Source("device", lambda b: None, audio=audio, timeout=0.1, retry=0.02)
    s.start()
    assert wait(lambda: len(tries) >= 3)
    assert not s.ok
    s.stop()


def test_synthetic_source_is_paced():
    blocks = []
    s = Source("test", blocks.append)
    t0 = time.monotonic()
    s.start()
    time.sleep(1.0)
    s.stop()
    rate = sum(map(len, blocks)) / (time.monotonic() - t0)
    assert s.rate * 0.85 < rate < s.rate * 1.15
