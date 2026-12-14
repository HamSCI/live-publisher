"""The feeds this client knows, and the local socket other clients offer rows on.

A client offers rows as datagrams on /run/live-publisher/feeds.sock, one LS
frame each (docs/DESIGN.md, "Adding a feed from another client").  The socket
forwards a row only when all of these hold:

- the frame decodes, and its kind is the kind the feed declares;
- its stream name is a feed this client knows, and that feed is on now;
- it carries exactly the feed's fields, no more (so nothing extra, such as a
  position, can ride along on the end);
- the kernel says it came from the user that owns the feed (SO_PASSCRED).

A lost datagram loses one row, never the link.
"""
import grp
import logging
import os
import pwd
import select
import socket
import struct
from dataclasses import dataclass

from . import frames

log = logging.getLogger("live-publisher")

SOCKET_PATH = "/run/live-publisher/feeds.sock"
SOCKET_GROUP = "livefeed"
NOISE40_HZ = 7_040_000          # the noise40 producer's own radiod channel


@dataclass(frozen=True)
class FeedSpec:
    name: str
    kind: int
    fields: tuple
    source: str          # the sigmond client that offers it
    sender: str          # the user its rows must come from
    default: str         # "hardware": on where `device` exists; "off": off until turned on
    device: str = ""
    description: str = ""


FEEDS = {
    "mag": FeedSpec(
        name="mag", kind=frames.SERIES, fields=("x", "y", "z", "rt"),
        source="mag-recorder", sender="magrec", default="hardware",
        device="/dev/ttyMAG0",
        description="magnetometer, one reading a second: x, y, z (nT) and sensor temperature"),
    # Fields: noise_window.FIELDS (a test holds the two equal; this module
    # stays free of numpy).  Schema: docs/feeds/noise40.md.
    "noise40": FeedSpec(
        name="noise40", kind=frames.SERIES,
        fields=("rms_dbfs", "peak_dbfs", "samples_expected", "samples_received",
                "adc_overloads", "rf_gain_db", "rf_atten_db", "channel_gain_db",
                "dbm_offset_db", "time_uncertainty_us", "flags"),
        source="live-publisher", sender="livenoise", default="off",
        description="40 m noise, one-second windows at 7.040 MHz: RMS and peak (dBFS), "
                    "sample counts, overloads, gains, clock uncertainty, flags"),
}


def sender_uid(user):
    """uid of `user`, None for "" (any local user that can reach the socket),
    -1 when the user does not exist (nothing passes)."""
    if not user:
        return None
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return -1


class FeedSender:
    """The sending side, for a producer in this repository (live-noise): one
    datagram a row to the feed socket.  Best effort: with no socket, or a full
    one, the row drops and the producer goes on."""

    def __init__(self, name, path=SOCKET_PATH):
        self.name, self.path = name, path
        self.sent = self.dropped = 0
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.setblocking(False)

    def offer(self, t, values):
        try:
            self._sock.sendto(frames.encode_series(self.name, t, values), self.path)
        except (OSError, ValueError):
            self.dropped += 1
            return False
        self.sent += 1
        return True

    def close(self):
        self._sock.close()


class FeedSocket:
    """The feed socket.  `enabled()` gives the set of feeds on now; `put(frame)`
    hands a row to the link.  `senders` maps a feed to the uid its rows must come
    from (None: any)."""

    def __init__(self, path, enabled, put, senders=None, group=SOCKET_GROUP):
        self.path, self.enabled, self.put = path, enabled, put
        self.senders = dict(senders if senders is not None else
                            {n: sender_uid(f.sender) for n, f in FEEDS.items()})
        self.taken = self.refused = 0
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self.sock.bind(path)
        try:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        except (KeyError, PermissionError):
            pass
        os.chmod(path, 0o660)

    def take(self, buf, uid=None):
        """One datagram: forward it or count it refused.  `uid` is the sender the
        kernel reported; None when the caller did not ask (tests)."""
        try:
            d = frames.decode(buf)
        except ValueError:
            d = None
        spec = FEEDS.get(d["name"]) if d is not None else None
        ok = (spec is not None and d["kind"] == spec.kind and d["name"] in self.enabled()
              and len(d.get("values", ())) == len(spec.fields))
        if ok and uid is not None:
            want = self.senders.get(d["name"])
            ok = want is None or want == uid
        if not ok:
            self.refused += 1
            return False
        self.taken += 1
        self.put(bytes(buf))
        return True

    def recv_one(self, timeout=None):
        """Wait up to `timeout` s for one datagram and take it.  None on timeout."""
        r, _w, _x = select.select([self.sock], [], [], timeout)
        if not r:
            return None
        size = socket.CMSG_SPACE(struct.calcsize("3i"))
        buf, anc, _flags, _addr = self.sock.recvmsg(frames.MAX_FRAME + 1, size)
        uid = -1                     # no credentials: refuse when a sender is required
        for level, typ, data in anc:
            if level == socket.SOL_SOCKET and typ == socket.SCM_CREDENTIALS:
                _pid, uid, _gid = struct.unpack("3i", data[:struct.calcsize("3i")])
        return self.take(buf, uid)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.recv_one(timeout=1.0)
            except OSError as e:
                if stop.is_set():
                    return
                log.warning("feed socket: %s", e)

    def close(self):
        self.sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
