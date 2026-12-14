"""The station's one link to the relay, as prototype/live_relay.py expects it.

1. The station opens wss://<relay>/live/ingest.  Nothing listens on the station.
2. The relay sends {"nonce": HEX}.
3. The station answers {"station": NAME, "sig": SSHSIG, "grid": GRID6}: the nonce
   signed with the station key (ssh-keygen -Y sign -n live-stream).  The relay
   checks it against its allowed_signers file, where one line names this
   station and its public key, and answers {"ok": true}.
4. Each row then travels as one binary message.  The relay may send
   {"bands": [...]}; a magnetometer-only station ignores it.

A dropped link comes back on its own: waits of 1, 2, 4 ... 60 s, back to 1 s
after a link that held a minute.  Rows wait in a queue of ten minutes' worth
(the relay keeps no more); past that the oldest drop.
"""
import collections
import json
import logging
import subprocess
import threading
import time

from . import config as C

log = logging.getLogger("live-publisher")

SIG_NAMESPACE = "live-stream"
QUEUE_ROWS = 600
BACKOFF_MAX = 60
STEADY_SECONDS = 60


def _default_connect(url):
    from websockets.sync.client import connect
    return connect(url, open_timeout=20, ping_interval=30, max_size=4096)


def _default_errors():
    from websockets.exceptions import WebSocketException
    return (OSError, WebSocketException, RuntimeError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError, TimeoutError)


class Link:
    def __init__(self, url, station, key, grid="", sign=None, connect=None, wait=None,
                 clock=time.monotonic, errors=None, queue_rows=QUEUE_ROWS):
        self.url, self.station, self.key = url, station, key
        self.grid = C.grid6(grid)
        self._sign = sign or self.ssh_sign
        self.connect = connect or _default_connect
        self._wait = wait
        self.clock = clock
        self._errors = errors
        self.q = collections.deque(maxlen=queue_rows)
        self.cv = threading.Condition()
        self.linked = False
        self.connects = self.failures = self.sent = self.dropped = 0
        self.last_error = ""
        self.recent_errors = collections.deque(maxlen=8)

    # ---- rows in ----
    def put(self, frame):
        with self.cv:
            if len(self.q) == self.q.maxlen:
                self.dropped += 1
            self.q.append(frame)
            self.cv.notify()

    # ---- sign-in ----
    def ssh_sign(self, nonce):
        p = subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", self.key, "-n", SIG_NAMESPACE],
                           input=nonce.encode(), capture_output=True, timeout=10, check=True)
        return p.stdout.decode()

    def hello(self, nonce):
        """The sign-in message: name, signature and six-character grid, nothing more."""
        return {"station": self.station, "sig": self._sign(nonce), "grid": self.grid}

    # ---- the link ----
    def session(self, ws, stop):
        nonce = json.loads(ws.recv(timeout=20))["nonce"]
        if not isinstance(nonce, str):
            raise ValueError("bad nonce")
        ws.send(json.dumps(self.hello(nonce)))
        if not json.loads(ws.recv(timeout=20)).get("ok"):
            raise RuntimeError("relay refused the link")
        self.linked = True
        self.connects += 1
        log.info("linked to %s as %s", self.url, self.station)
        while not stop.is_set():
            self.drain(ws)
            with self.cv:
                if not self.q:
                    self.cv.wait(1)
                batch = list(self.q)
                self.q.clear()
            for i, frame in enumerate(batch):
                try:
                    ws.send(frame)
                except BaseException:
                    with self.cv:            # keep what did not go, oldest first
                        for f in reversed(batch[i:]):
                            if len(self.q) == self.q.maxlen:
                                self.dropped += 1
                                break
                            self.q.appendleft(f)
                    raise
                self.sent += 1

    def drain(self, ws):
        """Read whatever the relay sent, without blocking.  Band requests and
        anything else go unanswered: this station offers no bands."""
        while True:
            try:
                m = ws.recv(timeout=0)
            except TimeoutError:
                return
            if isinstance(m, str):
                try:
                    json.loads(m)
                except ValueError:
                    log.debug("relay text ignored")

    def wait(self, seconds, stop):
        if self._wait is not None:
            return self._wait(seconds)
        return stop.wait(seconds)

    def run(self, stop):
        errors = self._errors or _default_errors()
        backoff = 1
        while not stop.is_set():
            started = self.clock()
            try:
                with self.connect(self.url) as ws:
                    self.session(ws, stop)
            except errors as e:
                self.failures += 1
                self.last_error = "%s: %s" % (type(e).__name__, e)
                self.recent_errors.append(self.last_error)
                log.warning("link: %s", self.last_error)
            self.linked = False
            if stop.is_set():
                break
            if self.clock() - started > STEADY_SECONDS:
                backoff = 1
            log.info("reconnecting in %d s (rows waiting %d, dropped %d)",
                     backoff, len(self.q), self.dropped)
            if self.wait(backoff, stop):
                break
            backoff = min(backoff * 2, BACKOFF_MAX)
        self.linked = False
