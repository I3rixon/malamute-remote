import struct

import numpy as np
import pytest

import protocol as p


@pytest.mark.parametrize("text,want", [
    ('{"t":"hello","v":1}', {"t": "hello", "v": 1}),
    ('{"t":"tune","hz":14025300}', {"t": "tune", "hz": 14025300}),
    ('{"t":"tap","hz":7010000,"snap":200}', {"t": "tap", "hz": 7010000, "snap": 200}),
    ('{"t":"offset","hz":-5000,"snap":60}', {"t": "offset", "hz": -5000, "snap": 60}),
    ('{"t":"mode","mode":"LSB"}', {"t": "mode", "mode": "LSB"}),
    ('{"t":"bw","mode":"CW","hz":250}', {"t": "bw", "mode": "CW", "hz": 250}),
    ('{"t":"listen","on":true}', {"t": "listen", "on": True}),
    ('{"t":"view","on":true,"lo":-24000,"hi":24000,"n":1024}',
     {"t": "view", "on": True, "lo": -24000, "hi": 24000, "n": 1024}),
])
def test_commands(text, want):
    assert p.parse(text) == want


@pytest.mark.parametrize("text", [
    "", "x", "[]", "null", "1", '{"t":"tx"}', '{"t":["tune"]}', '{"hz":1}',
    '{"t":"tune"}', '{"t":"tune","hz":14025300.5}', '{"t":"tune","hz":NaN}', '{"t":"tune","hz":true}',
    '{"t":"tune","hz":"14025300"}', '{"t":"tune","hz":1' + "0" * 400 + "}", '{"t":"tune","hz":1000}',
    '{"t":"mode","mode":"TX"}', '{"t":"bw","mode":"CW","hz":0}', '{"t":"listen","on":1}',
    '{"t":"view","on":true,"lo":10,"hi":10,"n":100}', '{"t":"view","on":true,"lo":0,"hi":10,"n":5000}',
    '{"t":"offset","hz":99999999,"snap":60}', '{"t":"tap","hz":7010000,"snap":-1}',
    "[" * 100000, b"\x01\x02",
])
def test_garbage_is_a_value_error(text):
    with pytest.raises(ValueError):
        p.parse(text)


def test_frames():
    a = p.audio_frame(7, np.array([1, -2], np.int16))
    assert a == struct.pack("<BIhh", 1, 7, 1, -2)
    assert p.audio_frame(2**32, np.zeros(1, np.int16))[1:5] == b"\0\0\0\0"
    assert p.spectrum_frame(-24000, 24000, b"\x05\x06") == struct.pack("<BiiH", 2, -24000, 24000, 2) + b"\x05\x06"
