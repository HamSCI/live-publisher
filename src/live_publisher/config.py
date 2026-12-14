"""/etc/live-publisher/live-publisher.toml, and what the station is called.

Each feed has one switch, `[feeds.<name>] enabled`:

- absent: the feed's default.  The magnetometer feed is opt-out: on where a
  magnetometer is attached (mag-recorder's /dev/ttyMAG0), off where none is.
  Any later feed (Doppler, waterfalls) would default off.
- `true` or `false`: the operator's choice, which wins and stays.  Installs
  and updates copy the example file only when none exists, so they never
  write over it.

The station's name and grid come from sigmond's site profile.  This module
reads the grid square and the designator from it, and nothing else: the
profile's latitude, longitude and elevation never enter this client (public
data policy, rule 6).
"""
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .feeds import FEEDS, SOCKET_GROUP, SOCKET_PATH

CONFIG_PATH = Path("/etc/live-publisher/live-publisher.toml")
SITE_PROFILE = Path("/etc/sigmond/site-profile.toml")
RELAY_URL = "wss://wd30.wsprdaemon.org/live/ingest"
STATION_KEY = "/etc/hs-uploader/keys/id_ed25519_host"

GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}([a-x]{2})?$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def grid6(g):
    """A Maidenhead square cut to at most six characters, or "" when it is not one."""
    if not isinstance(g, str):
        return ""
    g = g.strip()[:6]
    if len(g) not in (4, 6):
        return ""
    g = g[:2].upper() + g[2:4] + g[4:6].lower()
    return g if GRID_RE.match(g) else ""


def designator(name):
    """sigmond's normalize_designator: upper case, anything outside A-Z 0-9 - as '-'."""
    return re.sub(r"[^A-Z0-9-]", "-", (name or "").strip().upper())


@dataclass
class Config:
    path: Path
    relay_url: str = RELAY_URL
    key: str = STATION_KEY
    station: str = ""
    grid: str = ""
    socket: str = SOCKET_PATH
    socket_group: str = SOCKET_GROUP
    feeds: dict = field(default_factory=dict)      # name -> on now
    why: dict = field(default_factory=dict)        # name -> what decided it
    senders: dict = field(default_factory=dict)    # name -> user its rows come from
    issues: list = field(default_factory=list)

    def enabled_feeds(self):
        return sorted(n for n, on in self.feeds.items() if on)

    def public(self):
        """Everything this station tells the relay about itself."""
        return {"station": self.station, "grid": self.grid}

    def describe(self):
        return {"config_path": str(self.path), "relay": self.relay_url, "key": self.key,
                "station": self.station, "grid": self.grid, "socket": self.socket,
                "feeds": {n: {"enabled": self.feeds[n], "decided_by": self.why[n],
                              "source": FEEDS[n].source, "sender": self.senders[n],
                              "fields": list(FEEDS[n].fields)} for n in sorted(self.feeds)}}


def _read_toml(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f), None
    except FileNotFoundError:
        return {}, None
    except (OSError, tomllib.TOMLDecodeError) as e:
        return {}, str(e)


def _station_from_site(site, hostname):
    for v in ((site.get("station") or {}).get("designator"),
              (site.get("heartbeat") or {}).get("station")):
        if isinstance(v, str) and designator(v):
            return designator(v)
    host = hostname if hostname is not None else socket.gethostname()
    return designator((host or "").split(".")[0])


