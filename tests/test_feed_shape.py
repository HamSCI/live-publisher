"""The mag feed's rows, checked against what reads them: the prototype relay's
decoder and gmag-webui's public build (js/relay.js on its public-build branch)."""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from live_publisher import feeds as F
from live_publisher import frames

HERE = Path(__file__).resolve().parent
REPOS = HERE.parents[1]


def test_series_round_trip():
    d = frames.decode(frames.encode_series("mag", 1795629601.25, [1.5, -2.25, 40000.0, 21.5]))
    assert (d["kind"], d["name"], d["t"]) == (frames.SERIES, "mag", 1795629601.25)
    assert d["values"] == [1.5, -2.25, 40000.0, 21.5]


def test_header_is_35_bytes_as_the_page_expects():
    assert frames.HEAD.size == 35


@pytest.mark.parametrize("bad", [
    lambda g: g[:-1], lambda g: g + b"x", lambda g: b"XX" + g[2:], lambda g: g[:20],
    lambda g: g[:-4] + b"\x00\x00\xc0\x7f",            # NaN
    lambda g: g.replace(b"mag", b"m g"),
])
def test_decode_refuses_malformed(bad):
    good = frames.encode_series("mag", 1.0, [1, 2, 3, 4])
    with pytest.raises(ValueError):
        frames.decode(bad(good))


def test_encode_refuses_too_many_values_or_a_bad_name():
    with pytest.raises(ValueError):
        frames.encode_series("mag", 1.0, [0.0] * (frames.MAX_VALUES + 1))
    with pytest.raises(ValueError):
        frames.encode_series("a b", 1.0, [1.0])


def test_frames_match_the_prototype_byte_for_byte():
    pytest.importorskip("numpy")
    sys.path.insert(0, str(HERE.parent / "prototype"))
    try:
        import frames as proto
    finally:
        sys.path.pop(0)
    ours = frames.encode_series("mag", 1795629601.25, [1.5, -2.25, 40000.0, 21.5])
    assert ours == proto.encode_series("mag", 1795629601.25, [1.5, -2.25, 40000.0, 21.5])
    assert proto.decode(ours)["kind"] == proto.SERIES


def test_mag_recorder_frames_pass_the_socket():
    sys.path.insert(0, str(REPOS / "mag-recorder/src"))
    try:
        from mag_recorder.core.live_feed import sample_frame
    except ImportError:
        pytest.skip("mag-recorder checkout not beside this one")
    finally:
        sys.path.pop(0)
    f = sample_frame({"ts": "2026-11-25T18:00:01.250Z", "rt": 21.5, "x": 1.5, "y": -2.25, "z": 4e4})
    d = frames.decode(f)
    assert (d["kind"], d["name"], d["t"]) == (frames.SERIES, "mag", 1795629601.25)
    assert F.FEEDS["mag"].fields == ("x", "y", "z", "rt")
    assert len(d["values"]) == len(F.FEEDS["mag"].fields)


def test_feed_socket_takes_only_turned_on_series(tmp_path):
    got = []
    on = {"mag"}
    fs = F.FeedSocket(str(tmp_path / "s.sock"), lambda: on, got.append, senders={"mag": None})
    assert fs.take(frames.encode_series("mag", 1.0, [1, 2, 3, 4]))
    assert not fs.take(frames.encode_series("other", 1.0, [1]))
    assert not fs.take(b"junk")
    on.clear()                                      # the operator turned it off
    assert not fs.take(frames.encode_series("mag", 1.0, [1, 2, 3, 4]))
    assert (len(got), fs.taken, fs.refused) == (1, 1, 3)
    fs.close()


def test_feed_socket_refuses_spectrum_kinds_for_a_series_feed(tmp_path):
    fs = F.FeedSocket(str(tmp_path / "s.sock"), lambda: {"mag"}, lambda b: None,
                      senders={"mag": None})
    band = frames.HEAD.pack(b"LS", 1, 1, 1.0, 14e6, 500.0, -120.0, 0.5, 3, 4) + b"mag" + bytes(4)
    assert frames.decode(band)["kind"] == 1
    assert not fs.take(band)
    fs.close()


def test_feed_socket_checks_the_sender_over_the_wire(tmp_path):
    """The kernel stamps each datagram with its sender's uid; a feed takes rows
    only from the user that owns it (mag-recorder's magrec in service)."""
    path = str(tmp_path / "s.sock")
    got = []
    me = os.getuid()
    fs = F.FeedSocket(path, lambda: {"mag"}, got.append, senders={"mag": me + 1})
    tx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    tx.sendto(frames.encode_series("mag", 1.0, [1, 2, 3, 4]), path)
    assert fs.recv_one(timeout=1) is False          # wrong uid
    fs.senders["mag"] = me
    tx.sendto(frames.encode_series("mag", 2.0, [1, 2, 3, 4]), path)
    assert fs.recv_one(timeout=1) is True
    assert len(got) == 1
    fs.close()


def test_socket_mode_lets_only_owner_and_group_write(tmp_path):
    path = tmp_path / "s.sock"
    fs = F.FeedSocket(str(path), lambda: set(), lambda b: None, senders={})
    assert oct(path.stat().st_mode & 0o777) == oct(0o660)
    fs.close()


def _relay_js():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    repo = REPOS / "gmag-webui"
    try:
        return subprocess.run(["git", "-C", str(repo), "show", "public-build:js/relay.js"],
                              capture_output=True, text=True, check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("gmag-webui checkout with a public-build branch not beside this one")


def test_gmag_webui_public_build_reads_our_rows(tmp_path):
    """Runs gmag-webui's own decoder (js/relay.js) on a row this client sends and on
    the hello the relay builds from it."""
    (tmp_path / "relay.mjs").write_text(_relay_js())
    row = frames.encode_series("mag", 1795629601.25, [1.5, -2.25, 40000.0, 21.5])
    hello = {"type": "hello", "stations": {
        "AC0G-B4": {"live": True, "last": 1.0, "grid": "EM38ww", "feeds": ["mag"], "streams": ["mag"]},
        "AC0G-S": {"live": True, "last": 1.0, "grid": "EM38ww", "feeds": ["doppler"], "streams": []}}}
    script = tmp_path / "check.mjs"
    script.write_text("""
import { decodeFrame, magSampleFromFrame, magStations } from "./relay.mjs";
const buf = Uint8Array.from(Buffer.from(process.argv[2], "base64"));
const frame = decodeFrame(buf);
console.log(JSON.stringify({sample: magSampleFromFrame(frame), stream: frame.stream,
                            stations: magStations(JSON.parse(process.argv[3]))}));
""")
    out = subprocess.run(["node", str(script), base64.b64encode(row).decode(), json.dumps(hello)],
                         capture_output=True, text=True, check=True, cwd=tmp_path).stdout
    got = json.loads(out)
    assert got["stream"] == "mag"
    assert got["sample"] == {"ts": "25 Nov 2026 18:00:01", "rt": 21.5, "x": 1.5, "y": -2.25, "z": 40000}
    assert got["stations"] == [{"name": "AC0G-B4", "grid": "EM38ww"}]
