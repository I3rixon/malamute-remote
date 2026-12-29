import settings


def test_defaults_and_partial_file(tmp_path):
    p = tmp_path / "s.json"
    assert settings.load(p)["lo_offset"] == {"CW": 0, "LSB": 0, "USB": 0}
    p.write_text('{"lo_offset": {"CW": -600}, "swap_iq": false}', encoding="utf-8")
    s = settings.load(p)
    assert s["lo_offset"] == {"CW": -600, "LSB": 0, "USB": 0}
    assert s["swap_iq"] is False and s["s_cal"] == -25.0
