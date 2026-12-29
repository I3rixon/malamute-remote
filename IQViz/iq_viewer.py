"""IQ viewer/receiver for the Malamute-IQ: spectrum, waterfall, IQ balance check, listen.

Reads stereo I/Q audio (left = I, right = Q) from a sound device, a WAV file,
or a synthetic test signal. Shows:
  - HDSDR-style spectrum + waterfall of I + jQ; click or wheel to tune
  - USB / LSB / CW demodulator with audio out to a selectable device
  - IQ scatter plot (an ellipse or tilt means imbalance)
  - blind IQ balance estimate: amplitude imbalance, phase error, DC offset, IRR
  - tone image check: strongest carrier vs. its mirror at -f

Usage:
  python iq_viewer.py                      # opens "Malamute" input device
  python iq_viewer.py --list               # list input devices
  python iq_viewer.py --device 3           # by index or name substring
  python iq_viewer.py --wav rec.wav        # play an IQ recording in a loop
  python iq_viewer.py --test               # synthetic signal with known imbalance
  python iq_viewer.py --selftest           # check estimator and demodulator, no GUI
"""

import argparse
import json
import math
import os
import re
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
from scipy.signal import firwin, lfilter, resample_poly

from cw_decoder import CwDecoder, keying_envelope

try:  # CAT needs pyserial; the viewer works without it
    import cat as cat_mod
    import serial  # noqa: F401
except ImportError:
    cat_mod = None

RING_SIZE = 1 << 18
STATS_LEN = 1 << 14  # samples used for each balance estimate
EMA = 0.1            # smoothing for balance numbers and average spectrum
DC_EXCLUDE_HZ = 300  # ignore LO leakage when searching for the strongest tone
MONO_PHASE_DEG = 60  # above this, L/R are near-identical: not IQ data
BLOCK = 1024         # audio block size
WF_COLS = 2048       # waterfall columns (FFT bins are max-pooled to this)
TAPS = 511           # demod filter length
SSB_LOW_CUT = 300    # Hz
SCOPE_FS = 4000      # CW scope sample rate after decimation, Hz
SCOPE_FFT = 1024     # CW scope FFT size (~3.9 Hz bins, 0.26 s window)
SCOPE_ROWS = 150     # CW scope waterfall rows
SCOPE_SPANS = (250, 500, 1000, 2000)
RATE_PPM = -160.0    # real device rate vs nominal (47992 Hz after the fs fix, measure_rate.py)


# ---------- signal math ----------

def balance_estimate(i, q):
    """Blind IQ imbalance estimate from sample statistics.

    Model: I = cos(t), Q = g * sin(t + phi). Returns (dc_i, dc_q, g, phi_rad).
    Works on any signal that is wideband or has tones away from 0 Hz.
    """
    dc_i = float(np.mean(i))
    dc_q = float(np.mean(q))
    i0 = i - dc_i
    q0 = q - dc_q
    pi_ = float(np.mean(i0 * i0))
    pq = float(np.mean(q0 * q0))
    if pi_ <= 0 or pq <= 0:
        return dc_i, dc_q, 1.0, 0.0
    g = math.sqrt(pq / pi_)
    s = float(np.mean(i0 * q0)) / math.sqrt(pi_ * pq)
    phi = math.asin(max(-1.0, min(1.0, s)))
    return dc_i, dc_q, g, phi


def irr_db(g, phi):
    """Image rejection ratio implied by gain ratio g and phase error phi."""
    c = 2 * g * math.cos(phi)
    num = 1 + c + g * g
    den = 1 - c + g * g
    if den <= 0:
        return float("inf")
    return 10 * math.log10(num / den)


def correct(i, q, dc_i, dc_q, g, phi):
    """Remove DC, then Gram-Schmidt: rescale Q and remove its I component."""
    i0 = i - dc_i
    q0 = (q - dc_q) / g
    q1 = (q0 - i0 * math.sin(phi)) / math.cos(phi)
    return i0, q1


def tone_image(power_db, freqs, exclude_hz):
    """Strongest bin outside +-exclude_hz and the level at its mirror bin."""
    n = len(power_db)
    mask = np.abs(freqs) > exclude_hz
    if not mask.any():
        return None
    idx = int(np.argmax(np.where(mask, power_db, -np.inf)))
    mirror = (n - idx) % n  # fftshifted axis is symmetric around n//2
    lo = max(0, mirror - 2)
    hi = min(n, mirror + 3)
    img_db = float(np.max(power_db[lo:hi]))
    return freqs[idx], float(power_db[idx]), freqs[mirror], img_db


_SYNTH_KEY = {}


def _synth_key(rate):
    """Cached looping Morse keying envelope for the synthetic CW signal."""
    if rate not in _SYNTH_KEY:
        _SYNTH_KEY[rate] = keying_envelope("CQ CQ DE UW5EMC UW5EMC PSE K", 22, rate)
    return _SYNTH_KEY[rate]


def synth_block(n, rate, t0, g=1.05, phi_deg=3.0, dc=(0.01, -0.005)):
    """Synthetic IQ: keyed CW tone, SSB-like tone pair, noise, known imbalance."""
    t = (t0 + np.arange(n)) / rate
    phi = math.radians(phi_deg)
    rng = np.random.default_rng()
    key = _synth_key(rate)
    key = key[(t0 + np.arange(n)) % len(key)]
    z = 0.3 * np.exp(2j * np.pi * 5000 * t)
    z += 0.05 * key * np.exp(2j * np.pi * 1200 * t)
    z += 0.03 * np.exp(-2j * np.pi * 11000 * t) + 0.02 * np.exp(-2j * np.pi * 12100 * t)
    z += 0.003 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    i = z.real + dc[0]
    q = g * (z.imag * math.cos(phi) + z.real * math.sin(phi)) + dc[1]
    return np.stack([i, q], axis=1).astype(np.float32)


# ---------- demodulator ----------

MODES = ("USB", "LSB", "CW")

# HF bands, IARU Region 1 edges (Hz) and default (CW segment) frequency.
BANDS = [
    ("160", 1_810_000, 2_000_000, 1_830_000),
    ("80", 3_500_000, 3_800_000, 3_530_000),
    ("40", 7_000_000, 7_200_000, 7_030_000),
    ("30", 10_100_000, 10_150_000, 10_120_000),
    ("20", 14_000_000, 14_350_000, 14_030_000),
    ("17", 18_068_000, 18_168_000, 18_080_000),
    ("15", 21_000_000, 21_450_000, 21_030_000),
    ("12", 24_890_000, 24_990_000, 24_900_000),
    ("10", 28_000_000, 29_700_000, 28_030_000),
]


FREQ_MIN = 30_000
FREQ_MAX = 60_000_000


S9_DBM = -73.0          # HF S9 (IARU), 6 dB per S-unit
SMETER_MIN = -127.0     # S0
SMETER_MAX = -13.0      # S9+60
SCAL_DEFAULT = -25.0    # dBm = dBFS + S-cal; rough guess, calibrate per receiver


def band_power_dbfs(amp, freqs, lo, hi, window):
    """Power (dBFS) of complex IQ between lo..hi Hz from one windowed FFT frame.

    `amp` is |FFT(z * window)| / sum(window). A full-scale complex tone
    (amplitude 1) reads 0 dBFS; noise is integrated over the band.
    """
    a = np.searchsorted(freqs, lo)
    b = np.searchsorted(freqs, hi)
    if b <= a:
        return -200.0
    n = len(window)
    x2 = (amp[a:b] * np.sum(window)) ** 2
    return 10 * math.log10(float(np.sum(x2)) / (n * float(np.sum(window ** 2))) + 1e-20)


def s_units(dbm):
    """dBm -> 'S7' / 'S9+20'."""
    if dbm <= S9_DBM:
        return f"S{max(0, int(math.floor(9 + (dbm - S9_DBM) / 6 + 0.5)))}"
    return f"S9+{int(round((dbm - S9_DBM) / 10) * 10)}"


def parse_freq(text, unit=None):
    """Keypad text -> Hz, or None. Without a unit: <100 is MHz, <100000 is kHz, else Hz."""
    t = text.strip().replace(",", ".")
    try:
        v = float(t)
    except ValueError:
        return None
    if unit == "MHz" or (unit is None and v < 100):
        hz = v * 1e6
    elif unit == "kHz" or (unit is None and v < 100_000):
        hz = v * 1e3
    else:
        hz = v
    hz = int(round(hz))
    return hz if FREQ_MIN <= hz <= FREQ_MAX else None


def band_of(hz):
    for name, lo, hi, _ in BANDS:
        if lo <= hz <= hi:
            return name
    return None


def passband(mode, bw):
    """Audio passband relative to the tune marker, Hz."""
    if mode == "USB":
        return SSB_LOW_CUT, SSB_LOW_CUT + bw
    if mode == "LSB":
        return -SSB_LOW_CUT - bw, -SSB_LOW_CUT
    return -bw / 2, bw / 2


AGC_TARGET = 0.3        # output peak level
AGC_NOISE_DB = 26       # noise floor is kept this far below AGC_TARGET
AGC_PRESETS = {         # name: (hang s, decay dB/s)
    "Fast": (0.1, 20.0),
    "Slow": (0.5, 10.0),
}


