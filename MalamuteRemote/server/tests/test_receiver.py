import struct

import numpy as np
import pytest

from receiver import Receiver

RATE = 47992.32
BLOCK = 1024


def tone(hz, amp=0.1, blocks=100, noise=1e-5):
    n = np.arange(BLOCK * blocks)
    z = amp * np.exp(2j * np.pi * hz * n / RATE)
    rng = np.random.default_rng(1)
    z = z + noise * (rng.standard_normal(len(n)) + 1j * rng.standard_normal(len(n)))
    return np.stack([z.real, z.imag], axis=1).astype(np.float32)


def run(rx, iq):
    return np.concatenate([rx.process(iq[k:k + BLOCK]) for k in range(0, len(iq), BLOCK)])


def peak_hz(audio):
    x = audio[-32768:].astype(float)
    s = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return np.argmax(s) * RATE / len(x)


@pytest.mark.parametrize("mode,offset,want", [("CW", 5000, 600), ("USB", 4000, 1000), ("LSB", 6000, 1000)])
def test_demodulates_to_the_expected_pitch(mode, offset, want):
    rx = Receiver(RATE)
    rx.set(mode=mode, offset=offset, bw=500 if mode == "CW" else 2700)
    audio = run(rx, tone(5000))
    assert audio.dtype == np.int16
    assert len(audio) == BLOCK * 100
    assert abs(peak_hz(audio) - want) <= 3


