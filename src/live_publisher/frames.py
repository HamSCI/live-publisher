"""Row frames, as prototype/frames.py defines them, without numpy.

One frame carries one row of one stream.  Little-endian:

    magic   2s   b"LS"
    version B    1
    kind    B    0 = Doppler, 1 = band waterfall, 2 = series
    t       d    UTC seconds of the row
    f0      d    Hz of the first bin (series: 0)
    df      f    Hz per bin (series: 1)
    db0     f    dB of byte value 0 (series: 0)
    step    f    dB per byte step (series: 1)
    nlen    B    length of the stream name
    nbins   H    payload length in bytes
    name    nlen bytes, ASCII
    payload nbins bytes (series: nbins/4 float32 values)

Each frame travels as one binary websocket message, station to relay and relay
to browser, unchanged.  gmag-webui's public build decodes the same layout
(js/relay.js, HEADER_LEN 35).
"""
import math
import re
import struct

MAGIC = b"LS"
VERSION = 1
DOPPLER, BAND, SERIES = 0, 1, 2
MAX_VALUES = 16
HEAD = struct.Struct("<2sBBddfffBH")
MAX_BINS = 4096
MAX_FRAME = HEAD.size + 255 + MAX_BINS
NAME_RE = re.compile(rb"^[A-Za-z0-9._-]{1,32}$")


def encode_series(name, t, values):
    nb = name.encode("ascii")
    if not NAME_RE.match(nb):
        raise ValueError("bad stream name %r" % name)
    values = [float(v) for v in values]
    if not 1 <= len(values) <= MAX_VALUES or not all(math.isfinite(v) for v in values):
        raise ValueError("bad series values")
    if not math.isfinite(float(t)):
        raise ValueError("bad time")
    payload = struct.pack("<%df" % len(values), *values)
    return HEAD.pack(MAGIC, VERSION, SERIES, float(t), 0.0, 1.0, 0.0, 1.0,
                     len(nb), len(payload)) + nb + payload


def decode(buf):
    """frame bytes -> dict; raises ValueError on anything malformed.  A series
    frame also gives its float32 values as "values"."""
    if len(buf) < HEAD.size or len(buf) > MAX_FRAME:
        raise ValueError("frame size %d" % len(buf))
    magic, ver, kind, t, f0, df, db0, step, nlen, nbins = HEAD.unpack_from(buf)
    if magic != MAGIC or ver != VERSION or kind not in (DOPPLER, BAND, SERIES):
        raise ValueError("bad header")
    if len(buf) != HEAD.size + nlen + nbins or not 1 <= nbins <= MAX_BINS:
        raise ValueError("length mismatch")
    name = bytes(buf[HEAD.size:HEAD.size + nlen])
    if not NAME_RE.match(name):
        raise ValueError("bad stream name")
    if not all(math.isfinite(v) for v in (t, f0, df, db0, step)) or df <= 0 or step <= 0:
        raise ValueError("bad numbers")
    payload = bytes(buf[HEAD.size + nlen:])
    out = {"kind": kind, "name": name.decode(), "t": t, "f0": f0, "df": df, "db0": db0,
           "step": step, "bins": payload}
    if kind == SERIES:
        if nbins % 4 or nbins // 4 > MAX_VALUES:
            raise ValueError("bad series length")
        values = list(struct.unpack("<%df" % (nbins // 4), payload))
        if not all(math.isfinite(v) for v in values):
            raise ValueError("bad series values")
        out["values"] = values
    return out