class Agc:
    """Peak AGC with look-ahead, hang and a noise-floor gain cap.

    Gain is computed per 1 ms sub-block. Audio is delayed by one sub-block so
    the gain drops before a signal edge reaches the output (no burst after
    silence). After a peak, gain holds for `hang` seconds, then rises at
    `decay` dB/s. Gain never exceeds the value that would put the noise floor
    AGC_NOISE_DB below the target, so silence stays quiet.
    """

    def __init__(self, rate):
        self.rate = rate
        self.sub = max(1, int(rate // 1000))
        self.hang, self.decay_db = AGC_PRESETS["Slow"]
        self.reset()

    def reset(self):
        self.tail = np.zeros(self.sub)
        self.prev_level = 0.0
        self.env = 0.0
        self.noise = None
        self.hang_left = 0.0
        self.gain = 1.0
        self.warmup = 0.02  # s: ignore filter start-up for the noise tracker

    def set_preset(self, name):
        self.hang, self.decay_db = AGC_PRESETS[name]

    def process(self, a):
        n = len(a)
        s = self.sub
        x = np.concatenate([self.tail, a])  # one sub-block delay
        self.tail = a[-s:].copy() if n >= s else np.concatenate([self.tail, a])[-s:]
        dt = s / self.rate
        decay = 10 ** (-self.decay_db * dt / 20)
        a_dn = min(1.0, 20 * dt)  # noise tracker: ~50 ms down, ~5 s up
        a_up = min(1.0, 0.2 * dt)
        gains = np.empty(n)
        for k in range(0, n, s):
            seg = a[k:k + s]
            level = float(np.max(np.abs(seg))) + 1e-12
            look = max(level, self.prev_level)  # covers the delayed sub-block
            self.prev_level = level
            # Envelope: instant attack, hang, then dB/s decay.
            if look >= self.env:
                self.env = look
                self.hang_left = self.hang
            elif self.hang_left > 0:
                self.hang_left -= dt
            else:
                self.env = max(self.env * decay, look)
            # Noise floor in dB: falls fast, rises slowly, so it settles
            # near the typical noise peak and ignores signal bursts.
            ldb = max(20 * math.log10(level), -120.0)  # -120: digital silence
            if self.warmup > 0:
                self.warmup -= dt
                g_max = 1e6
            else:
                if self.noise is None:
                    self.noise = ldb
                if ldb < self.noise:
                    self.noise += (ldb - self.noise) * a_dn
                else:
                    step = (ldb - self.noise) * a_up
                    if ldb - self.noise > 30:  # stale estimate (e.g. after muting)
                        step = max(step, 10 * dt)
                    self.noise = min(ldb, self.noise + step)
                g_max = AGC_TARGET * 10 ** ((-AGC_NOISE_DB - self.noise) / 20)
            g = min(AGC_TARGET / self.env, g_max)
            m = len(seg)
            # Ramp within the sub-block; falling gain is applied at once.
            if g < self.gain:
                gains[k:k + m] = g
            else:
                gains[k:k + m] = np.linspace(self.gain, g, m, endpoint=False)
            self.gain = g
        return x[:n] * gains


class Demod:
    """Mix tuned signal to baseband, complex band-pass, take real part, AGC.

    SSB: the marker is the suppressed carrier. CW: the marker is the signal,
    which is heard at `pitch` Hz.
    """

    def __init__(self, rate):
        self.lock = threading.Lock()
        self.rate = rate
        self.mode = "CW"
        self.offset = 1000.0   # tune marker relative to LO, Hz
        self.bw = 500.0
        self.pitch = 600.0
        self.volume = 0.5
        self.agc = "Slow"      # "Off", "Fast" or "Slow"
        self.phase = 0.0
        self._build()

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            if {"rate", "mode", "bw", "pitch"} & kw.keys():
                self._build()
            elif "agc" in kw and self.agc in AGC_PRESETS:
                self.agc_obj.set_preset(self.agc)

    def _build(self):
        self.agc_obj = Agc(self.rate)
        if self.agc in AGC_PRESETS:
            self.agc_obj.set_preset(self.agc)
        lo, hi = passband(self.mode, self.bw)
        self.shift = self.pitch if self.mode == "CW" else 0.0
        fc = (lo + hi) / 2 + self.shift
        half = (hi - lo) / 2
        n = np.arange(TAPS) - (TAPS - 1) / 2
        base = firwin(TAPS, half, fs=self.rate, window=("kaiser", 8))
        self.taps = (base * np.exp(2j * np.pi * fc * n / self.rate)).astype(np.complex128)
        self.zi = np.zeros(TAPS - 1, np.complex128)

    def process(self, z):
        with self.lock:
            n = len(z)
            f = self.offset - self.shift
            w = -2 * np.pi * f / self.rate
            osc = np.exp(1j * (self.phase + w * np.arange(n)))
            self.phase = (self.phase + w * n) % (2 * np.pi)
            y, self.zi = lfilter(self.taps, 1.0, z * osc, zi=self.zi)
            a = y.real
            if self.agc in AGC_PRESETS:
                a = self.agc_obj.process(a)
            out = np.clip(a * self.volume * 2, -1, 1)
            return out.astype(np.float32)


# ---------- buffers and engine ----------

class Ring:
    """Thread-safe ring of stereo float32 samples."""

    def __init__(self, size=RING_SIZE):
        self.buf = np.zeros((size, 2), np.float32)
        self.size = size
        self.pos = 0
        self.total = 0
        self.lock = threading.Lock()

    def write(self, data):
        n = len(data)
        if n >= self.size:
            data = data[-self.size:]
            n = self.size
        with self.lock:
            end = self.pos + n
            if end <= self.size:
                self.buf[self.pos:end] = data
            else:
                k = self.size - self.pos
                self.buf[self.pos:] = data[:k]
                self.buf[:n - k] = data[k:]
            self.pos = end % self.size
            self.total += n

    def latest(self, n):
        with self.lock:
            idx = (self.pos - n + np.arange(n)) % self.size
            return self.buf[idx].copy(), self.total


class AudioFifo:
    """Mono FIFO between demodulator and output callback."""

    def __init__(self, size=1 << 16):
        self.buf = np.zeros(size, np.float32)
        self.size = size
        self.r = 0
        self.count = 0
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.count = 0

    def write(self, x):
        with self.lock:
            n = min(len(x), self.size)
            x = x[-n:]
            w = (self.r + self.count) % self.size
            idx = (w + np.arange(n)) % self.size
            self.buf[idx] = x
            self.count += n
            if self.count > self.size:  # overwrite oldest
                self.r = (self.r + self.count - self.size) % self.size
                self.count = self.size

    def read(self, n, target, max_level):
        """Read n samples; drop backlog above max_level, wait for target after underrun."""
        out = np.zeros(n, np.float32)
        with self.lock:
            if self.count > max_level:
                drop = self.count - target
                self.r = (self.r + drop) % self.size
                self.count -= drop
            if self.count < n:
                return out, True
            idx = (self.r + np.arange(n)) % self.size
            out[:] = self.buf[idx]
            self.r = (self.r + n) % self.size
            self.count -= n
            return out, False


class Engine:
    """Owns input source, IQ ring, demodulator and audio output."""

    def __init__(self):
        self.rate = 48000        # nominal: opens streams, paces playback
        self.real_rate = 48000   # true rate of the input: used for all frequency math
        self.ring = Ring()
        self.demod = Demod(self.rate)
        self.decoder = CwDecoder(self.rate)
        self.fifo = AudioFifo()
        self.swap = False
        self.corr = None  # (dc_i, dc_q, g, phi) or None
        self.listen = False
        self.in_stream = None
        self.out_stream = None
        self.out_device = None
        self.feeder = None
        self.feeder_stop = threading.Event()
        self.overflows = 0
        self.underruns = 0
        self.primed = False

    # input side
    def on_block(self, data):
        self.ring.write(data)
        if not (self.listen or self.decoder.enabled):
            return
        i = data[:, 0].astype(np.float64)
        q = data[:, 1].astype(np.float64)
        if self.swap:
            i, q = q, i
        c = self.corr
        if c is not None:
            i, q = correct(i, q, *c)
        z = i + 1j * q
        if self.decoder.enabled:
            self.decoder.process(z)
        if self.listen:
            self.fifo.write(self.demod.process(z))

    def start(self, kind, rate, device=None, wav_data=None):
        import sounddevice as sd
        self.stop_input()
        self.rate = rate
        self.real_rate = rate * (1 + RATE_PPM * 1e-6) if kind == "device" else rate
        self.ring = Ring()
        self.demod.set(rate=self.real_rate)
        self.decoder.set(rate=self.real_rate)
        if kind == "device":
            def cb(indata, frames, t, status):
                if status.input_overflow:
                    self.overflows += 1
                self.on_block(indata[:, :2].copy())
            self.in_stream = sd.InputStream(device=device, channels=2, samplerate=rate,
                                            dtype="float32", blocksize=BLOCK, callback=cb)
            self.in_stream.start()
        else:
            self.feeder_stop.clear()
            self.feeder = threading.Thread(target=self._feed, args=(kind, wav_data), daemon=True)
            self.feeder.start()
        if self.out_stream is not None:
            self.start_output(self.out_device)

    def _feed(self, kind, wav_data):
        """Paced feeder for test signal and WAV playback."""
        t0 = time.perf_counter()
        n_done = 0
        pos = 0
        while not self.feeder_stop.is_set():
            if kind == "test":
                blk = synth_block(BLOCK, self.rate, n_done)
            else:
                blk = wav_data[pos:pos + BLOCK]
                if len(blk) < BLOCK:
                    blk = np.concatenate([blk, wav_data[:BLOCK - len(blk)]])
                pos = (pos + BLOCK) % len(wav_data)
            self.on_block(blk)
            n_done += BLOCK
            ahead = n_done / self.rate - (time.perf_counter() - t0)
            if ahead > 0:
                time.sleep(ahead)

    def stop_input(self):
        if self.in_stream is not None:
            self.in_stream.stop()
            self.in_stream.close()
            self.in_stream = None
        if self.feeder is not None:
            self.feeder_stop.set()
            self.feeder.join(timeout=1)
            self.feeder = None

    # output side
    def start_output(self, device):
        import sounddevice as sd
        self.stop_output()
        self.out_device = device
        self.fifo.clear()
        self.primed = False
        target = int(self.rate * 0.12)
        max_level = int(self.rate * 0.4)

        def cb(outdata, frames, t, status):
            if not self.primed:
                if self.fifo.count < target:
                    outdata[:] = 0
                    return
                self.primed = True
            x, under = self.fifo.read(frames, target, max_level)
            if under:
                self.underruns += 1
                self.primed = False
            outdata[:, 0] = x

        self.out_stream = sd.OutputStream(device=device, channels=1, samplerate=self.rate,
                                          dtype="float32", blocksize=BLOCK, callback=cb)
        self.out_stream.start()
        self.listen = True

    def stop_output(self):
        self.listen = False
        if self.out_stream is not None:
            self.out_stream.stop()
            self.out_stream.close()
            self.out_stream = None

    def close(self):
        self.stop_input()
        self.stop_output()


# ---------- device helpers ----------

def input_devices():
    """[(index, label)] of stereo inputs."""
    import sounddevice as sd
    apis = sd.query_hostapis()
    out = []
    for k, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] >= 2:
            out.append((k, f"{d['name']}  [{apis[d['hostapi']]['name']}]"))
    return out


def output_devices():
    import sounddevice as sd
    apis = sd.query_hostapis()
    out = []
    for k, d in enumerate(sd.query_devices()):
        if d["max_output_channels"] >= 1:
            out.append((k, f"{d['name']}  [{apis[d['hostapi']]['name']}]"))
    return out


def find_device(spec):
    import sounddevice as sd
    devs = sd.query_devices()
    if spec is not None and spec.isdigit():
        return int(spec)
    name = (spec or "Malamute").lower()
    apis = sd.query_hostapis()
    # Prefer MME (shared mode, works next to CW Skimmer), then any host API.
    for prefer in ("MME", None):
        for k, d in enumerate(devs):
            api = apis[d["hostapi"]]["name"]
            if d["max_input_channels"] >= 2 and name in d["name"].lower():
                if prefer is None or api == prefer:
                    return k
    return None


def list_devices():
    import sounddevice as sd
    for k, label in input_devices():
        print(f"{k:3d}  {label}  default {sd.query_devices(k)['default_samplerate']:.0f} Hz")


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if ch < 2:
        raise ValueError("WAV must be stereo (I = left, Q = right).")
    if width == 2:
        data = np.frombuffer(raw, "<i2").astype(np.float32) / 32768
    elif width == 3:
        b = np.frombuffer(raw, np.uint8).reshape(-1, 3)
        v = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        data = v.astype(np.float32) / (1 << 23)
    elif width == 4:
        data = np.frombuffer(raw, "<i4").astype(np.float32) / 2**31
    else:
        raise ValueError(f"Unsupported WAV sample width {width}.")
    return data.reshape(-1, ch)[:, :2].copy(), rate


def skimmer_center_freq():
    """CenterFreq from CW Skimmer's [sdrSR] section, or 0 if not found."""
    try:
        path = Path(os.environ["APPDATA"]) / "Afreet" / "Products" / "CwSkimmer" / "CwSkimmer.ini"
        text = path.read_text(errors="ignore")
        sec = re.search(r"(?ims)^\[sdrSR\](.*?)(?=^\[|\Z)", text)
        m = re.search(r"(?im)^CenterFreq=(\d+)", sec.group(1)) if sec else None
        return int(m.group(1)) if m else 0
    except (OSError, KeyError):
        return 0


# ---------- settings ----------

def settings_path():
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "IQViz" / "settings.json"


def load_settings():
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(st):
    """Write atomically, so a crash mid-write can't corrupt the file."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------- self-test ----------

def tone_freq(x, rate):
    w = np.hanning(len(x))
    s = np.abs(np.fft.rfft(x * w))
    k = int(np.argmax(s))
    return k * rate / len(x), 20 * math.log10(s[k] / np.sum(w) + 1e-12)


def selftest():
    rate = 48000
    ok = True
    blk = synth_block(STATS_LEN * 4, rate, 0, g=1.05, phi_deg=3.0)
    dc_i, dc_q, g, phi = balance_estimate(blk[:, 0], blk[:, 1])
    print(f"balance: g={g:.4f} (1.05) phi={math.degrees(phi):.2f} deg (3.00) IRR={irr_db(g, phi):.1f} dB (28.9)")
    i1, q1 = correct(blk[:, 0], blk[:, 1], dc_i, dc_q, g, phi)
    _, _, g2, phi2 = balance_estimate(i1, q1)
    print(f"after correction: IRR={irr_db(g2, phi2):.1f} dB")
    ok &= abs(g - 1.05) < 0.01 and abs(math.degrees(phi) - 3.0) < 0.2 and irr_db(g2, phi2) > 50

    # Clean tone at +5000 Hz; check demod output frequency and sideband rejection.
    n = rate
    z = 0.1 * np.exp(2j * np.pi * 5000 * np.arange(n) / rate)
    cases = [("USB", 4000, 2400, 1000, True), ("LSB", 6000, 2400, 1000, True),
             ("CW", 5000, 500, 600, True), ("USB", 6000, 2400, None, False),
             ("LSB", 4000, 2400, None, False)]
    ref = None
    for mode, off, bw, want_f, passes in cases:
        d = Demod(rate)
        d.set(mode=mode, offset=float(off), bw=float(bw), agc="Off", volume=0.5)
        y = np.concatenate([d.process(z[k:k + BLOCK]) for k in range(0, n, BLOCK)])[rate // 4:]
        f, lvl = tone_freq(y, rate)
        if ref is None:
            ref = lvl
        if passes:
            good = abs(f - want_f) < 5
            print(f"demod {mode} tune +{off}: tone {f:.0f} Hz (want {want_f}) level {lvl:.1f} dB  {'ok' if good else 'BAD'}")
        else:
            good = lvl < ref - 50
            print(f"demod {mode} tune +{off}: opposite sideband {lvl - ref:.1f} dB rel  {'ok' if good else 'BAD'}")
        ok &= good
    cases = [("14.025", None, 14_025_000), ("14025.5", None, 14_025_500), ("7030", None, 7_030_000),
             ("14025500", None, 14_025_500), ("3,5", None, 3_500_000), ("28", "kHz", None),
             ("1830", "kHz", 1_830_000), ("18.068", "MHz", 18_068_000), ("abc", None, None),
             ("", None, None)]
    for text, unit, want in cases:
        got = parse_freq(text, unit)
        good = got == want
        if not good:
            print(f"parse_freq({text!r}, {unit}) = {got}, want {want}  BAD")
        ok &= good
    print("parse_freq: ok" if all(parse_freq(t, u) == w for t, u, w in cases) else "parse_freq: BAD")

    # S-meter: band power of a tone and of white noise; S-unit labels.
    N = 8192
    win = np.blackman(N)
    fr = np.fft.fftshift(np.fft.fftfreq(N, 1 / rate))
    tz = 0.01 * np.exp(2j * np.pi * 1000 * np.arange(N) / rate)  # -40 dBFS tone
    amp = np.abs(np.fft.fftshift(np.fft.fft(tz * win))) / np.sum(win)
    tone_db = band_power_dbfs(amp, fr, 300, 2700, win)
    rng2 = np.random.default_rng(3)
    pw = []
    for _ in range(20):  # noise -60 dBFS total over 48 kHz -> -73 dBFS in 2.4 kHz
        nz = 1e-3 * (rng2.standard_normal(N) + 1j * rng2.standard_normal(N)) / math.sqrt(2)
        amp = np.abs(np.fft.fftshift(np.fft.fft(nz * win))) / np.sum(win)
        pw.append(10 ** (band_power_dbfs(amp, fr, 300, 2700, win) / 10))
    noise_db = 10 * math.log10(np.mean(pw))
    want_noise = -60 + 10 * math.log10(2400 / rate)
    labels = [s_units(x) for x in (-127, -121, -97, -73, -63, -53, -13)]
    good = (abs(tone_db + 40) < 0.2 and abs(noise_db - want_noise) < 0.5
            and labels == ["S0", "S1", "S5", "S9", "S9+10", "S9+20", "S9+60"])
    print(f"s-meter: tone {tone_db:.2f} dBFS (-40), noise {noise_db:.2f} dBFS ({want_noise:.2f}), {labels}"
          f"  {'ok' if good else 'BAD'}")
    ok &= good

    # CW decoder: 20 and 32 WPM at 15 dB SNR (100 Hz), start speed 20 WPM.
    import difflib
    text = "CQ CQ DE UW5EMC UW5EMC PSE K"
    rng = np.random.default_rng(1)
    for wpm in (20, 32):
        env = keying_envelope(text, wpm, rate)
        m = len(env)
        zz = 0.1 * env * np.exp(2j * np.pi * 1500 * np.arange(m) / rate)
        sigma = math.sqrt(0.01 / 10 ** 1.5 * rate / 100 / 2)
        zz += sigma * (rng.standard_normal(m) + 1j * rng.standard_normal(m))
        dec = CwDecoder(rate)
        dec.set(offset=1500.0)
        for k in range(0, m, BLOCK):
            dec.process(zz[k:k + BLOCK])
        got = dec.read().strip()
        r = difflib.SequenceMatcher(None, text, got).ratio()
        good = r > 0.85 and abs(dec.current_wpm - wpm) < 2
        print(f"cw decode {wpm} WPM: '{got}' acc {r:.2f} est {dec.current_wpm:.1f} WPM  {'ok' if good else 'BAD'}")
        ok &= good
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


# ---------- GUI ----------

def hdsdr_lut():
    """Black -> blue -> cyan -> yellow -> red palette, 256 x 3 uint8."""
    stops = [(0.0, (0, 0, 0)), (0.2, (0, 0, 110)), (0.4, (0, 60, 255)), (0.6, (0, 230, 255)),
             (0.75, (255, 255, 0)), (0.9, (255, 40, 0)), (1.0, (255, 255, 255))]
    x = np.linspace(0, 1, 256)
    pos = [s[0] for s in stops]
    lut = np.stack([np.interp(x, pos, [s[1][c] for s in stops]) for c in range(3)], axis=1)
    return lut.astype(np.uint8)


def run_gui(args):
    import pyqtgraph as pg
    import sounddevice as sd
    from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

    pg.setConfigOptions(antialias=False, imageAxisOrder="row-major")
    app = QtWidgets.QApplication(sys.argv)

    class TuneViewBox(pg.ViewBox):
        """Left click tunes, wheel steps the tuning, Ctrl+wheel zooms."""

        def __init__(self, gui):
            super().__init__()
            self.gui = gui
            self.setMouseEnabled(x=True, y=False)

        def mouseClickEvent(self, ev):
            if ev.button() == QtCore.Qt.MouseButton.LeftButton:
                self.gui.tune_click(self.mapSceneToView(ev.scenePos()).x() * 1e3)
                ev.accept()
            else:
                super().mouseClickEvent(ev)

        def wheelEvent(self, ev, axis=None):
            if ev.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
                super().wheelEvent(ev, axis=0)
            else:
                self.gui.tune_step(1 if ev.delta() > 0 else -1)
                ev.accept()

    class ScopeViewBox(pg.ViewBox):
        """CW scope: click moves the decoder (snaps to a peak), wheel fine-tunes."""

        def __init__(self, gui):
            super().__init__()
            self.gui = gui
            self.setMouseEnabled(x=False, y=False)
            self.setMenuEnabled(False)

        def mouseClickEvent(self, ev):
            if ev.button() == QtCore.Qt.MouseButton.LeftButton:
                self.gui.scope_click(self.mapSceneToView(ev.scenePos()).x())
                ev.accept()
            else:
                super().mouseClickEvent(ev)

        def wheelEvent(self, ev, axis=None):
            step = 1 if ev.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier else 5
            self.gui.set_dec_shift(self.gui.dec_shift + (step if ev.delta() > 0 else -step))
            ev.accept()

    class SMeter(QtWidgets.QWidget):
        """Bar S-meter: S0..S9 green, above S9 red, peak-hold tick."""

        def __init__(self):
            super().__init__()
            self.setFixedSize(300, 44)
            self.dbm = SMETER_MIN
            self.peak = SMETER_MIN
            self.text = ""

        def set_level(self, dbm, peak, text):
            self.dbm, self.peak, self.text = dbm, peak, text
            self.update()

        def x_of(self, dbm, x0, w):
            f = (min(max(dbm, SMETER_MIN), SMETER_MAX) - SMETER_MIN) / (SMETER_MAX - SMETER_MIN)
            return x0 + f * w

        def paintEvent(self, ev):
            qp = QtGui.QPainter(self)
            qp.fillRect(self.rect(), QtGui.QColor(0, 0, 0))
            x0, w = 6, self.width() - 12
            bar_y, bar_h = 20, 10
            s9 = self.x_of(S9_DBM, x0, w)
            lvl = self.x_of(self.dbm, x0, w)
            qp.fillRect(QtCore.QRectF(x0, bar_y, w, bar_h), QtGui.QColor(30, 30, 30))
            qp.fillRect(QtCore.QRectF(x0, bar_y, min(lvl, s9) - x0, bar_h), QtGui.QColor(40, 220, 60))
            if lvl > s9:
                qp.fillRect(QtCore.QRectF(s9, bar_y, lvl - s9, bar_h), QtGui.QColor(235, 50, 40))
            pk = self.x_of(self.peak, x0, w)
            qp.fillRect(QtCore.QRectF(pk - 1, bar_y - 2, 2, bar_h + 4), QtGui.QColor(255, 216, 0))
            font = qp.font()
            font.setPointSize(7)
            qp.setFont(font)
            qp.setPen(QtGui.QColor(200, 200, 200))
            for lab, dbm in (("1", -121), ("3", -109), ("5", -97), ("7", -85), ("9", -73),
                             ("+20", -53), ("+40", -33), ("+60", -13)):
                x = self.x_of(dbm, x0, w)
                qp.drawLine(QtCore.QPointF(x, bar_y + bar_h), QtCore.QPointF(x, bar_y + bar_h + 3))
                qp.drawText(QtCore.QRectF(x - 14, bar_y + bar_h + 2, 28, 12),
                            QtCore.Qt.AlignmentFlag.AlignCenter, lab)
            font.setPointSize(9)
            font.setFamily("Consolas")
            qp.setFont(font)
            qp.setPen(QtGui.QColor(255, 216, 0))
            qp.drawText(QtCore.QRectF(x0, 2, w, 16), QtCore.Qt.AlignmentFlag.AlignLeft, self.text)
            qp.end()

    class FreqPad(QtWidgets.QDialog):
        """Numeric keypad for direct frequency entry."""

        def __init__(self, parent, initial=""):
            super().__init__(parent)
            self.setWindowTitle("Enter frequency")
            self.hz = None
            lay = QtWidgets.QVBoxLayout(self)
            self.edit = QtWidgets.QLineEdit(initial)
            self.edit.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight)
            self.edit.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 22pt; color: #ffd800; background: #000;")
            rx = QtCore.QRegularExpression(r"[0-9]*[.,]?[0-9]*")
            self.edit.setValidator(QtGui.QRegularExpressionValidator(rx, self))
            self.edit.returnPressed.connect(lambda: self.accept_unit(None))
            lay.addWidget(self.edit)
            self.msg = QtWidgets.QLabel("14.025 = MHz   14025.5 = kHz   Enter = auto")
            self.msg.setStyleSheet("color: gray;")
            lay.addWidget(self.msg)
            grid = QtWidgets.QGridLayout()
            lay.addLayout(grid)
            keys = ["7", "8", "9", "4", "5", "6", "1", "2", "3", ".", "0", "\u232b"]
            for k, key in enumerate(keys):
                b = QtWidgets.QPushButton(key)
                b.setFixedSize(64, 48)
                b.setStyleSheet("font-size: 16pt;")
                b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
                b.clicked.connect(lambda _=False, key=key: self.press(key))
                grid.addWidget(b, k // 3, k % 3)
            row = QtWidgets.QHBoxLayout()
            lay.addLayout(row)
            for label, unit in (("Clear", "clear"), ("kHz", "kHz"), ("MHz", "MHz")):
                b = QtWidgets.QPushButton(label)
                b.setFixedHeight(40)
                b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
                if unit == "clear":
                    b.clicked.connect(self.edit.clear)
                else:
                    b.clicked.connect(lambda _=False, unit=unit: self.accept_unit(unit))
                row.addWidget(b)
            row2 = QtWidgets.QHBoxLayout()
            lay.addLayout(row2)
            for label, slot in (("Enter", lambda: self.accept_unit(None)), ("Cancel", self.reject)):
                b = QtWidgets.QPushButton(label)
                b.setFixedHeight(40)
                b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
                b.clicked.connect(slot)
                row2.addWidget(b)
            self.edit.setFocus()
            self.edit.end(False)

        def showEvent(self, ev):
            super().showEvent(ev)
            # Focus-in selects all text; the next key would replace the first digit.
            QtCore.QTimer.singleShot(0, lambda: (self.edit.deselect(), self.edit.end(False)))

        def press(self, key):
            if key == "\u232b":
                self.edit.backspace()
            elif key == "." and "." in self.edit.text():
                return
            else:
                self.edit.insert(key)

        def accept_unit(self, unit):
            hz = parse_freq(self.edit.text(), unit)
            if hz is None:
                self.msg.setText(f"Out of range ({FREQ_MIN / 1e3:.0f} kHz - {FREQ_MAX / 1e6:.0f} MHz)")
                self.msg.setStyleSheet("color: #d03030;")
                return
            self.hz = hz
            self.accept()

    class Gui(QtWidgets.QMainWindow):
        def __init__(self):
            super().__init__()
            self.engine = Engine()
            self.nfft = args.fft
            self.rows = args.rows
            self.lo = args.lo if args.lo is not None else skimmer_center_freq()
            self.tune_hz = self.lo + 1000
            self.avg = None
            self.bal = None
            self.last_total = -1
            self.wav_data = None
            self.wav_rate = None
            self.lut = hdsdr_lut()
            self.bw_by_mode = {"USB": 2400, "LSB": 2400, "CW": 500}
            self.dec_shift = 0.0       # decoder offset from the scope centre, Hz
            self.scope_center = None   # offset (rel. LO) the scope buffers belong to
            self.scope_avg = None
            self._line_guard = False
            self.pending_xrange = None
            self.loading = True
            self._build_ui()
            self.settings = load_settings()
            self.apply_settings(self.settings)
            self._select_default_source()
            self.timer = QtCore.QTimer()
            self.timer.timeout.connect(self.update_display)
            self.timer.start(int(1000 / args.fps))
            self.restart_source()
            self.save_timer = QtCore.QTimer()
            self.save_timer.setSingleShot(True)
            self.save_timer.setInterval(500)
            self.save_timer.timeout.connect(self.save_now)
            self._connect_autosave()
            self.cat_timer = QtCore.QTimer()
            self.cat_timer.timeout.connect(self.cat_tick)
            self.cat_timer.start(100)
            self.loading = False

        # ----- UI -----
        def _build_ui(self):
            self.setWindowTitle("IQ Viewer")
            self.resize(1500, 900)
            central = QtWidgets.QWidget()
            self.setCentralWidget(central)
            vbox = QtWidgets.QVBoxLayout(central)
            vbox.setContentsMargins(6, 6, 6, 6)

            # Source row
            src = QtWidgets.QHBoxLayout()
            vbox.addLayout(src)
            src.addWidget(QtWidgets.QLabel("Source"))
            self.cb_source = QtWidgets.QComboBox()
            self.cb_source.setMinimumWidth(380)
            src.addWidget(self.cb_source)
            btn_refresh = QtWidgets.QPushButton("Refresh")
            btn_refresh.clicked.connect(self.refresh_devices)
            src.addWidget(btn_refresh)
            src.addWidget(QtWidgets.QLabel("Rate"))
            self.cb_rate = QtWidgets.QComboBox()
            for r in (48000, 96000, 192000, 44100):
                self.cb_rate.addItem(str(r), r)
            self.cb_rate.setCurrentIndex(max(0, self.cb_rate.findData(args.rate)))
            src.addWidget(self.cb_rate)
            self.btn_run = QtWidgets.QPushButton("Stop")
            self.btn_run.clicked.connect(self.toggle_run)
            src.addWidget(self.btn_run)
            src.addSpacing(16)
            src.addWidget(QtWidgets.QLabel("LO, Hz"))
            self.sp_lo = QtWidgets.QSpinBox()
            self.sp_lo.setRange(0, 2_000_000_000)
            self.sp_lo.setValue(self.lo)
            self.sp_lo.setGroupSeparatorShown(True)
            self.sp_lo.editingFinished.connect(self.lo_changed)
            src.addWidget(self.sp_lo)
            src.addStretch(1)
            self.populate_sources()
            self.cb_source.activated.connect(self.source_chosen)
            self.cb_rate.activated.connect(lambda _: self.restart_source())

            # Receiver row
            rx = QtWidgets.QHBoxLayout()
            vbox.addLayout(rx)
            self.lbl_freq = QtWidgets.QLabel()
            self.lbl_freq.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 20pt; color: #ffd800;"
                "background: #000; padding: 2px 10px;")
            rx.addWidget(self.lbl_freq)
            self.lbl_freq.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            self.lbl_freq.setToolTip("Click, or type digits, to enter a frequency")
            self.lbl_freq.mousePressEvent = lambda ev: self.open_freq_pad()
            btn_pad = QtWidgets.QPushButton("Freq\u2026")
            btn_pad.setToolTip("Enter a frequency (or just type digits)")
            btn_pad.clicked.connect(lambda: self.open_freq_pad())
            rx.addWidget(btn_pad)
            self.smeter = SMeter()
            self.smeter.setToolTip("Power in the receive passband. Calibrate with S-cal (right panel).")
            rx.addWidget(self.smeter)
            self.sm_dbfs = None
            self.sm_peak = SMETER_MIN
            self.sm_peak_t = 0.0
            self.mode_group = QtWidgets.QButtonGroup(self)
            for m in MODES:
                b = QtWidgets.QPushButton(m)
                b.setCheckable(True)
                b.setFixedWidth(52)
                self.mode_group.addButton(b)
                rx.addWidget(b)
                if m == "CW":
                    b.setChecked(True)
            self.mode_group.buttonClicked.connect(self.mode_changed)
            rx.addWidget(QtWidgets.QLabel("BW"))
            self.sp_bw = QtWidgets.QSpinBox()
            self.sp_bw.setRange(50, 6000)
            self.sp_bw.setSingleStep(50)
            self.sp_bw.setSuffix(" Hz")
            self.sp_bw.setValue(500)
            self.sp_bw.valueChanged.connect(self.filter_changed)
            rx.addWidget(self.sp_bw)
            rx.addWidget(QtWidgets.QLabel("Pitch"))
            self.sp_pitch = QtWidgets.QSpinBox()
            self.sp_pitch.setRange(200, 1500)
            self.sp_pitch.setSingleStep(10)
            self.sp_pitch.setSuffix(" Hz")
            self.sp_pitch.setValue(600)
            self.sp_pitch.valueChanged.connect(self.filter_changed)
            rx.addWidget(self.sp_pitch)
            rx.addWidget(QtWidgets.QLabel("AGC"))
            self.cb_agc = QtWidgets.QComboBox()
            self.cb_agc.addItems(["Off", "Fast", "Slow"])
            self.cb_agc.setCurrentText("Slow")
            self.cb_agc.currentTextChanged.connect(lambda v: self.engine.demod.set(agc=v))
            rx.addWidget(self.cb_agc)
            rx.addSpacing(16)
            self.btn_listen = QtWidgets.QPushButton("Listen")
            self.btn_listen.setCheckable(True)
            self.btn_listen.toggled.connect(self.listen_toggled)
            rx.addWidget(self.btn_listen)
            rx.addWidget(QtWidgets.QLabel("Out"))
            self.cb_out = QtWidgets.QComboBox()
            self.cb_out.setMinimumWidth(260)
            self.populate_outputs()
            self.cb_out.activated.connect(self.output_chosen)
            rx.addWidget(self.cb_out)
            rx.addWidget(QtWidgets.QLabel("Vol"))
            self.sl_vol = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self.sl_vol.setRange(0, 100)
            self.sl_vol.setValue(50)
            self.sl_vol.setFixedWidth(120)
            self.sl_vol.valueChanged.connect(lambda v: self.engine.demod.set(volume=v / 100))
            rx.addWidget(self.sl_vol)
            rx.addStretch(1)

            self._build_band_ui(vbox)
            self._build_cat_ui(vbox)

            # Main area
            main = QtWidgets.QHBoxLayout()
            vbox.addLayout(main, 1)
            self.glw = pg.GraphicsLayoutWidget()
            self.glw.ci.layout.setSpacing(0)
            main.addWidget(self.glw, 1)

            self.spec_plot = self.glw.addPlot(row=0, col=0, viewBox=TuneViewBox(self))
            self.spec_plot.showGrid(x=True, y=True, alpha=0.25)
            self.spec_plot.setLabel("left", "dBFS")
            self.spec_plot.hideButtons()
            self.spec_plot.setMenuEnabled(False)
            self.spec_plot.setDownsampling(auto=True, mode="peak")
            self.spec_plot.setClipToView(True)
            self.spec_curve = self.spec_plot.plot(
                pen=pg.mkPen(200, 230, 255), fillLevel=-300, brush=pg.mkBrush(20, 70, 170, 140))

            self.wf_plot = self.glw.addPlot(row=1, col=0, viewBox=TuneViewBox(self))
            self.wf_plot.setLabel("bottom", "Frequency, kHz")
            self.wf_plot.hideAxis("left")
            self.wf_plot.hideButtons()
            self.wf_plot.setMenuEnabled(False)
            self.wf_plot.setXLink(self.spec_plot)
            self.wf_plot.invertY(True)
            self.spec_plot.getAxis("left").setWidth(48)
            self.wf_plot.getAxis("left").setWidth(48)
            self.wf_plot.showAxis("left")
            self.wf_plot.getAxis("left").setStyle(showValues=False)
            self.wf_img = pg.ImageItem()
            self.wf_img.setLookupTable(self.lut)
            self.wf_plot.addItem(self.wf_img)
            self.glw.ci.layout.setRowStretchFactor(0, 2)
            self.glw.ci.layout.setRowStretchFactor(1, 3)

            # Tune marker and passband on both plots
            self.markers = []
            for p in (self.spec_plot, self.wf_plot):
                region = pg.LinearRegionItem(movable=False, brush=pg.mkBrush(255, 255, 255, 45),
                                             pen=pg.mkPen(255, 255, 255, 80))
                line = pg.InfiniteLine(angle=90, pen=pg.mkPen(255, 50, 50, 220))
                p.addItem(region)
                p.addItem(line)
                self.markers.append((region, line))
            self.dec_main_line = pg.InfiniteLine(angle=90, pen=pg.mkPen(255, 220, 0, 200, width=1))
            self.spec_plot.addItem(self.dec_main_line)
            self.img_markers = []
            for color in ((0, 255, 0, 90), (255, 60, 60, 90)):
                m = pg.InfiniteLine(angle=90, pen=pg.mkPen(*color, style=QtCore.Qt.PenStyle.DotLine))
                m.setVisible(False)
                self.spec_plot.addItem(m)
                self.img_markers.append(m)

            # Right panel
            side = QtWidgets.QWidget()
            side.setFixedWidth(380)
            right = QtWidgets.QVBoxLayout(side)
            right.setContentsMargins(0, 0, 0, 0)
            main.addWidget(side)
            self.cb_scatter = QtWidgets.QCheckBox("Show IQ scatter")
            self.cb_scatter.setChecked(True)
            right.addWidget(self.cb_scatter)
            scat_w = pg.PlotWidget(title="IQ scatter (I horiz, Q vert)")
            scat_w.setAspectLocked(True)
            scat_w.showGrid(x=True, y=True, alpha=0.3)
            scat_w.setFixedHeight(300)
            self.cb_scatter.toggled.connect(scat_w.setVisible)
            self.scat = pg.ScatterPlotItem(size=2, pen=None, brush=pg.mkBrush(80, 200, 255, 90))
            scat_w.addItem(self.scat)
            right.addWidget(scat_w)
            self.stats = QtWidgets.QLabel()
            self.stats.setStyleSheet("font-family: Consolas, monospace; font-size: 10pt;")
            self.stats.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            right.addWidget(self.stats)
            self.cb_swap = QtWidgets.QCheckBox("Swap I/Q")
            self.cb_swap.setChecked(bool(args.swap))
            self.cb_swap.toggled.connect(self.swap_changed)
            self.engine.swap = bool(args.swap)
            self.cb_corr = QtWidgets.QCheckBox("Apply estimated correction (display + audio)")
            self.cb_auto = QtWidgets.QCheckBox("Auto levels")
            self.cb_auto.setChecked(True)
            for w in (self.cb_swap, self.cb_corr, self.cb_auto):
                right.addWidget(w)
            lvl = QtWidgets.QGridLayout()
            self.sp_min = QtWidgets.QSpinBox()
            self.sp_max = QtWidgets.QSpinBox()
            for sp, v in ((self.sp_min, -120), (self.sp_max, -60)):
                sp.setRange(-200, 20)
                sp.setValue(v)
                sp.setSuffix(" dB")
            lvl.addWidget(QtWidgets.QLabel("WF floor"), 0, 0)
            lvl.addWidget(self.sp_min, 0, 1)
            lvl.addWidget(QtWidgets.QLabel("WF top"), 0, 2)
            lvl.addWidget(self.sp_max, 0, 3)
            right.addLayout(lvl)
            cal = QtWidgets.QHBoxLayout()
            cal.addWidget(QtWidgets.QLabel("S-cal"))
            self.sp_scal = QtWidgets.QDoubleSpinBox()
            self.sp_scal.setRange(-100, 50)
            self.sp_scal.setDecimals(1)
            self.sp_scal.setSingleStep(0.5)
            self.sp_scal.setValue(SCAL_DEFAULT)
            self.sp_scal.setSuffix(" dB")
            self.sp_scal.setToolTip("dBm = dBFS + S-cal. Match the rig's S-meter on a steady carrier.")
            cal.addWidget(self.sp_scal)
            cal.addStretch(1)
            right.addLayout(cal)
            btn_reset = QtWidgets.QPushButton("Reset averages")
            btn_reset.clicked.connect(self.reset_avg)
            right.addWidget(btn_reset)
            hint = QtWidgets.QLabel("Click: tune   Wheel: step   Ctrl+wheel: zoom   Drag: pan")
            hint.setStyleSheet("color: gray;")
            right.addWidget(hint)
            right.addStretch(1)
            self._build_decoder_ui(vbox)
            self.status = self.statusBar()
            self.status_counts = QtWidgets.QLabel()  # permanent: hints via showMessage stay visible
            self.status.addPermanentWidget(self.status_counts)

        def _build_decoder_ui(self, vbox):
            row = QtWidgets.QHBoxLayout()
            vbox.addLayout(row)
            self.cb_decode = QtWidgets.QCheckBox("CW decode")
            self.cb_decode.toggled.connect(self.decode_toggled)
            row.addWidget(self.cb_decode)
            self.led = QtWidgets.QLabel()
            self.led.setFixedSize(14, 14)
            row.addWidget(self.led)
            self.cb_auto_wpm = QtWidgets.QCheckBox("Auto WPM")
            self.cb_auto_wpm.setChecked(True)
            self.cb_auto_wpm.toggled.connect(lambda v: self.engine.decoder.set(auto=v))
            row.addWidget(self.cb_auto_wpm)
            self.sp_wpm = QtWidgets.QSpinBox()
            self.sp_wpm.setRange(5, 60)
            self.sp_wpm.setValue(20)
            self.sp_wpm.setSuffix(" WPM")
            self.sp_wpm.setToolTip("Start speed (Auto) or fixed speed")
            self.sp_wpm.valueChanged.connect(lambda v: self.engine.decoder.set(wpm=float(v)))
            row.addWidget(self.sp_wpm)
            row.addWidget(QtWidgets.QLabel("Det. BW"))
            self.sp_dbw = QtWidgets.QSpinBox()
            self.sp_dbw.setRange(20, 500)
            self.sp_dbw.setSingleStep(10)
            self.sp_dbw.setValue(100)
            self.sp_dbw.setSuffix(" Hz")
            self.sp_dbw.valueChanged.connect(lambda v: self.engine.decoder.set(bw=float(v)))
            row.addWidget(self.sp_dbw)
            self.cb_matched = QtWidgets.QCheckBox("Matched filter")
            self.cb_matched.setChecked(True)
            self.cb_matched.setToolTip("Integrate over half a dit: better weak-signal copy")
            self.cb_matched.toggled.connect(lambda v: self.engine.decoder.set(matched=v))
            row.addWidget(self.cb_matched)
            row.addWidget(QtWidgets.QLabel("Squelch"))
            self.sp_sq = QtWidgets.QSpinBox()
            self.sp_sq.setRange(0, 40)
            self.sp_sq.setValue(11)
            self.sp_sq.setSuffix(" dB")
            self.sp_sq.setToolTip("Set just above the SNR shown with no signal")
            self.sp_sq.valueChanged.connect(lambda v: self.engine.decoder.set(squelch_db=float(v)))
            row.addWidget(self.sp_sq)
            self.lbl_dec = QtWidgets.QLabel()
            self.lbl_dec.setStyleSheet("font-family: Consolas, monospace;")
            self.lbl_dec.setMinimumWidth(220)
            row.addWidget(self.lbl_dec)
            btn_clear = QtWidgets.QPushButton("Clear")
            row.addWidget(btn_clear)
            row.addStretch(1)
            self.dec_text = QtWidgets.QPlainTextEdit()
            self.dec_text.setReadOnly(True)
            self.dec_text.setFixedHeight(110)
            self.dec_text.setStyleSheet(
                "font-family: Consolas, monospace; font-size: 14pt;"
                "background: #000; color: #7CFC00;")
            btn_clear.clicked.connect(self.dec_text.clear)
            bottom = QtWidgets.QHBoxLayout()
            vbox.addLayout(bottom)
            bottom.addWidget(self.dec_text, 1)
            bottom.addWidget(self._build_scope())
            self.dec_text.setFixedHeight(230)
            self.set_led(False)

        def _build_scope(self):
            box = QtWidgets.QWidget()
            box.setFixedWidth(520)
            lay = QtWidgets.QVBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(2)
            ctl = QtWidgets.QHBoxLayout()
            lay.addLayout(ctl)
            ctl.addWidget(QtWidgets.QLabel("CW scope"))
            self.cb_span = QtWidgets.QComboBox()
            for sp in SCOPE_SPANS:
                self.cb_span.addItem(f"{sp} Hz", sp)
            self.cb_span.setCurrentIndex(1)
            self.cb_span.currentIndexChanged.connect(self.scope_span_changed)
            ctl.addWidget(self.cb_span)
            self.cb_afc = QtWidgets.QCheckBox("AFC")
            self.cb_afc.setToolTip("Keep the decoder on the nearest peak (follows drift)")
            ctl.addWidget(self.cb_afc)
            btn_snap = QtWidgets.QPushButton("Snap")
            btn_snap.setToolTip("Move the decoder to the strongest peak in view")
            btn_snap.clicked.connect(self.scope_snap)
            ctl.addWidget(btn_snap)
            btn_center = QtWidgets.QPushButton("Center")
            btn_center.setToolTip("Decoder back to the tune marker")
            btn_center.clicked.connect(lambda: self.set_dec_shift(0.0))
            ctl.addWidget(btn_center)
            self.lbl_scope = QtWidgets.QLabel()
            self.lbl_scope.setStyleSheet("font-family: Consolas, monospace;")
            ctl.addWidget(self.lbl_scope, 1)

            glw = pg.GraphicsLayoutWidget()
            glw.ci.layout.setSpacing(0)
            glw.setFixedHeight(205)
            lay.addWidget(glw)
            self.sc_plot = glw.addPlot(row=0, col=0, viewBox=ScopeViewBox(self))
            self.sc_plot.hideButtons()
            self.sc_plot.showGrid(x=True, y=True, alpha=0.25)
            self.sc_plot.getAxis("left").setWidth(36)
            self.sc_plot.hideAxis("bottom")
            self.sc_curve = self.sc_plot.plot(
                pen=pg.mkPen(200, 230, 255), fillLevel=-300, brush=pg.mkBrush(20, 70, 170, 140))
            self.sc_wf_plot = glw.addPlot(row=1, col=0, viewBox=ScopeViewBox(self))
            self.sc_wf_plot.hideButtons()
            self.sc_wf_plot.setXLink(self.sc_plot)
            self.sc_wf_plot.invertY(True)
            self.sc_wf_plot.getAxis("left").setWidth(36)
            self.sc_wf_plot.getAxis("left").setStyle(showValues=False)
            self.sc_wf_plot.setLabel("bottom", "Hz from tune marker")
            self.sc_img = pg.ImageItem()
            self.sc_img.setLookupTable(self.lut)
            self.sc_wf_plot.addItem(self.sc_img)
            self.sc_buf = np.zeros((2 * SCOPE_ROWS, SCOPE_FFT), np.uint8)
            self.sc_idx = 0
            fs = SCOPE_FS
            self.sc_freqs = np.fft.fftshift(np.fft.fftfreq(SCOPE_FFT, 1 / fs))
            self.sc_window = np.blackman(SCOPE_FFT)
            df = fs / SCOPE_FFT
            self.sc_img.setImage(self.sc_buf[:SCOPE_ROWS], autoLevels=False, levels=(0, 255))
            self.sc_img.setRect(QtCore.QRectF(self.sc_freqs[0] - df / 2, 0, fs, SCOPE_ROWS))
            self.sc_wf_plot.setYRange(0, SCOPE_ROWS, padding=0)
            glw.ci.layout.setRowStretchFactor(0, 1)
            glw.ci.layout.setRowStretchFactor(1, 1)
            # Decoder passband (Det. BW) and draggable decoder marker on both plots.
            self.sc_regions = []
            self.sc_lines = []
            for plot in (self.sc_plot, self.sc_wf_plot):
                region = pg.LinearRegionItem(movable=False, brush=pg.mkBrush(255, 220, 0, 40),
                                             pen=pg.mkPen(255, 220, 0, 90))
                line = pg.InfiniteLine(angle=90, movable=True, pen=pg.mkPen(255, 220, 0, 230, width=2),
                                       hoverPen=pg.mkPen(255, 255, 255, width=3))
                line.sigPositionChanged.connect(self.scope_line_moved)
                line.sigPositionChangeFinished.connect(self.scope_line_done)
                plot.addItem(region)
                plot.addItem(line)
                self.sc_regions.append(region)
                self.sc_lines.append(line)
            self.sp_dbw.valueChanged.connect(lambda _: self.draw_dec_marker())
            self.scope_span_changed()
            return box

        # ----- CW scope -----
        def dec_nominal(self):
            """Scope centre (offset rel. LO): marker in CW, marker +- pitch in SSB."""
            off = self.tune_hz - self.lo
            pitch = self.sp_pitch.value()
            return {"CW": off, "USB": off + pitch, "LSB": off - pitch}[self.mode()]

        def scope_span_changed(self, *_):
            half = self.cb_span.currentData() / 2
            self.sc_plot.setXRange(-half, half, padding=0)
            for line in self.sc_lines:
                line.setBounds((-half, half))
            if abs(self.dec_shift) > half:
                self.set_dec_shift(0.0)

        def draw_dec_marker(self):
            half_bw = self.sp_dbw.value() / 2
            self._line_guard = True
            for region, line in zip(self.sc_regions, self.sc_lines):
                region.setRegion((self.dec_shift - half_bw, self.dec_shift + half_bw))
                line.setValue(self.dec_shift)
            self._line_guard = False
            if hasattr(self, "dec_main_line"):
                self.dec_main_line.setValue((self.lo + self.dec_nominal() + self.dec_shift) / 1e3)

        def set_dec_shift(self, shift, retune=True):
            half = self.cb_span.currentData() / 2
            self.dec_shift = float(min(max(shift, -half), half))
            off = float(self.dec_nominal() + self.dec_shift)
            dec = self.engine.decoder
            if retune:
                dec.retune(off)       # new signal: re-learn levels
            else:
                dec.set(offset=off)   # small correction (AFC, dragging)
            self.draw_dec_marker()
            self.schedule_save()

        def scope_line_moved(self, line):
            if not self._line_guard:
                self.set_dec_shift(line.value(), retune=False)

        def scope_line_done(self, line):
            self.set_dec_shift(line.value(), retune=True)

        def scope_peak(self, center, width):
            """Strongest scope bin within center +- width, refined by parabola."""
            if self.scope_avg is None:
                return None
            m = np.abs(self.sc_freqs - center) <= width
            if not m.any():
                return None
            idx = np.flatnonzero(m)
            k = int(idx[np.argmax(self.scope_avg[idx])])
            f = self.sc_freqs[k]
            if 0 < k < SCOPE_FFT - 1:
                a, b, c = self.scope_avg[k - 1:k + 2]
                d = a - 2 * b + c
                if d < 0:
                    f += 0.5 * (a - c) / d * (SCOPE_FS / SCOPE_FFT)
            return f, float(self.scope_avg[k])

        def scope_click(self, x):
            pk = self.scope_peak(x, 30)
            self.set_dec_shift(pk[0] if pk else x)

        def scope_snap(self):
            half = self.cb_span.currentData() / 2
            pk = self.scope_peak(0.0, half - 10)
            if pk:
                self.set_dec_shift(pk[0])

        def update_scope(self, i, q):
            center = self.dec_nominal()
            if center != self.scope_center:
                self.scope_center = center
                self.scope_avg = None
                self.sc_buf[:] = 0
            d = max(1, int(round(self.rate / SCOPE_FS)))
            n = d * SCOPE_FFT
            if len(i) < n:
                return
            zz = i[-n:] + 1j * q[-n:]
            zz = zz * np.exp(-2j * np.pi * center * np.arange(n) / self.rate)
            zz = resample_poly(zz, 1, d)[-SCOPE_FFT:]
            p = np.abs(np.fft.fftshift(np.fft.fft(zz * self.sc_window))) / np.sum(self.sc_window)
            pdb = 20 * np.log10(p + 1e-12)
            if self.scope_avg is None:
                self.scope_avg = pdb.copy()
            else:
                self.scope_avg += 0.3 * (pdb - self.scope_avg)
            half = self.cb_span.currentData() / 2
            vis = np.abs(self.sc_freqs) <= half
            floor = float(np.percentile(self.scope_avg[vis], 30))
            top = float(np.max(self.scope_avg[vis]))
            self.sc_plot.setYRange(floor - 10, max(top + 5, floor + 40), padding=0)
            self.sc_curve.setData(self.sc_freqs, self.scope_avg)
            lmin, lmax = floor - 3, floor + 40
            u8 = np.clip((pdb - lmin) * (255 / (lmax - lmin)), 0, 255).astype(np.uint8)
            self.sc_idx = (self.sc_idx - 1) % SCOPE_ROWS
            self.sc_buf[self.sc_idx] = u8
            self.sc_buf[self.sc_idx + SCOPE_ROWS] = u8
            self.sc_img.setImage(self.sc_buf[self.sc_idx:self.sc_idx + SCOPE_ROWS],
                                 autoLevels=False, levels=(0, 255))
            if self.cb_afc.isChecked() and not any(l.moving for l in self.sc_lines):
                # Follow a peak near the marker; only if clearly above the noise.
                pk = self.scope_peak(self.dec_shift, max(self.sp_dbw.value() / 2, 25))
                if pk and pk[1] > floor + 10 and abs(pk[0] - self.dec_shift) > 0.5:
                    self.set_dec_shift(self.dec_shift + 0.3 * (pk[0] - self.dec_shift), retune=False)
            f = self.lo + center + self.dec_shift
            self.lbl_scope.setText(f"dec {f / 1e3:,.3f} kHz ({self.dec_shift:+.0f} Hz)".replace(",", " "))

        def set_led(self, on):
            color = "#30ff30" if on else "#204020"
            self.led.setStyleSheet(f"background: {color}; border-radius: 7px;")

        def decode_toggled(self, on):
            self.update_tune()
            self.engine.decoder.set(enabled=on)

        def append_decoded(self, txt):
            if not txt:
                return
            cur = self.dec_text.textCursor()
            cur.movePosition(QtGui.QTextCursor.MoveOperation.End)
            cur.insertText(txt)
            self.dec_text.setTextCursor(cur)
            self.dec_text.ensureCursorVisible()
            doc = self.dec_text.document()
            if doc.characterCount() > 20000:
                cur.movePosition(QtGui.QTextCursor.MoveOperation.Start)
                cur.movePosition(QtGui.QTextCursor.MoveOperation.Right,
                                 QtGui.QTextCursor.MoveMode.KeepAnchor, 5000)
                cur.removeSelectedText()

        def _build_band_ui(self, vbox):
            self.band_mem = {}  # band -> [hz, mode], last used per band
            self.band_frozen = None  # band whose memory must not change while switching away
            row = QtWidgets.QHBoxLayout()
            vbox.addLayout(row)
            row.addWidget(QtWidgets.QLabel("Band"))
            self.band_btns = {}
            for name, *_ in BANDS:
                b = QtWidgets.QPushButton(f"{name}m")
                b.setCheckable(True)
                b.setFixedWidth(48)
                b.clicked.connect(lambda _=False, n=name: self.band_clicked(n))
                row.addWidget(b)
                self.band_btns[name] = b
            row.addStretch(1)

        def band_clicked(self, name):
            _, _, _, default = next(b for b in BANDS if b[0] == name)
            hz, mode = self.band_mem.get(name, [default, "CW"])
            if mode not in MODES:
                mode = "CW"
            cur = band_of(self.tune_hz)
            # The mode changes before the frequency arrives (CAT echo): keep
            # the old band's memory frozen until we have left it.
            self.band_frozen = cur if cur != name else None
            for b in self.mode_group.buttons():
                b.setChecked(b.text() == mode)
            self.mode_changed(None)
            if self.cat is not None and self.cb_cat_on.isChecked() and self.cat.connected:
                # Rig retunes; its echo moves the LO (cat_tick -> set_lo).
                self.cat.set_freq(hz)
                rig = {"CW-R": "CW"}.get(self.rig_mode, self.rig_mode)
                if rig != mode:
                    self.cat.set_mode(mode)
            else:
                self.set_lo(hz + (self.sp_lo_off.value() if self.cat is not None else 0), hz)
                self.status.showMessage(
                    f"{name} m: LO set locally (no CAT). Tune the rig to {hz / 1e3:.3f} kHz.", 6000)
            self.update_band_ui()

        def update_band_ui(self):
            """Light the current band and remember the frequency/mode used there."""
            if not hasattr(self, "band_btns"):
                return
            band = band_of(self.tune_hz)
            if band != self.band_frozen:
                self.band_frozen = None
                if band is not None:
                    self.band_mem[band] = [int(self.tune_hz), self.mode()]
            for name, b in self.band_btns.items():
                b.setChecked(name == band)

        def _build_cat_ui(self, vbox):
            self.cat = cat_mod.CatClient() if cat_mod else None
            self.rig_freq = None
            self.rig_mode = None
            row = QtWidgets.QHBoxLayout()
            vbox.addLayout(row)
            row.addWidget(QtWidgets.QLabel("CAT (TS-480)"))
            self.cb_cat_port = QtWidgets.QComboBox()
            self.cb_cat_port.setMinimumWidth(220)
            row.addWidget(self.cb_cat_port)
            btn = QtWidgets.QPushButton("Ports")
            btn.setToolTip("Re-scan COM ports")
            btn.clicked.connect(self.populate_cat_ports)
            row.addWidget(btn)
            self.cb_cat_baud = QtWidgets.QComboBox()
            for b in (4800, 9600, 19200, 38400, 57600, 115200):
                self.cb_cat_baud.addItem(str(b), b)
            self.cb_cat_baud.setCurrentIndex(1)
            row.addWidget(self.cb_cat_baud)
            self.cb_cat_on = QtWidgets.QCheckBox("Connect")
            self.cb_cat_on.toggled.connect(self.cat_toggled)
            row.addWidget(self.cb_cat_on)
            row.addWidget(QtWidgets.QLabel("LO offset"))
            self.sp_lo_off = QtWidgets.QSpinBox()
            self.sp_lo_off.setRange(-200000, 200000)
            self.sp_lo_off.setSuffix(" Hz")
            self.sp_lo_off.setToolTip("IQ centre (LO) = rig VFO + offset")
            self.sp_lo_off.valueChanged.connect(lambda _: self.cat_apply_freq(force=True))
            row.addWidget(self.sp_lo_off)
            self.cb_cat_mode = QtWidgets.QCheckBox("Follow rig mode")
            self.cb_cat_mode.setChecked(True)
            row.addWidget(self.cb_cat_mode)
            self.cb_cat_click = QtWidgets.QCheckBox("Click tunes rig")
            self.cb_cat_click.setToolTip("Send the tuned frequency to the rig (FA) on click/wheel")
            row.addWidget(self.cb_cat_click)
            self.lbl_cat = QtWidgets.QLabel()
            self.lbl_cat.setStyleSheet("font-family: Consolas, monospace;")
            row.addWidget(self.lbl_cat)
            row.addStretch(1)
            if self.cat is None:
                for w in (self.cb_cat_port, btn, self.cb_cat_baud, self.cb_cat_on, self.sp_lo_off,
                          self.cb_cat_mode, self.cb_cat_click):
                    w.setEnabled(False)
                self.lbl_cat.setText("pyserial not installed")
            else:
                self.populate_cat_ports()

        def populate_cat_ports(self):
            cur = self.cb_cat_port.currentData()
            self.cb_cat_port.clear()
            for dev, desc in cat_mod.list_serial_ports():
                self.cb_cat_port.addItem(f"{dev}  {desc}", dev)
            i = self.cb_cat_port.findData(cur)
            if i >= 0:
                self.cb_cat_port.setCurrentIndex(i)

        def cat_toggled(self, on):
            if self.cat is None:
                return
            if on and self.cb_cat_port.currentData():
                self.cat.start(self.cb_cat_port.currentData(), self.cb_cat_baud.currentData())
            else:
                self.cat.stop()
                self.rig_freq = self.rig_mode = None
                self.lbl_cat.setText("")

        def cat_tick(self):
            if self.cat is None or not self.cb_cat_on.isChecked():
                return
            freq, mode, tx, ok, err = self.cat.state()
            if ok and freq:
                f = f"{freq:,}".replace(",", ".")
                self.lbl_cat.setText(f"Rig {f} {mode or ''}" + ("  TX!" if tx else ""))
                color = "#ffffff; background: #d01010" if tx else "#1a9e1a"
                self.lbl_cat.setStyleSheet(f"font-family: Consolas, monospace; color: {color};")
            else:
                self.lbl_cat.setText(err[:60] if err else "no reply from rig")
                self.lbl_cat.setStyleSheet("font-family: Consolas, monospace; color: #c03030;")
                return
            if freq != self.rig_freq:
                self.rig_freq = freq
                self.cat_apply_freq()
            if mode != self.rig_mode:
                self.rig_mode = mode
                want = {"LSB": "LSB", "USB": "USB", "CW": "CW", "CW-R": "CW"}.get(mode)
                if want and self.cb_cat_mode.isChecked() and want != self.mode():
                    for b in self.mode_group.buttons():
                        b.setChecked(b.text() == want)
                    self.mode_changed(None)

        def cat_apply_freq(self, force=False):
            """Rig VFO changed: move the LO and put the tune marker on the VFO."""
            if self.rig_freq is None:
                return
            new_lo = self.rig_freq + self.sp_lo_off.value()
            if new_lo == self.lo and self.tune_hz == self.rig_freq and not force:
                return
            self.set_lo(new_lo, self.rig_freq)

        def set_lo(self, new_lo, new_tune):
            """Change LO, keeping waterfall history and zoom on the same RF frequencies."""
            delta = new_lo - self.lo
            if hasattr(self, "wf_buf") and delta:
                k = int(round(delta / (self.rate / self.cols)))
                if abs(k) >= self.cols:
                    self.wf_buf[:] = 0
                elif k:
                    # LO up by delta: a fixed RF signal moves k columns left.
                    self.wf_buf = np.roll(self.wf_buf, -k, axis=1)
                    if k > 0:
                        self.wf_buf[:, -k:] = 0
                    else:
                        self.wf_buf[:, :-k] = 0
                self.avg = None
                xr = self.spec_plot.viewRange()[0]
                self.pending_xrange = [xr[0] + delta / 1e3, xr[1] + delta / 1e3]
            self.lo = int(new_lo)
            self.sp_lo.blockSignals(True)
            self.sp_lo.setValue(self.lo)
            self.sp_lo.blockSignals(False)
            self.tune_hz = int(new_tune)
            self.dec_shift = 0.0
            if hasattr(self, "freqs"):
                self.update_axis()
            self.schedule_save()

        def cat_send_tune(self):
            if (self.cat is not None and self.cb_cat_on.isChecked()
                    and self.cb_cat_click.isChecked() and self.cat.connected):
                self.cat.set_freq(self.tune_hz)

        # ----- sources -----
        def populate_sources(self):
            self.cb_source.clear()
            for k, label in input_devices():
                self.cb_source.addItem(f"{k}: {label}", ("device", k))
            self.cb_source.addItem("Synthetic test signal", ("test", None))
            self.cb_source.addItem("WAV file...", ("wav", None))

        def populate_outputs(self):
            self.cb_out.clear()
            default_out = sd.default.device[1]
            for k, label in output_devices():
                self.cb_out.addItem(f"{k}: {label}", k)
                if k == default_out:
                    self.cb_out.setCurrentIndex(self.cb_out.count() - 1)

        def refresh_devices(self):
            # PortAudio caches the device list; re-init to see hot-plugged devices.
            cur_src = self.cb_source.currentData()
            cur_out = self.cb_out.currentData()
            listening = self.btn_listen.isChecked()
            self.engine.close()
            sd._terminate()
            sd._initialize()
            self.populate_sources()
            self.populate_outputs()
            for cb, val in ((self.cb_source, cur_src), (self.cb_out, cur_out)):
                i = cb.findData(val)
                if i >= 0:
                    cb.setCurrentIndex(i)
            self.restart_source()
            if listening:
                self.listen_toggled(True)

        def _select_default_source(self):
            st = self.settings
            want = None
            if args.test:
                want = ("test", None)
            elif args.wav:
                self.load_wav(args.wav)
                want = ("wav", None)
            elif args.device is None and st.get("source_kind"):
                # Saved source. Devices are matched by name: indices change.
                kind = st["source_kind"]
                if kind == "device":
                    i = self.find_item(self.cb_source, st.get("source_label", ""))
                    if i >= 0:
                        want = self.cb_source.itemData(i)
                elif kind == "wav" and st.get("wav_path") and self.load_wav(st["wav_path"]):
                    want = ("wav", None)
                elif kind == "test":
                    want = ("test", None)
            if want is None:
                dev = find_device(args.device)
                want = ("device", dev) if dev is not None else ("test", None)
            i = self.cb_source.findData(want)
            self.cb_source.setCurrentIndex(max(0, i))

        @staticmethod
        def item_label(cb, i):
            """Combo text without the leading "<index>: "."""
            return cb.itemText(i).split(": ", 1)[-1]

        def find_item(self, cb, label):
            for i in range(cb.count()):
                if self.item_label(cb, i) == label:
                    return i
            return -1

        # ----- settings -----
        def collect_settings(self):
            kind, _dev = self.cb_source.currentData()
            xr = self.spec_plot.viewRange()[0]
            return {
                "source_kind": kind,
                "source_label": self.item_label(self.cb_source, self.cb_source.currentIndex()),
                "wav_path": getattr(self, "wav_path", None),
                "rate": self.cb_rate.currentData(),
                "lo": self.lo,
                "tune_hz": self.tune_hz,
                "mode": self.mode(),
                "bw_by_mode": self.bw_by_mode,
                "pitch": self.sp_pitch.value(),
                "agc": self.cb_agc.currentText(),
                "volume": self.sl_vol.value(),
                "out_label": self.item_label(self.cb_out, self.cb_out.currentIndex()),
                "swap": self.cb_swap.isChecked(),
                "corr": self.cb_corr.isChecked(),
                "scatter": self.cb_scatter.isChecked(),
                "cat_port": self.cb_cat_port.currentData(),
                "cat_baud": self.cb_cat_baud.currentData(),
                "cat_on": self.cb_cat_on.isChecked(),
                "lo_offset": self.sp_lo_off.value(),
                "cat_follow_mode": self.cb_cat_mode.isChecked(),
                "cat_click": self.cb_cat_click.isChecked(),
                "band_mem": self.band_mem,
                "s_cal": self.sp_scal.value(),
                "auto_levels": self.cb_auto.isChecked(),
                "wf_min": self.sp_min.value(),
                "wf_max": self.sp_max.value(),
                "decode": self.cb_decode.isChecked(),
                "auto_wpm": self.cb_auto_wpm.isChecked(),
                "wpm": self.sp_wpm.value(),
                "det_bw": self.sp_dbw.value(),
                "matched": self.cb_matched.isChecked(),
                "squelch": self.sp_sq.value(),
                "scope_span": self.cb_span.currentData(),
                "afc": self.cb_afc.isChecked(),
                "dec_shift": self.dec_shift,
                "x_range": [xr[0], xr[1]],
                "geometry": bytes(self.saveGeometry().toBase64()).decode(),
            }

        def apply_settings(self, st):
            """Set widgets from saved settings; their handlers update the engine."""
            if not st:
                return
            g = st.get
            if g("geometry"):
                self.restoreGeometry(QtCore.QByteArray.fromBase64(g("geometry").encode()))
            if args.rate is None and g("rate"):
                i = self.cb_rate.findData(g("rate"))
                if i >= 0:
                    self.cb_rate.setCurrentIndex(i)
            if args.lo is None and g("lo"):
                self.lo = int(g("lo"))
                self.sp_lo.setValue(self.lo)
            if g("tune_hz"):
                self.tune_hz = int(g("tune_hz"))
            if isinstance(g("bw_by_mode"), dict):
                self.bw_by_mode.update({k: int(v) for k, v in g("bw_by_mode").items() if k in MODES})
            if g("pitch"):
                self.sp_pitch.setValue(int(g("pitch")))
            mode = g("mode") if g("mode") in MODES else "CW"
            for b in self.mode_group.buttons():
                b.setChecked(b.text() == mode)
            self.mode_changed(None)
            if g("agc") in ("Off", "Fast", "Slow"):
                self.cb_agc.setCurrentText(g("agc"))
            if g("volume") is not None:
                self.sl_vol.setValue(int(g("volume")))
            if g("out_label"):
                i = self.find_item(self.cb_out, g("out_label"))
                if i >= 0:
                    self.cb_out.setCurrentIndex(i)
            if args.swap is None and g("swap") is not None:
                self.cb_swap.setChecked(bool(g("swap")))
            for cb, key in ((self.cb_corr, "corr"), (self.cb_auto, "auto_levels"),
                            (self.cb_auto_wpm, "auto_wpm"), (self.cb_matched, "matched"),
                            (self.cb_decode, "decode"), (self.cb_scatter, "scatter")):
                if g(key) is not None:
                    cb.setChecked(bool(g(key)))
            for sp, key in ((self.sp_min, "wf_min"), (self.sp_max, "wf_max"), (self.sp_wpm, "wpm"),
                            (self.sp_dbw, "det_bw"), (self.sp_sq, "squelch")):
                if g(key) is not None:
                    sp.setValue(int(g(key)))
            if g("s_cal") is not None:
                self.sp_scal.setValue(float(g("s_cal")))
            if isinstance(g("band_mem"), dict):
                names = {b[0] for b in BANDS}
                self.band_mem.update({k: list(v) for k, v in g("band_mem").items()
                                      if k in names and isinstance(v, list) and len(v) == 2})
            if g("cat_port"):
                i = self.cb_cat_port.findData(g("cat_port"))
                if i >= 0:
                    self.cb_cat_port.setCurrentIndex(i)
            if g("cat_baud"):
                i = self.cb_cat_baud.findData(g("cat_baud"))
                if i >= 0:
                    self.cb_cat_baud.setCurrentIndex(i)
            if g("lo_offset") is not None:
                self.sp_lo_off.setValue(int(g("lo_offset")))
            for cb, key in ((self.cb_cat_mode, "cat_follow_mode"), (self.cb_cat_click, "cat_click")):
                if g(key) is not None:
                    cb.setChecked(bool(g(key)))
            if g("cat_on") and self.cat is not None:
                self.cb_cat_on.setChecked(True)
            if g("scope_span") is not None:
                i = self.cb_span.findData(g("scope_span"))
                if i >= 0:
                    self.cb_span.setCurrentIndex(i)
            if g("afc") is not None:
                self.cb_afc.setChecked(bool(g("afc")))
            if g("dec_shift") is not None:
                self.set_dec_shift(float(g("dec_shift")))
            xr = g("x_range")
            if isinstance(xr, list) and len(xr) == 2:
                self.pending_xrange = xr

        def _connect_autosave(self):
            self.cb_afc.toggled.connect(self.schedule_save)
            for w in (self.cb_cat_on, self.cb_cat_mode, self.cb_cat_click):
                w.toggled.connect(self.schedule_save)
            self.cb_cat_port.currentIndexChanged.connect(self.schedule_save)
            self.cb_cat_baud.currentIndexChanged.connect(self.schedule_save)
            self.sp_lo_off.valueChanged.connect(self.schedule_save)
            self.sp_scal.valueChanged.connect(self.schedule_save)
            for w in (self.cb_rate, self.cb_agc, self.cb_out, self.cb_source, self.cb_span):
                w.currentIndexChanged.connect(self.schedule_save)
            for w in (self.sp_pitch, self.sp_bw, self.sl_vol, self.sp_min, self.sp_max,
                      self.sp_wpm, self.sp_dbw, self.sp_sq):
                w.valueChanged.connect(self.schedule_save)
            for w in (self.cb_swap, self.cb_corr, self.cb_auto, self.cb_decode, self.cb_scatter,
                      self.cb_auto_wpm, self.cb_matched):
                w.toggled.connect(self.schedule_save)
            self.mode_group.buttonClicked.connect(self.schedule_save)
            self.spec_plot.sigXRangeChanged.connect(self.schedule_save)

        def schedule_save(self, *_):
            if not self.loading and hasattr(self, "save_timer"):
                self.save_timer.start()  # debounce: save 0.5 s after the last change

        def save_now(self):
            try:
                save_settings(self.collect_settings())
            except OSError as e:
                self.status.showMessage(f"Settings not saved: {e}", 5000)

        def load_wav(self, path):
            try:
                self.wav_data, self.wav_rate = read_wav(path)
                self.wav_name = Path(path).name
                self.wav_path = str(path)
                return True
            except (OSError, ValueError, wave.Error) as e:
                QtWidgets.QMessageBox.warning(self, "WAV", str(e))
                return False

        def source_chosen(self, _):
            kind, _dev = self.cb_source.currentData()
            if kind == "wav":
                path, _f = QtWidgets.QFileDialog.getOpenFileName(self, "IQ WAV file", "", "WAV (*.wav)")
                if not path or not self.load_wav(path):
                    return
            self.restart_source()

        def toggle_run(self):
            if self.btn_run.text() == "Stop":
                self.engine.stop_input()
                self.btn_run.setText("Start")
            else:
                self.restart_source()

        def restart_source(self):
            kind, dev = self.cb_source.currentData()
            rate = self.cb_rate.currentData()
            if kind == "wav":
                if self.wav_data is None:
                    return
                rate = self.wav_rate
                label = f"WAV {self.wav_name}"
            elif kind == "test":
                label = "synthetic test (g=1.05, phi=3.0 deg)"
            else:
                label = sd.query_devices(dev)["name"]
            try:
                self.engine.start(kind, rate, device=dev, wav_data=self.wav_data)
            except Exception as e:  # PortAudio errors: bad rate, device busy
                self.engine.stop_input()
                self.btn_run.setText("Start")
                QtWidgets.QMessageBox.warning(self, "Source", f"Cannot open {label} at {rate} Hz:\n{e}")
                return
            self.btn_run.setText("Stop")
            self.setWindowTitle(f"IQ Viewer - {label} @ {rate} Hz")
            self.configure(self.engine.real_rate)

        def configure(self, rate):
            """Rebuild frequency axis and waterfall for a new sample rate."""
            self.rate = rate
            self.freqs = np.fft.fftshift(np.fft.fftfreq(self.nfft, 1 / rate))
            self.window = np.blackman(self.nfft)
            self.wnorm = float(np.sum(self.window))
            self.cols = WF_COLS if self.nfft % WF_COLS == 0 else self.nfft
            self.pool = self.nfft // self.cols
            self.wf_buf = np.zeros((2 * self.rows, self.cols), np.uint8)
            self.wf_idx = 0
            self.avg = None
            self.bal = None
            self.last_total = -1
            self.update_axis()

        def update_axis(self):
            df = self.rate / self.nfft
            x0 = (self.lo + self.freqs[0] - df / 2) / 1e3
            x1 = (self.lo + self.freqs[-1] + df / 2) / 1e3
            self.xaxis = (self.lo + self.freqs) / 1e3
            # setImage first: setRect scales by the current image size.
            self.wf_img.setImage(self.wf_buf[:self.rows], autoLevels=False, levels=(0, 255))
            self.wf_img.setRect(QtCore.QRectF(x0, 0, x1 - x0, self.rows))
            self.spec_plot.setLimits(xMin=x0, xMax=x1)
            self.wf_plot.setLimits(xMin=x0, xMax=x1)
            xr = self.pending_xrange
            self.pending_xrange = None
            if xr and x0 <= xr[0] < xr[1] <= x1:
                self.spec_plot.setXRange(xr[0], xr[1], padding=0)
            else:
                self.spec_plot.setXRange(x0, x1, padding=0)
            self.wf_plot.setYRange(0, self.rows, padding=0)
            self.clamp_tune()
            self.update_tune()

        def lo_changed(self):
            if self.sp_lo.value() == self.lo:
                return
            off = self.tune_hz - self.lo
            self.lo = self.sp_lo.value()
            self.tune_hz = self.lo + off
            self.update_axis()
            self.schedule_save()

        # ----- tuning -----
        def mode(self):
            return self.mode_group.checkedButton().text()

        def mode_changed(self, _):
            self.sp_bw.blockSignals(True)
            self.sp_bw.setValue(self.bw_by_mode[self.mode()])
            self.sp_bw.blockSignals(False)
            self.filter_changed()

        def filter_changed(self, *_):
            self.bw_by_mode[self.mode()] = self.sp_bw.value()
            self.engine.demod.set(mode=self.mode(), bw=float(self.sp_bw.value()),
                                  pitch=float(self.sp_pitch.value()))
            self.update_tune()

        def tune_click(self, hz):
            if self.mode() == "CW" and self.avg is not None:
                # Snap to the strongest bin within +-60 Hz.
                off = hz - self.lo
                m = np.abs(self.freqs - off) <= 60
                if m.any():
                    k = np.flatnonzero(m)[np.argmax(self.avg[m])]
                    hz = self.lo + self.freqs[k]
            self.tune_hz = round(hz)
            self.dec_shift = 0.0
            self.clamp_tune()
            self.update_tune()
            self.cat_send_tune()

        def tune_step(self, direction):
            step = 10 if self.mode() == "CW" else 100
            self.tune_hz = (self.tune_hz // step + direction) * step
            self.clamp_tune()
            self.update_tune()
            self.cat_send_tune()

        def clamp_tune(self):
            half = getattr(self, "rate", 48000) / 2 - 3000
            self.tune_hz = int(min(max(self.tune_hz, self.lo - half), self.lo + half))

        def update_tune(self):
            off = self.tune_hz - self.lo
            self.engine.demod.set(offset=float(off))
            # Decoder listens to the CW signal: the marker in CW, marker +- pitch in SSB.
            dec_off = float(self.dec_nominal() + self.dec_shift)
            dec = self.engine.decoder
            if dec.offset != dec_off:
                dec.retune(dec_off)
            if hasattr(self, "sc_lines"):
                self.draw_dec_marker()
            lo, hi = passband(self.mode(), self.sp_bw.value())
            for region, line in self.markers:
                region.setRegion(((self.tune_hz + lo) / 1e3, (self.tune_hz + hi) / 1e3))
                line.setValue(self.tune_hz / 1e3)
            self.schedule_save()
            f = f"{self.tune_hz:,}".replace(",", ".")
            self.lbl_freq.setText(f"{f} {self.mode()}")
            self.sp_pitch.setEnabled(self.mode() == "CW")
            self.update_band_ui()

        # ----- audio out -----
        def listen_toggled(self, on):
            if on:
                try:
                    self.engine.start_output(self.cb_out.currentData())
                except Exception as e:
                    self.btn_listen.setChecked(False)
                    QtWidgets.QMessageBox.warning(self, "Audio out", str(e))
            else:
                self.engine.stop_output()

        def output_chosen(self, _):
            if self.btn_listen.isChecked():
                self.listen_toggled(True)

        def swap_changed(self, v):
            self.engine.swap = v
            self.reset_avg()

        def reset_avg(self):
            self.avg = None
            self.bal = None

        # ----- display -----
        def update_display(self):
            if not hasattr(self, "freqs"):
                return
            need = max(self.nfft, STATS_LEN, int(round(self.rate / SCOPE_FS)) * SCOPE_FFT)
            data, total = self.engine.ring.latest(need)
            if total == self.last_total or total < self.nfft:
                return
            self.last_total = total
            i = data[:, 0].astype(np.float64)
            q = data[:, 1].astype(np.float64)
            if self.cb_swap.isChecked():
                i, q = q, i

            est = balance_estimate(i[-STATS_LEN:], q[-STATS_LEN:])
            if self.bal is None:
                self.bal = list(est)
            else:
                self.bal = [b + EMA * (e - b) for b, e in zip(self.bal, est)]
            dc_i, dc_q, g, phi = self.bal
            mono = abs(math.degrees(phi)) > MONO_PHASE_DEG
            use_corr = self.cb_corr.isChecked() and not mono
            self.engine.corr = (dc_i, dc_q, g, phi) if use_corr else None
            if use_corr:
                i, q = correct(i, q, dc_i, dc_q, g, phi)

            z = (i[-self.nfft:] + 1j * q[-self.nfft:]) * self.window
            p = np.abs(np.fft.fftshift(np.fft.fft(z))) / self.wnorm
            pdb = 20 * np.log10(p + 1e-12)
            if self.avg is None:
                self.avg = pdb.copy()
            else:
                self.avg += 0.3 * (pdb - self.avg)
            self.spec_curve.setData(self.xaxis, self.avg)
            self.update_smeter(p)

            if self.cb_auto.isChecked():
                floor = float(np.percentile(self.avg, 30))
                lmin, lmax = floor - 3, floor + 45
                self.sp_min.setValue(int(lmin))
                self.sp_max.setValue(int(lmax))
                self.spec_plot.setYRange(floor - 15, floor + 75, padding=0)
            else:
                lmin, lmax = self.sp_min.value(), max(self.sp_max.value(), self.sp_min.value() + 1)
                self.spec_plot.setYRange(lmin - 10, lmax + 20, padding=0)

            # Waterfall: max-pool bins to columns, newest row on top.
            row = pdb.reshape(self.cols, self.pool).max(axis=1)
            u8 = np.clip((row - lmin) * (255 / (lmax - lmin)), 0, 255).astype(np.uint8)
            self.wf_idx = (self.wf_idx - 1) % self.rows
            self.wf_buf[self.wf_idx] = u8
            self.wf_buf[self.wf_idx + self.rows] = u8
            self.wf_img.setImage(self.wf_buf[self.wf_idx:self.wf_idx + self.rows],
                                 autoLevels=False, levels=(0, 255))

            if self.cb_scatter.isChecked():
                pts = min(2000, self.nfft)
                self.scat.setData(i[-pts:], q[-pts:])
            if self.cb_decode.isChecked():
                dec = self.engine.decoder
                self.update_scope(i, q)
                self.append_decoded(dec.read())
                self.set_led(dec.keydown)
                sq = "open" if dec.sq_open else "closed"
                self.lbl_dec.setText(f"{dec.current_wpm:4.1f} WPM  SNR {dec.snr:4.1f} dB  {sq}")
            self.update_stats(i, q, dc_i, dc_q, g, phi, mono, use_corr)

        def update_smeter(self, amp):
            """Passband power -> S-meter, with meter-like ballistics."""
            lo, hi = passband(self.mode(), self.sp_bw.value())
            off = self.tune_hz - self.lo
            db = band_power_dbfs(amp, self.freqs, off + lo, off + hi, self.window)
            dt = 1.0 / args.fps
            if self.sm_dbfs is None or db > self.sm_dbfs:
                a = min(1.0, dt / 0.03)  # ~30 ms attack
            else:
                a = min(1.0, dt / 0.4)   # ~0.4 s release
            self.sm_dbfs = db if self.sm_dbfs is None else self.sm_dbfs + a * (db - self.sm_dbfs)
            dbm = self.sm_dbfs + self.sp_scal.value()
            now = time.monotonic()
            if dbm >= self.sm_peak or now - self.sm_peak_t > 1.5:  # 1.5 s peak hold
                self.sm_peak = dbm
                self.sm_peak_t = now
            self.smeter.set_level(dbm, self.sm_peak,
                                  f"{s_units(dbm):6s} {dbm:6.1f} dBm  ({self.sm_dbfs:5.1f} dBFS)")

        def update_stats(self, i, q, dc_i, dc_q, g, phi, mono, use_corr):
            n = self.nfft
            peak = float(max(np.max(np.abs(i[-n:])), np.max(np.abs(q[-n:]))))
            rms_i = float(np.sqrt(np.mean((i - np.mean(i)) ** 2)))
            rms_q = float(np.sqrt(np.mean((q - np.mean(q)) ** 2)))
            db = lambda x: 20 * math.log10(x + 1e-12)
            lines = []
            if mono:
                lines += ["WARNING: I and Q are (nearly) identical.",
                          "Not IQ data. Check trx Usb Mode = IQ48/24",
                          "(Eng. menu 22.7), and the input device.", ""]
            lines += [
                "Blind estimate (whole band)",
                f"  Amplitude Q/I : {db(g):+6.2f} dB",
                f"  Phase error   : {math.degrees(phi):+6.2f} deg",
                f"  Est. IRR      : {irr_db(g, phi):6.1f} dB",
                f"  DC I / Q      : {dc_i:+.4f} / {dc_q:+.4f}",
                f"  RMS I / Q     : {db(rms_i):6.1f} / {db(rms_q):6.1f} dBFS",
                f"  Peak          : {db(peak):6.1f} dBFS" + ("  CLIP!" if peak >= 0.99 else ""),
            ]
            ti = tone_image(self.avg, self.freqs, DC_EXCLUDE_HZ)
            if ti:
                fs, ps, fi, pi_ = ti
                self.img_markers[0].setValue((fs + self.lo) / 1e3)
                self.img_markers[1].setValue((fi + self.lo) / 1e3)
                for m in self.img_markers:
                    m.setVisible(True)
                lines += [
                    "",
                    "Tone image check (strongest carrier)",
                    f"  Tone  : {fs:+9.1f} Hz  {ps:6.1f} dB",
                    f"  Image : {fi:+9.1f} Hz  {pi_:6.1f} dB",
                    f"  Tone IRR      : {ps - pi_:6.1f} dB",
                ]
            lines += ["", f"FFT {self.nfft}, bin {self.rate / self.nfft:.1f} Hz"]
            if use_corr:
                lines.append("Correction ON (numbers above = raw)")
            self.stats.setText("\n".join(lines))
            e = self.engine
            self.status_counts.setText(
                f"Input overflows: {e.overflows}   Audio underruns: {e.underruns}"
                + ("   Listening" if e.listen else ""))

        # ----- direct frequency entry -----
        def open_freq_pad(self, initial=""):
            pad = FreqPad(self, initial)
            if pad.exec() and pad.hz is not None:
                self.go_to_freq(pad.hz)

        def keyPressEvent(self, ev):
            # Digits typed anywhere a text field doesn't take them open the keypad.
            t = ev.text()
            if t and t in "0123456789.,":
                self.open_freq_pad(t.replace(",", "."))
            else:
                super().keyPressEvent(ev)

        def go_to_freq(self, hz):
            if self.cat is not None and self.cb_cat_on.isChecked() and self.cat.connected:
                self.cat.set_freq(hz)  # rig retunes; its echo moves LO and marker
                self.status.showMessage(f"Rig -> {hz / 1e3:.3f} kHz", 4000)
                return
            half = getattr(self, "rate", 48000) / 2 - 3000
            if abs(hz - self.lo) <= half:
                self.tune_hz = int(hz)
                self.dec_shift = 0.0
                self.update_tune()
            else:
                off = self.sp_lo_off.value() if self.cat is not None else 0
                self.set_lo(hz + off, hz)
                self.status.showMessage(
                    f"LO set locally (no CAT). Tune the rig to {hz / 1e3:.3f} kHz.", 6000)

        def closeEvent(self, ev):
            self.save_timer.stop()
            self.save_now()
            self.timer.stop()
            self.cat_timer.stop()
            if self.cat is not None:
                self.cat.stop()
            self.engine.close()
            super().closeEvent(ev)

    gui = Gui()
    gui.show()
    if args.listen:
        gui.btn_listen.setChecked(True)
    app.exec()


def main():
    ap = argparse.ArgumentParser(description="IQ spectrum/waterfall viewer, IQ balance check and receiver")
    ap.add_argument("--device", help="input device index or name substring (default: Malamute)")
    ap.add_argument("--list", action="store_true", help="list stereo input devices and exit")
    ap.add_argument("--wav", help="stereo IQ WAV file to play in a loop")
    ap.add_argument("--test", action="store_true", help="synthetic signal with known imbalance")
    ap.add_argument("--selftest", action="store_true", help="check estimator and demodulator, then exit")
    ap.add_argument("--listen", action="store_true", help="start with audio on")
    ap.add_argument("--rate", type=int, help="sample rate, Hz (default: saved, else 48000)")
    ap.add_argument("--fft", type=int, default=8192, help="FFT size (default 8192)")
    ap.add_argument("--rows", type=int, default=500, help="waterfall history rows")
    ap.add_argument("--fps", type=int, default=25, help="display updates per second")
    ap.add_argument("--lo", type=int, help="LO frequency, Hz (default: CwSkimmer.ini [sdrSR] CenterFreq)")
    ap.add_argument("--swap", action="store_true", default=None, help="start with I/Q swapped")
    args = ap.parse_args()

    if args.list:
        list_devices()
        return 0
    if args.selftest:
        return selftest()
    run_gui(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