def load(path=CONFIG_PATH, site_profile=SITE_PROFILE, hostname=None, hardware=os.path.exists):
    path = Path(path)
    cfg = Config(path=path)

    def issue(sev, msg):
        cfg.issues.append({"severity": sev, "instance": "default", "message": msg})

    raw, err = _read_toml(path)
    if err:
        issue("fail", "%s unreadable, every feed off: %s" % (path, err))
    site, serr = _read_toml(site_profile)
    if serr:
        issue("warn", "%s unreadable: %s" % (site_profile, serr))

    relay = raw.get("relay") or {}
    cfg.relay_url = relay.get("url", RELAY_URL)
    cfg.key = relay.get("key", STATION_KEY)
    u = urlsplit(cfg.relay_url if isinstance(cfg.relay_url, str) else "")
    if not (u.scheme == "wss" or (u.scheme == "ws" and u.hostname in LOOPBACK)) or not u.hostname:
        issue("fail", "relay url %r: must be wss:// (ws:// only to loopback)" % (cfg.relay_url,))

    st = raw.get("station") or {}
    name = st.get("name") or _station_from_site(site, hostname)
    cfg.station = name if isinstance(name, str) else ""
    if not NAME_RE.match(cfg.station):
        issue("fail", "station name %r: letters, digits, . _ - only, at most 32" % (name,))
    cfg.grid = grid6(st.get("grid") or (site.get("station") or {}).get("grid_square"))
    if not cfg.grid:
        issue("warn", "no grid square: the relay will show the station without one")

    fs = raw.get("feeds") or {}
    cfg.socket = fs.get("socket", SOCKET_PATH) if isinstance(fs.get("socket", ""), str) else SOCKET_PATH
    for n, sect in fs.items():
        if isinstance(sect, dict) and n not in FEEDS:
            issue("warn", "feed %r: not a feed this client knows; ignored" % n)
    for n, spec in FEEDS.items():
        sect = fs.get(n) if isinstance(fs.get(n), dict) else {}
        cfg.senders[n] = sect.get("sender", spec.sender)
        val = sect.get("enabled")
        if err:
            cfg.feeds[n], cfg.why[n] = False, "config unreadable"
        elif isinstance(val, bool):
            cfg.feeds[n], cfg.why[n] = val, "operator: %s" % ("on" if val else "off")
        elif val is not None:
            cfg.feeds[n], cfg.why[n] = False, "config: enabled not true/false"
            issue("fail", "feed %r: enabled must be true or false, not %r" % (n, val))
        elif spec.default == "hardware":
            present = bool(hardware(spec.device))
            cfg.feeds[n] = present
            cfg.why[n] = "default: %s" % ("magnetometer attached" if present else "no magnetometer")
        else:
            cfg.feeds[n], cfg.why[n] = False, "default: off"
    return cfg



def atomic_write(path, text, default_mode=0o644):
    """Replace ``path`` with ``text`` in one step, safely when run as root.

    mkstemp in the target's directory gives an unpredictable name created O_EXCL at
    0600, so a symlink planted beside the file cannot redirect the write (a fixed
    '<name>.tmp' could).  The old file's mode and owner go onto the descriptor before
    any content; the temp is removed on any failure."""
    import tempfile
    path = Path(path)
    st = path.stat() if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, (st.st_mode & 0o777) if st else default_mode)
        if st is not None:
            try:
                os.fchown(fd, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        with os.fdopen(fd, "w") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise

def set_feed(path, name, on):
    """Write the operator's switch for one feed: True, False, or None (remove it,
    so the default applies).  Keeps every other line of the file."""
    if name not in FEEDS:
        raise ValueError("unknown feed %r (known: %s)" % (name, ", ".join(sorted(FEEDS))))
    path = Path(path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    table = "feeds.%s" % name
    head = next((i for i, ln in enumerate(lines)
                 if re.match(r"\s*\[\s*" + re.escape(table) + r"\s*\]\s*(#.*)?$", ln.rstrip("\n"))),
                None)
    new = None if on is None else "enabled = %s\n" % ("true" if on else "false")
    if head is None:
        if new is not None:
            sep = "\n" if "".join(lines).strip() else ""
            lines += [sep + "[%s]\n" % table, new]
    else:
        end = head + 1
        while end < len(lines) and not lines[end].lstrip().startswith("["):
            end += 1
        at = next((i for i in range(head + 1, end)
                   if re.match(r"\s*enabled\s*=", lines[i])), None)
        if at is not None:
            if new is None:
                del lines[at]
            else:
                lines[at] = new
        elif new is not None:
            lines.insert(head + 1, new)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, "".join(lines))
