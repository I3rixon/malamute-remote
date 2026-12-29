"""CW (Morse) decoder for complex IQ, fldigi-style.

Pipeline:
  1. Mix the tuned signal to 0 Hz, IIR low-pass, decimate to ~2 kHz.
  2. Narrow low-pass (bandwidth = bw), magnitude = envelope, decimate to ~1 kHz.
  3. Key detector in dB: tracks signal peak and noise floor, threshold halfway,
     with hysteresis and an SNR squelch.
  4. Timing: marks shorter than 2 dits are dots, longer are dashes. Gaps of
     2..5 dits end a character, longer gaps end a word. The dit length adapts
     from short marks, intra-character gaps and dashes/3 (auto WPM).
"""

import math
import queue
import threading

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

MORSE = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F", "--.": "G",
    "....": "H", "..": "I", ".---": "J", "-.-": "K", ".-..": "L", "--": "M", "-.": "N",
    "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R", "...": "S", "-": "T", "..-": "U",
    "...-": "V", ".--": "W", "-..-": "X", "-.--": "Y", "--..": "Z",
    "-----": "0", ".----": "1", "..---": "2", "...--": "3", "....-": "4",
    ".....": "5", "-....": "6", "--...": "7", "---..": "8", "----.": "9",
    ".-.-.-": ".", "--..--": ",", "..--..": "?", "-..-.": "/", "-...-": "=",
    "-....-": "-", ".----.": "'", "---...": ":", "-.-.-.": ";", ".--.-.": "@",
    "-.-.--": "!", "-.--.-": ")", ".-..-.": '"',
    # Prosigns
    ".-.-.": "<AR>", "...-.-": "<SK>", "-.--.": "<KN>", ".-...": "<AS>",
    "...-.": "<SN>", "-.-.-": "<KA>", "........": "<HH>",
}
ENCODE = {v: k for k, v in MORSE.items() if len(v) == 1}

ENV_RATE = 1000.0  # target envelope sample rate, Hz


def wpm_to_dit(wpm):
    """PARIS timing: dit = 1.2 / WPM seconds."""
    return 1.2 / wpm


def keying_envelope(text, wpm, rate, rise_ms=5.0):
    """0..1 keying envelope for `text`, with raised-cosine edges."""
    dit = int(round(wpm_to_dit(wpm) * rate))
    parts = []
    on = np.ones
    off = np.zeros
    for w, word in enumerate(text.upper().split()):
        if w:
            parts.append(off(6 * dit))  # 1 after element + 6 = 7
        for c, ch in enumerate(word):
            if c:
                parts.append(off(2 * dit))  # 1 after element + 2 = 3
            code = ENCODE.get(ch, "")
            for sym in code:
                parts.append(on(dit if sym == "." else 3 * dit))
                parts.append(off(dit))
    parts.append(off(7 * dit))
    env = np.concatenate(parts)
    k = max(1, int(rise_ms * 1e-3 * rate))
    win = np.hanning(2 * k + 1)
    return np.convolve(env, win / win.sum(), mode="same")


