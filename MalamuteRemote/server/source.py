"""IQ input: the radio's sound device (with reconnect), a WAV loop or a test signal."""

import logging
import threading
import time

import numpy as np

from iqviz import iq_viewer as iq

log = logging.getLogger("source")
NOMINAL = 48000


class PortAudio:
    """The radio's recording device through sounddevice."""

    def find(self):
        return iq.find_device(None)

    def rescan(self):
        import sounddevice as sd
        sd._terminate()  # PortAudio lists devices only at start-up
        sd._initialize()

    def open(self, index, callback):
        import sounddevice as sd

        def cb(indata, frames, t, status):
            callback(indata[:, :2].copy())

        stream = sd.InputStream(device=index, channels=2, samplerate=NOMINAL, dtype="float32",
                                blocksize=iq.BLOCK, callback=cb)
        stream.start()
        return stream


class Source:
    """Calls on_block(ndarray[n, 2]) from its own thread. `ok` = blocks are arriving."""

    def __init__(self, kind, on_block, wav=None, audio=None, timeout=1.5, retry=2.0):
        self.kind = kind
        self.on_block = on_block
        self.audio = audio or PortAudio()
        self.timeout = timeout
        self.retry = retry
        self.rate = NOMINAL * (1 + iq.RATE_PPM * 1e-6) if kind == "device" else NOMINAL
        self.wav = None
        if kind == "wav":
            self.wav, self.rate = iq.read_wav(wav)
        self.last = None
        self.stop_evt = threading.Event()
        self.thread = None

    @property
    def ok(self):
        return self.last is not None and time.monotonic() - self.last < self.timeout

    def start(self):
        run = self._run_device if self.kind == "device" else self._run_paced
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _block(self, data):
        self.last = time.monotonic()
        self.on_block(data)

    def _run_device(self):
        while not self.stop_evt.is_set():
            stream = None
            try:
                index = self.audio.find()
                if index is not None:
                    self.last = None
                    stream = self.audio.open(index, self._block)
                    log.info("radio sound input %s opened", index)
                    opened = time.monotonic()
                    while not self.stop_evt.wait(self.timeout / 10):
                        if time.monotonic() - (self.last or opened) > self.timeout:
                            log.warning("no data from the radio sound input")
                            break
            except Exception as e:  # device busy or unplugged
                log.warning("radio sound input: %s", e)
            finally:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception as e:
                        log.warning("closing the sound input: %s", e)
            if self.stop_evt.wait(self.retry):
                break
            try:
                self.audio.rescan()
            except Exception as e:
                log.warning("sound device scan: %s", e)

    def _run_paced(self):
        t0, done = time.perf_counter(), 0
        while not self.stop_evt.is_set():
            if self.kind == "test":
                block = iq.synth_block(iq.BLOCK, self.rate, done, g=1.0, phi_deg=0.0, dc=(0, 0))
            else:
                block = np.take(self.wav, np.arange(done, done + iq.BLOCK), axis=0, mode="wrap")
            self._block(block)
            done += iq.BLOCK
            ahead = done / self.rate - (time.perf_counter() - t0)
            if ahead > 0:
                self.stop_evt.wait(ahead)
