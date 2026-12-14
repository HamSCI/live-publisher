"""live-publisher command line.

    live-publisher run                       the service (systemd runs this)
    live-publisher inventory --json          sigmond contract §3
    live-publisher validate --json           sigmond contract §3
    live-publisher feed mag --off            the operator's switch (--on, --default)
    live-publisher status [--json]           feeds, link and counters of the running service
    live-publisher signer-line               this station's line for the relay's allowed_signers
    live-publisher allowed-signers KEYDIR    the relay's whole allowed_signers, from <station>.pub files
    live-publisher noise [--dry-run]         the noise40 producer (live-noise.service runs this)
    live-publisher version
"""
import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import CONTRACT_VERSION, __version__
from . import config as C
from . import registration
from .feeds import FEEDS, NOISE40_HZ
from .service import STATUS_FILE, Publisher

REPO = Path(__file__).resolve().parents[2]
DEPLOY_TOML = Path("/opt/git/sigmond/live-publisher/deploy.toml")


def _git():
    try:
        sha = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"],
                                    capture_output=True, text=True, timeout=5).stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None
    return {"sha": sha, "short": sha[:7], "dirty": dirty} if sha else None


def _status():
    try:
        return json.loads(STATUS_FILE.read_text())
    except (OSError, ValueError):
        return None


def _load(a):
    return C.load(a.config, site_profile=a.site_profile)


def validate(cfg):
    issues = list(cfg.issues)
    if cfg.enabled_feeds():
        if not os.path.exists(cfg.key):
            issues.append({"severity": "fail", "instance": "default",
                           "message": "station key %s missing: the relay cannot check this "
                                      "station (smd admin uploader manifest --write makes it)"
                                      % cfg.key})
        elif not os.access(cfg.key, os.R_OK) and os.geteuid() != 0:
            issues.append({"severity": "warn", "instance": "default",
                           "message": "station key %s not readable by this user" % cfg.key})
    return {"ok": not any(i["severity"] == "fail" for i in issues), "issues": issues}


def inventory(cfg):
    d = cfg.describe()
    st = _status()
    # live-noise.service, the noise40 producer, holds one radiod channel while
    # its feed is on.
    noise = bool(cfg.feeds.get("noise40"))
    return {
        "client": "live-publisher",
        "version": __version__,
        "contract_version": CONTRACT_VERSION,
        "config_path": str(cfg.path),
        "git": _git(),
        "instances": [{
            "instance": "default",
            "host": "localhost",
            "required_cores": [],
            "preferred_cores": "worker",
            "frequencies_hz": [NOISE40_HZ] if noise else [],
            "ka9q_channels": 1 if noise else 0,
            "uses_timing_calibration": False,
            "provides_timing_calibration": False,
            "data_path": {"kind": "other", "details": {
                "description": "rows other clients offer on %s" % cfg.socket,
                "upstream_clients": sorted({f.source for f in FEEDS.values()})}},
            "data_sinks": [],
            "disk_writes": [],
            "deploy_toml_path": str(DEPLOY_TOML),
            "live": {"relay": d["relay"], "station": d["station"], "grid": d["grid"],
                     "feeds": d["feeds"], "running": st},
        }],
        "restore_paths": [{"path": "/etc/live-publisher", "role": "config"},
                          {"path": "/run/live-publisher", "role": "runtime"}],
        "deps": {"git": []},
        "issues": cfg.issues,
    }


def cmd_feed(a):
    on = {"on": True, "off": False, "default": None}[a.state]
    C.set_feed(a.config, a.name, on)
    cfg = _load(a)
    state = "on" if cfg.feeds[a.name] else "off"
    print("%s: %s (%s); the service picks it up within 30 s" % (a.name, state, cfg.why[a.name]))
    return 0


def cmd_run(a):
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(levelname)s %(message)s")
    stop = threading.Event()
    pub = Publisher(a.config, a.site_profile)
    signal.signal(signal.SIGTERM, lambda *_: (stop.set(), pub.wake.set()))
    signal.signal(signal.SIGINT, lambda *_: (stop.set(), pub.wake.set()))
    signal.signal(signal.SIGHUP, lambda *_: pub.wake.set())
    pub.run(stop)
    return 0


def _noise_line(t, values):
    """One noise40 row as a JSON line: the fields by name, counts as integers."""
    from .noise_window import FIELDS, FLAG_NAMES
    d = dict(zip(FIELDS, values))
    for k in ("samples_expected", "samples_received", "adc_overloads", "flags"):
        d[k] = int(d[k])
    utc = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t))
    frac = ("%.6f" % (t % 1))[1:].rstrip("0").rstrip(".")
    out = {"t": t, "utc": utc + frac + "Z"}
    out.update(d)
    out["flag_names"] = [n for bit, n in FLAG_NAMES if d["flags"] & bit]
    return json.dumps(out)


