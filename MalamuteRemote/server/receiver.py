"""IQ blocks -> audio, spectrum rows, S-meter and snap-to-signal.

All frequencies here are offsets in Hz from the IQ centre.
"""

import math

import numpy as np

from iqviz import iq_viewer as iq

FFT = 8192            # ~5.9 Hz per bin
AVERAGE = 4           # frames averaged for the S-meter and snapping (~0.7 s of keying)
SNAP_DB = 10          # a signal must stand this far above the local noise
SNAP_NOISE_HZ = 1500  # noise is estimated this far around the tap
ROW_FLOOR_DB = -140.0  # spectrum byte = (dBFS + 140) * 2
WARMUP_S = 0.5        # a new filter first hears this much of the past
WARMUP_BLOCK = 1024   # in short pieces, so the sound thread gets its turn
FADE_S = 0.01         # change from the old filter to the new one


class Receiver:
    def __init__(self, rate, swap=False, s_cal=iq.SCAL_DEFAULT):
        self.rate = rate
        self.swap = swap
        self.s_cal = s_cal
        self.demod = iq.Demod(rate)  # latest settings
        self.playing = self.demod    # what is heard; process() moves it on to self.demod
        self.demod_from = 0          # first sample self.demod has not heard yet
        self.window = np.hanning(FFT)
        self.freqs = np.fft.fftshift(np.fft.fftfreq(FFT, 1 / rate))
        self.ring = iq.Ring(1 << 16)
        self.flush()

    def set(self, **kw):
        """offset (Hz), mode (CW/LSB/USB), bw (Hz)."""
        changed = {k: v for k, v in kw.items() if getattr(self.demod, k) != v}
        if {"mode", "bw"} & changed.keys():
            self._new_filter(changed)
        elif changed:
            self.demod.set(**changed)

    def _new_filter(self, changed):
        """Demod restarts its filter and AGC on a new mode or bandwidth, which gives a loud click.

        So a second one is warmed up on the recent signal and process() fades over to it.
        """
        old = self.demod
        new = iq.Demod(self.rate)
        new.set(**{"offset": old.offset, "mode": old.mode, "bw": old.bw, **changed})
        data, total = self.ring.latest(int(WARMUP_S * self.rate))
        data = data[max(0, len(data) - total):]
        for k in range(0, len(data), WARMUP_BLOCK):
            new.process(self._complex(data[k:k + WARMUP_BLOCK]))
        self.demod_from = total
        if total == 0:
            self.playing = new
        self.demod = new  # last: from here on the sound thread may take it

    @staticmethod
    def _complex(block):
        return block[:, 0].astype(np.float64) + 1j * block[:, 1]

    def flush(self):
        """The centre moved: do not snap to signals received before this."""
        self.fresh = self.ring.total

    def process(self, block):
        if self.swap:
            block = block[:, ::-1]
        new = self.demod  # before the write: a filter that appears later has already heard this block
        self.ring.write(block)
        z = self._complex(block)
        audio = self.playing.process(z) if new is self.playing else self._fade(new, z)
        return (audio * 32767).astype(np.int16)

    def _fade(self, new, z):
        """Play z while going over from the old filter to the new one."""
        n = len(z)
        missed = self.ring.total - n - self.demod_from
        if missed > 0:  # blocks that came during the warm-up
            new.process(self._complex(self.ring.latest(missed + n)[0][:missed]))
        # Same oscillator phase in both, or a steady tone would dip in the middle of the fade.
        turn = self.playing.phase - new.phase
        new.phase += turn
        new.zi *= np.exp(1j * turn)
        audio, fresh = self.playing.process(z), new.process(z)
        self.playing = new
        m = min(n, int(FADE_S * self.rate))
        up = 0.5 - 0.5 * np.cos(np.pi * np.arange(m) / m)
        fresh[:m] = audio[:m] * (1 - up) + fresh[:m] * up
        return fresh

    def _power(self, frames):
        """Mean |FFT|^2, scaled so a full-scale complex tone is 1."""
        data, total = self.ring.latest(FFT * frames)
        frames = max(1, min(frames, total // FFT))
        z = (data[:, 0] + 1j * data[:, 1])[-FFT * frames:].reshape(frames, FFT)
        s = np.abs(np.fft.fft(z * self.window, axis=1)) / np.sum(self.window)
        return np.fft.fftshift(np.mean(s * s, axis=0))

    def spectrum(self, lo, hi, n):
        """n bytes covering lo..hi: the strongest bin under each point."""
        p = self._power(1)
        step = self.rate / FFT
        edges = (lo + (hi - lo) * np.arange(n + 1) / n - self.freqs[0]) / step + 0.5
        a = np.floor(edges[:-1]).astype(int)
        b = np.maximum(np.ceil(edges[1:]).astype(int), a + 1)
        inside = (a >= 0) & (b <= FFT)
        out = np.full(n, ROW_FLOOR_DB)
        if inside.any():
            a, b = a[inside], b[inside]
            width = int((b - a).max())
            idx = np.minimum(a[:, None] + np.arange(width), b[:, None] - 1)
            out[inside] = 10 * np.log10(p[idx].max(axis=1) + 1e-20)
        return np.clip((out - ROW_FLOOR_DB) * 2, 0, 255).astype(np.uint8).tobytes()

    def smeter(self):
        """(dBm, text) in the current passband."""
        d = self.demod
        lo, hi = iq.passband(d.mode, d.bw)
        amp = np.sqrt(self._power(1))
        dbfs = iq.band_power_dbfs(amp, self.freqs, d.offset + lo, d.offset + hi, self.window)
        dbm = dbfs + self.s_cal
        return dbm, iq.s_units(dbm)

    def snap(self, offset, width):
        """Frequency of the strongest signal within +-width, or offset itself."""
        frames = min(AVERAGE, (self.ring.total - self.fresh) // FFT)
        if frames < 1:
            return offset
        p = self._power(frames)
        near = np.abs(self.freqs - offset)
        area = p[near <= max(SNAP_NOISE_HZ, width)]
        idx = np.flatnonzero(near <= width)
        if len(area) == 0 or len(idx) == 0:
            return offset
        k = int(idx[np.argmax(p[idx])])
        if p[k] <= 1e-20 or p[k] < np.median(area) * 10 ** (SNAP_DB / 10):
            return offset
        shift = 0.0
        if 0 < k < FFT - 1:  # parabolic peak between bins
            a, b, c = (10 * math.log10(p[j] + 1e-20) for j in (k - 1, k, k + 1))
            if a - 2 * b + c < 0:
                shift = 0.5 * (a - c) / (a - 2 * b + c)
        return float(self.freqs[k] + shift * self.rate / FFT)

    def is_mono(self):
        """True when both channels carry the same audio (radio in AF mode)."""
        data, _ = self.ring.latest(FFT)
        if float(np.mean(data ** 2)) < 1e-14:
            return False
        _, _, _, phi = iq.balance_estimate(data[:, 0].astype(float), data[:, 1].astype(float))
        return abs(math.degrees(phi)) > iq.MONO_PHASE_DEG