class CwDecoder:
    def __init__(self, rate):
        self.lock = threading.Lock()
        self.text = queue.SimpleQueue()
        self.rate = rate
        self.offset = 0.0      # signal frequency relative to LO, Hz
        self.bw = 100.0        # detector bandwidth, Hz
        self.wpm = 20.0        # start / fixed speed
        self.auto = True
        self.squelch_db = 11.0
        self.matched = True    # integrate over half a dit (better weak-signal copy)
        self.enabled = False
        self._build()

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            if {"rate", "bw"} & kw.keys():
                self._build()
            if "wpm" in kw:
                self.dit = wpm_to_dit(self.wpm)

    def _build(self):
        self.d1 = max(1, int(round(self.rate / (2 * ENV_RATE))))
        self.fs1 = self.rate / self.d1
        self.sos1 = butter(6, 300, fs=self.rate, output="sos")
        self.zi1 = (sosfilt_zi(self.sos1) * 0).astype(np.complex128)
        cut = min(self.bw / 2, 0.4 * self.fs1)
        self.sos2 = butter(4, cut, fs=self.fs1, output="sos")
        self.zi2 = (sosfilt_zi(self.sos2) * 0).astype(np.complex128)
        self.ph1 = 0
        self.ph2 = 0
        self.ma_len = 0
        self.ma_hist = np.zeros(0, np.complex128)
        self.fs_env = self.fs1 / 2
        self.phase = 0.0
        self._reset_detector()

    def _reset_detector(self):
        self.n = 0              # envelope samples processed
        self.noise = None       # dB
        self.peak = None        # dB
        self.keydown = False
        self.edge = 0           # sample index of last edge
        self.last_up = 0
        self.elements = ""
        self.space_done = True
        self.dit = wpm_to_dit(self.wpm)
        self.snr = 0.0
        self.sq_open = False

    def retune(self, offset):
        """New signal frequency: re-learn levels, keep the speed estimate."""
        with self.lock:
            self.offset = offset
            dit = self.dit
            self._reset_detector()
            self.dit = dit

    @property
    def current_wpm(self):
        return 1.2 / self.dit

    def process(self, z):
        with self.lock:
            n = len(z)
            w = -2 * np.pi * self.offset / self.rate
            osc = np.exp(1j * (self.phase + w * np.arange(n)))
            self.phase = (self.phase + w * n) % (2 * np.pi)
            y, self.zi1 = sosfilt(self.sos1, z * osc, zi=self.zi1)
            y = y[self.ph1::self.d1]
            self.ph1 = (self.ph1 - n) % self.d1
            m = len(y)
            y, self.zi2 = sosfilt(self.sos2, y, zi=self.zi2)
            if self.matched:
                y = self._moving_avg(y)
            env = np.abs(y[self.ph2::2])
            self.ph2 = (self.ph2 - m) % 2
            db = 20 * np.log10(env + 1e-12)
            for v in db:
                self._sample(float(v))

    def _moving_avg(self, y):
        """Coherent integration over half a dit (matched filter)."""
        want = max(1, int(round(0.5 * self.dit * self.fs1)))
        if self.ma_len == 0 or abs(want - self.ma_len) > 0.2 * self.ma_len:
            self.ma_len = want
            self.ma_hist = np.zeros(want, np.complex128)
        x = np.concatenate([self.ma_hist, y])
        c = np.cumsum(x)
        c = np.concatenate([[0], c])
        L = self.ma_len
        out = (c[L + 1:] - c[1:len(c) - L]) / L
        self.ma_hist = x[-L:]
        return out

    def _sample(self, v):
        fs = self.fs_env
        if self.n < 0.1 * fs:  # skip filter start-up
            self.n += 1
            return
        if self.noise is None:
            self.noise = self.peak = v
        # Two-level tracker in dB. Each sample updates the level it is
        # closer to in amplitude; slow cross-drift keeps both from sticking.
        # Rates are per ~1 ms sample.
        a = 10 ** (v / 20)
        mid = (10 ** (self.peak / 20) + 10 ** (self.noise / 20)) / 2
        if a > mid:
            self.peak += (v - self.peak) * (0.1 if v > self.peak else 0.05)
        else:
            self.noise += (v - self.noise) * 0.02
        self.peak += (self.noise - self.peak) * 0.0005
        self.noise += (self.peak - self.noise) * 0.0005
        self.snr = self.peak - self.noise
        # Key threshold halfway in amplitude (not dB), so mark/space edges
        # sit at the 50% point of the keying envelope.
        ap = 10 ** (self.peak / 20)
        an = 10 ** (self.noise / 20)
        mid = (ap + an) / 2
        hyst = 0.1 * (ap - an)
        # Squelch with 3 dB hysteresis.
        if self.snr > self.squelch_db:
            self.sq_open = True
        elif self.snr < self.squelch_db - 3:
            self.sq_open = False
        if not self.sq_open:
            down = False
        elif self.keydown:
            down = a > mid - hyst
        else:
            down = a > mid + hyst

        t = self.n
        if down != self.keydown:
            self.keydown = down
            if down:
                self._key_down(t)
            else:
                self._key_up(t)
        elif not down:
            gap = (t - self.edge) / fs
            if self.elements and gap > 2 * self.dit:
                self._emit(MORSE.get(self.elements, "*"))
                self.elements = ""
            if not self.space_done and gap > 5 * self.dit:
                self._emit(" ")
                self.space_done = True
        self.n += 1

    def _adapt(self, sample):
        # Ignore implausible samples so noise can't drag the speed away.
        # Window 0.4..1.5 dit: a dah misread as a dot (1.5..2) must not slow it.
        if self.auto and 0.4 * self.dit < sample < 1.5 * self.dit:
            self.dit += 0.2 * (sample - self.dit)
            self.dit = min(max(self.dit, wpm_to_dit(60)), wpm_to_dit(5))

    def _key_down(self, t):
        gap = (t - self.edge) / self.fs_env
        if gap < 0.3 * self.dit and self.elements:
            # Dropout inside a mark: undo the last element and continue it.
            self.edge = self.mark_start
            self.elements = self.elements[:-1]
            return
        if self.elements and gap < 2 * self.dit:
            self._adapt(gap)
        self.mark_start = t
        self.edge = t
        self.space_done = False

    def _key_up(self, t):
        dur = (t - self.edge) / self.fs_env
        if dur < 0.3 * self.dit or dur < 0.008:
            # Noise spike: ignore and restore the gap start.
            self.edge = self.last_up
            return
        if dur < 2 * self.dit:
            self.elements += "."
            self._adapt(dur)
        else:
            self.elements += "-"
            self._adapt(dur / 3)
        if len(self.elements) > 9:
            self.elements = self.elements[-9:]
        self.edge = t
        self.last_up = t

    def _emit(self, s):
        self.text.put(s)

    def read(self):
        out = []
        while True:
            try:
                out.append(self.text.get_nowait())
            except queue.Empty:
                return "".join(out)
