"""The running service: one feed socket, and a link only while a feed is on.

Every REFRESH seconds (and on SIGHUP) it reads the configuration again.  When
the operator turns the last feed off, or sigmond writes the pause file, the
link closes within REFRESH seconds and nothing leaves the station.  When a
feed comes on (an operator's `--on`, or a magnetometer plugged in), the link
opens.  The feed socket stays bound throughout; it is local, and it refuses
rows of feeds that are off.
"""
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import config as C
from .feeds import FeedSocket, sender_uid
from .link import Link

log = logging.getLogger("live-publisher")

REFRESH = 30
PAUSE_FILE = Path("/run/live-publisher/pause")
STATUS_FILE = Path("/run/live-publisher/status.json")


class Publisher:
    def __init__(self, config_path=C.CONFIG_PATH, site_profile=C.SITE_PROFILE,
                 load=C.load, make_link=Link, pause_file=PAUSE_FILE, status_file=STATUS_FILE):
        self.config_path, self.site_profile = config_path, site_profile
        self.load, self.make_link = load, make_link
        self.pause_file, self.status_file = Path(pause_file), Path(status_file)
        self.on = set()
        self.cfg = None
        self.link = None
        self.link_key = None
        self.link_stop = None
        self.link_thread = None
        self.sock = None
        self.wake = threading.Event()

    def enabled(self):
        return self.on

    def put(self, frame):
        link = self.link
        if link is not None:
            link.put(frame)

    def refresh(self):
        cfg = self.load(self.config_path, site_profile=self.site_profile)
        self.cfg = cfg
        fatal = any(i["severity"] == "fail" for i in cfg.issues)
        paused = self.pause_file.exists()
        on = set() if (fatal or paused) else set(cfg.enabled_feeds())
        if on != self.on:
            log.info("feeds on: %s%s", ", ".join(sorted(on)) or "none",
                     " (paused)" if paused else "")
        self.on = on
        if self.sock is not None:
            self.sock.senders = {n: sender_uid(u) for n, u in cfg.senders.items()}
        key = (cfg.relay_url, cfg.station, cfg.key, cfg.grid)
        if self.link is not None and (not on or key != self.link_key):
            self.stop_link()
        if on and self.link is None:
            self.start_link(cfg, key)
        self.write_status()

    def start_link(self, cfg, key):
        self.link = self.make_link(cfg.relay_url, cfg.station, cfg.key, grid=cfg.grid)
        self.link_key = key
        self.link_stop = threading.Event()
        self.link_thread = threading.Thread(target=self.link.run, args=(self.link_stop,),
                                            name="link", daemon=True)
        self.link_thread.start()

    def stop_link(self):
        log.info("closing the link")
        self.link_stop.set()
        with self.link.cv:
            self.link.cv.notify_all()
        self.link_thread.join(30)
        self.link = self.link_key = self.link_stop = self.link_thread = None

    def status(self):
        lk = self.link
        return {"time": round(time.time(), 1), "feeds_on": sorted(self.on),
                "paused": self.pause_file.exists(),
                "link": None if lk is None else {
                    "relay": lk.url, "linked": lk.linked, "connects": lk.connects,
                    "failures": lk.failures, "sent": lk.sent, "dropped": lk.dropped,
                    "waiting": len(lk.q), "last_error": lk.last_error},
                "socket": None if self.sock is None else {
                    "taken": self.sock.taken, "refused": self.sock.refused}}

    def write_status(self):
        try:
            tmp = self.status_file.with_name(self.status_file.name + ".tmp")
            tmp.write_text(json.dumps(self.status()))
            os.replace(tmp, self.status_file)
        except OSError:
            pass

    def run(self, stop, refresh=REFRESH):
        self.refresh()
        self.sock = FeedSocket(self.cfg.socket, self.enabled, self.put,
                               senders={n: sender_uid(u) for n, u in self.cfg.senders.items()},
                               group=self.cfg.socket_group)
        reader = threading.Thread(target=self.sock.run, args=(stop,), name="feeds", daemon=True)
        reader.start()
        try:
            while not stop.is_set():
                self.wake.wait(refresh)
                self.wake.clear()
                if not stop.is_set():
                    self.refresh()
        finally:
            if self.link is not None:
                self.stop_link()
            self.sock.close()