def cmd_noise(a):
    """The noise40 producer.  --dry-run prints each row as a JSON line on
    stdout and never opens the feed socket."""
    logging.getLogger().setLevel(logging.INFO)
    raw, _err = C._read_toml(a.config)
    sect = ((raw.get("feeds") or {}).get("noise40") or {})
    radiod = a.radiod or sect.get("radiod")
    if not isinstance(radiod, str) or not radiod:
        print("live-publisher noise: no radiod status address (--radiod, or radiod = ... "
              "under [feeds.noise40] in %s)" % a.config, file=sys.stderr)
        return 2
    try:
        import hamsci_dsp.timing  # noqa: F401
        import ka9q  # noqa: F401
        import numpy  # noqa: F401
    except ImportError as e:
        print("live-publisher noise: %s; install the noise extra (needs the ka9q-python "
              "and hamsci-dsp checkouts beside this one)" % e, file=sys.stderr)
        return 2
    from . import feeds, noise_source
    if a.dry_run:
        sender = None

        def emit(t, values):
            print(_noise_line(t, values), flush=True)
    else:
        sender = feeds.FeedSender("noise40", _load(a).socket)
        emit = sender.offer
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    src = noise_source.NoiseSource(
        radiod, emit,
        client_id=noise_source.CLIENT_ID_DRY if a.dry_run else noise_source.CLIENT_ID)
    src.run(stop)
    print("live-publisher noise: %d rows, %d anchors, %d samples discarded, %d errors%s"
          % (src.rows, src.anchors, src.windower.discarded, src.errors,
             "" if sender is None else ", %d sent, %d dropped" % (sender.sent, sender.dropped)),
          file=sys.stderr)
    return 0


def main(argv=None):
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)   # never on stdout
    p = argparse.ArgumentParser(prog="live-publisher", description=__doc__.split("\n")[0])
    p.add_argument("--config", default=str(C.CONFIG_PATH))
    p.add_argument("--site-profile", default=str(C.SITE_PROFILE))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    for v in ("inventory", "validate", "status"):
        s = sub.add_parser(v)
        s.add_argument("--json", action="store_true")
    s = sub.add_parser("feed", help="turn a feed on or off, or back to its default")
    s.add_argument("name", choices=sorted(FEEDS))
    g = s.add_mutually_exclusive_group(required=True)
    for st in ("on", "off", "default"):
        g.add_argument("--" + st, dest="state", action="store_const", const=st)
    sub.add_parser("signer-line")
    s = sub.add_parser("allowed-signers")
    s.add_argument("keydir")
    sub.add_parser("version")
    s = sub.add_parser("noise", help="the noise40 producer: one-second 40 m noise rows")
    s.add_argument("--dry-run", action="store_true",
                   help="print each row as a JSON line; never touch the feed socket")
    s.add_argument("--radiod", help="radiod's status address (default: the config's)")
    a = p.parse_args(argv)

    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "version":
        print(__version__)
        return 0
    if a.cmd == "feed":
        return cmd_feed(a)
    if a.cmd == "noise":
        return cmd_noise(a)
    if a.cmd == "allowed-signers":
        sys.stdout.write(registration.allowed_signers(a.keydir))
        return 0
    cfg = _load(a)
    if a.cmd == "signer-line":
        try:
            print(registration.signer_line(cfg.station, Path(cfg.key + ".pub").read_text()))
        except (OSError, ValueError) as e:
            print("live-publisher: %s" % e, file=sys.stderr)
            return 1
        return 0
    if a.cmd == "inventory":
        print(json.dumps(inventory(cfg), indent=2 if not a.json else None))
        return 0
    if a.cmd == "validate":
        v = validate(cfg)
        if a.json:
            print(json.dumps(v))
        else:
            for i in v["issues"]:
                print("%-4s %s" % (i["severity"], i["message"]))
            print("ok" if v["ok"] else "FAILED")
        return 0 if v["ok"] else 1
    if a.cmd == "status":
        st = _status()
        if a.json:
            print(json.dumps({"config": cfg.describe(), "running": st}))
        else:
            for n, f in cfg.describe()["feeds"].items():
                print("%-4s %-3s %s" % (n, "on" if f["enabled"] else "off", f["decided_by"]))
            print("station %s, grid %s, relay %s" % (cfg.station, cfg.grid or "-", cfg.relay_url))
            if st is None:
                print("service: not running (no %s)" % STATUS_FILE)
            elif st["link"] is None:
                print("service: running, link closed (no feed on%s)"
                      % (", paused" if st["paused"] else ""))
            else:
                lk = st["link"]
                print("service: link %s; %d sent, %d dropped, %d waiting%s"
                      % ("up" if lk["linked"] else "down", lk["sent"], lk["dropped"],
                         lk["waiting"], "; " + lk["last_error"] if lk["last_error"] else ""))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
