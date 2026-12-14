"""Policy rule 6: a station shows its six-character grid square, never its position."""
import json

from live_publisher import config as C
from live_publisher import feeds as F
from live_publisher import frames
from live_publisher.link import Link

PRECISE = """
[station]
callsign = "AC0G"
grid_square = "KK00dm22"
latitude = 10.51234
longitude = 20.26789
elevation_m = 317
designator = "AC0G-B4"
"""


def test_grid_is_cut_to_six_characters(tmp_path):
    sp = tmp_path / "sp.toml"
    sp.write_text(PRECISE)
    assert C.load(tmp_path / "x.toml", site_profile=sp).grid == "KK00dm"


def test_grid6_passes_nothing_finer_or_odd():
    assert C.grid6("em38WW") == "EM38ww"
    assert C.grid6("EM38") == "EM38"
    assert C.grid6("KK00dm22") == "KK00dm"
    for bad in ("10.51,20.26", "", None, "ZZ99zz", "EM3", 10.5):
        assert C.grid6(bad) == ""


def test_an_operator_grid_is_held_to_six_characters(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[station]\ngrid = "KK00dm22"\n')
    assert C.load(p, site_profile=tmp_path / "none.toml").grid == "KK00dm"


def test_nothing_the_station_reports_carries_the_position(tmp_path):
    sp = tmp_path / "sp.toml"
    sp.write_text(PRECISE)
    cfg = C.load(tmp_path / "x.toml", site_profile=sp)
    blob = json.dumps(cfg.public()) + json.dumps(cfg.describe())
    for needle in ("10.51", "20.26", "latitude", "longitude", "lat", "lon", "elevation", "317"):
        assert needle not in blob, needle


def test_sign_in_carries_only_station_signature_and_grid():
    link = Link("ws://127.0.0.1:1/x", "AC0G-B4", "/nonexistent", grid="KK00dm22",
                sign=lambda nonce: "SIG")
    hello = link.hello("00ff")
    assert set(hello) == {"station", "sig", "grid"}
    assert hello["grid"] == "KK00dm"


def test_a_mag_row_with_extra_values_never_leaves(tmp_path):
    """x, y, z, rt and nothing else: a row with two more values (a lat/lon
    tucked on the end) is refused at the socket."""
    got = []
    fs = F.FeedSocket(str(tmp_path / "s.sock"), lambda: {"mag"}, got.append, senders={"mag": None})
    assert fs.take(frames.encode_series("mag", 1.0, [1, 2, 3, 21.5]))
    assert not fs.take(frames.encode_series("mag", 1.0, [1, 2, 3, 21.5, 10.51, 20.26]))
    assert len(got) == 1
    fs.close()