def test_keyed_signal_is_loud():
    # A steady carrier is turned down by the IQViz AGC (it looks like noise), keying is not.
    iq = tone(5000)
    on = (np.arange(len(iq)) // 3000) % 3 == 0
    iq[~on] *= 1e-4
    rx = Receiver(RATE)
    rx.set(mode="CW", offset=5000, bw=500)
    assert np.abs(run(rx, iq)[-32768:]).max() > 5000


def test_swap_mirrors_the_spectrum():
    rx = Receiver(RATE, swap=True)
    rx.set(mode="CW", offset=-5000, bw=500)
    assert abs(peak_hz(run(rx, tone(5000))) - 600) <= 3


def spectrum_peak(rx, lo, hi, n):
    row = rx.spectrum(lo, hi, n)
    assert len(row) == n
    a = np.frombuffer(row, np.uint8)
    return lo + (np.argmax(a) + 0.5) * (hi - lo) / n, a


def test_spectrum_of_the_visible_part():
    rx = Receiver(RATE)
    run(rx, tone(5000))
    hz, a = spectrum_peak(rx, 4000, 6000, 256)
    assert abs(hz - 5000) <= 10
    assert abs(a.max() * 0.5 - 140 - -20) <= 2  # 0.1 amplitude = -20 dBFS


def test_spectrum_full_span_keeps_narrow_peaks():
    rx = Receiver(RATE)
    run(rx, tone(5000))
    hz, a = spectrum_peak(rx, -24000, 24000, 300)
    assert abs(hz - 5000) <= 160
    assert abs(a.max() * 0.5 - 140 - -20) <= 2


def test_spectrum_outside_the_band_is_empty():
    rx = Receiver(RATE)
    run(rx, tone(5000))
    a = np.frombuffer(rx.spectrum(30000, 40000, 64), np.uint8)
    assert a.max() == 0


def test_snap():
    rx = Receiver(RATE)
    run(rx, tone(5000))
    assert abs(rx.snap(4900, 200) - 5000) <= 6
    assert rx.snap(3000, 100) == 3000


def test_smeter():
    rx = Receiver(RATE, s_cal=-25)
    rx.set(mode="CW", offset=5000, bw=500)
    run(rx, tone(5000))
    dbm, text = rx.smeter()
    assert abs(dbm - -45) <= 1
    assert text == "S9+30"


def test_mono_detection():
    rx = Receiver(RATE)
    iq = tone(5000)
    run(rx, iq)
    assert not rx.is_mono()
    run(rx, np.stack([iq[:, 0], iq[:, 0]], axis=1))
    assert rx.is_mono()
    run(rx, np.zeros_like(iq))
    assert not rx.is_mono()


def test_no_data_yet():
    rx = Receiver(RATE)
    assert rx.snap(100, 60) == 100
    assert not rx.is_mono()
    assert len(rx.spectrum(-24000, 24000, 100)) == 100
    rx.smeter()


def test_retuning_does_not_restart_filter_and_agc():
    """The server repeats mode and bandwidth on every retune; only a real change may reset the sound."""
    iq = tone(5000, noise=1e-3)
    outs = []
    for repeat in (False, True):
        rx = Receiver(RATE)
        rx.set(offset=4000.0, mode="USB", bw=2700.0)
        out = []
        for k in range(0, len(iq), BLOCK):
            if repeat and k // BLOCK % 10 == 5:
                rx.set(offset=4000.0, mode="USB", bw=2700.0)
            out.append(rx.process(iq[k:k + BLOCK]))
        outs.append(np.concatenate(out))
    assert np.array_equal(*outs)


def test_after_retuning_the_picture_stays_but_snapping_waits_for_new_data():
    rx = Receiver(RATE)
    run(rx, tone(5000))
    rx.flush()
    hz, a = spectrum_peak(rx, 4000, 6000, 256)
    assert abs(hz - 5000) <= 10 and a.max() > 200  # no black rows while the knob turns
    assert rx.snap(4900, 200) == 4900              # old signals are elsewhere now
    run(rx, tone(5000, blocks=9))
    assert abs(rx.snap(4900, 200) - 5000) <= 6


def band_noise(blocks=200, amp=1e-4):
    rng = np.random.default_rng(3)
    return (amp * rng.standard_normal((BLOCK * blocks, 2))).astype(np.float32)


def splash(audio):
    """Strongest 5 ms of sound above 6 kHz, where neither filter lets anything through: a click."""
    f = audio[:len(audio) // 256 * 256].astype(float).reshape(-1, 256) * np.hanning(256)
    return np.sqrt((np.abs(np.fft.rfft(f, axis=1))[:, 32:] ** 2).sum(axis=1)).max()


CW = dict(offset=5000.0, mode="CW", bw=500.0)
USB = dict(offset=4000.0, mode="USB", bw=2700.0)


@pytest.mark.parametrize("before,after", [
    (CW, dict(bw=250.0)), (CW, dict(bw=1000.0)), (USB, dict(bw=2100.0)), (CW, USB), (USB, CW)])
def test_changing_the_filter_does_not_click(before, after):
    iq = band_noise()
    rx = Receiver(RATE)
    rx.set(**before)
    old = run(rx, iq[:150 * BLOCK])[-75 * BLOCK:]
    rx.set(**after)
    new = run(rx, iq[150 * BLOCK:])
    assert len(new) == 50 * BLOCK
    settled = new[-25 * BLOCK:]
    usual = max(np.abs(old).max(), np.abs(settled).max())
    assert np.abs(new[:10 * BLOCK]).max() < 1.5 * usual  # no burst
    assert splash(np.concatenate([old[-BLOCK:], new[:10 * BLOCK]])) < 3 * max(splash(old), splash(settled))
    assert new[:480].std() > 0.3 * old.std()             # and no hole


def test_a_tone_in_both_filters_runs_on_through_the_change():
    iq = tone(5000, blocks=200, noise=1e-3)
    outs = []
    for change in (False, True):
        rx = Receiver(RATE)
        rx.set(**USB)
        a = run(rx, iq[:150 * BLOCK])
        if change:
            rx.set(bw=2100.0)
        outs.append(np.concatenate([a, run(rx, iq[150 * BLOCK:])])[149 * BLOCK:152 * BLOCK].astype(float))
    same, changed = outs
    assert np.corrcoef(same, changed)[0, 1] > 0.99       # same phase, so nothing cancels
    assert 0.7 < changed.std() / same.std() < 1.4


def test_quick_changes_before_the_next_block():
    iq = band_noise()
    rx = Receiver(RATE)
    rx.set(**CW)
    old = run(rx, iq[:150 * BLOCK])[-75 * BLOCK:]
    for bw in (250.0, 1000.0, 300.0):
        rx.set(bw=bw)
    rx.set(offset=5100.0)
    new = run(rx, iq[150 * BLOCK:])
    assert np.abs(new).max() < 1.5 * np.abs(old).max()
    assert rx.demod.bw == 300.0 and rx.demod.offset == 5100.0


def test_blocks_that_come_during_the_warm_up_are_not_lost():
    iq = tone(5008, blocks=200, noise=1e-3)  # 3 lost blocks turn 1008 Hz by half a period
    blocks = [iq[k:k + BLOCK] for k in range(0, len(iq), BLOCK)]
    outs = []
    for change in (False, True):
        rx = Receiver(RATE)
        rx.set(**USB)
        out = [rx.process(b) for b in blocks[:150]]
        rest = blocks[150:]
        if change:
            latest = rx.ring.latest

            def busy(n):  # the sound thread goes on while set() works
                got = latest(n)
                rx.ring.latest = latest
                out.extend(rx.process(rest.pop(0)) for _ in range(3))
                return got

            rx.ring.latest = busy
            rx.set(bw=2100.0)
        out += [rx.process(b) for b in rest]
        outs.append(np.concatenate(out)[152 * BLOCK:155 * BLOCK].astype(float))
    assert len(rest) == 47
    assert np.corrcoef(*outs)[0, 1] > 0.99
    assert splash(outs[1]) < 3 * splash(outs[0])
