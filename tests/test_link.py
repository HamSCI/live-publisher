"""The link to the relay: signs in as the prototype relay expects, and reconnects
on its own with backoff, keeping the rows that waited."""
import asyncio
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from live_publisher import frames
from live_publisher.link import Link

HERE = Path(__file__).resolve().parent


class Closed(Exception):
    pass


class FakeWS:
    """One relay connection.  `script` answers the station's messages."""

    def __init__(self, ok=True, die_after=None, stop=None, after_ok=()):
        self.ok, self.die_after, self.stop = ok, die_after, stop
        self.after_ok = list(after_ok)
        self.inbox = [json.dumps({"nonce": "ab12"})]
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def recv(self, timeout=None):
        if self.inbox:
            return self.inbox.pop(0)
        raise TimeoutError

    def send(self, m):
        if isinstance(m, str):
            self.hello = json.loads(m)
            self.inbox.append(json.dumps({"ok": True} if self.ok else {"ok": False}))
            self.inbox += self.after_ok
            return
        if self.die_after is not None and len(self.sent) >= self.die_after:
            raise Closed("link dropped")
        self.sent.append(m)
        if self.stop is not None and len(self.sent) >= self.stop[1]:
            self.stop[0].set()


def row(t):
    return frames.encode_series("mag", float(t), [1.0, 2.0, 3.0, 20.0])


def make(connects, waits, stop, **kw):
    it = iter(connects)

    def connect(url):
        c = next(it, None)
        if c is None:
            stop.set()
            raise OSError("no more")
        if isinstance(c, Exception):
            raise c
        return c

    def wait(s):
        waits.append(s)
        return stop.is_set()

    link = Link("ws://127.0.0.1:1/live/ingest", "AC0G-B4", "/nonexistent", grid="EM38ww",
                sign=lambda n: "SIG(%s)" % n, connect=connect, wait=wait,
                errors=(OSError, Closed, RuntimeError), **kw)
    return link


def test_signs_the_relays_nonce_with_station_and_grid():
    stop = threading.Event()
    ws = FakeWS(stop=(stop, 1))
    link = make([ws], [], stop)
    link.put(row(1))
    link.run(stop)
    assert ws.hello == {"station": "AC0G-B4", "sig": "SIG(ab12)", "grid": "EM38ww"}
    assert ws.sent == [row(1)]


def test_reconnects_with_growing_backoff_and_keeps_waiting_rows():
    stop = threading.Event()
    waits = []
    ws = FakeWS(stop=(stop, 3))
    link = make([OSError("down"), OSError("down"), ws], waits, stop)
    for t in (1, 2, 3):
        link.put(row(t))
    link.run(stop)
    assert waits == [1, 2]
    assert ws.sent == [row(1), row(2), row(3)]
    assert link.connects == 1


def test_a_refused_sign_in_backs_off_like_any_failure():
    stop = threading.Event()
    waits = []
    link = make([FakeWS(ok=False), FakeWS(ok=False)], waits, stop)
    link.run(stop)
    assert waits[:2] == [1, 2]
    assert sum("refused" in e for e in link.recent_errors) == 2
    assert link.connects == 0


def test_a_drop_mid_send_loses_no_row():
    stop = threading.Event()
    first = FakeWS(die_after=1)
    second = FakeWS(stop=(stop, 2))
    link = make([first, second], [], stop)
    for t in (1, 2, 3):
        link.put(row(t))
    link.run(stop)
    assert first.sent == [row(1)]
    assert second.sent == [row(2), row(3)]


def test_backoff_is_capped_and_resets_after_a_long_link():
    stop = threading.Event()
    waits = []
    clock = [0.0]

    class Long(FakeWS):
        def send(self, m):
            clock[0] += 120                     # this link stayed up two minutes
            raise Closed("dropped")

    link = make([OSError()] * 8 + [Long(), OSError()], waits, stop, clock=lambda: clock[0])
    link.put(row(1))
    link.run(stop)
    assert waits[:8] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert waits[8:10] == [1, 2]


def test_queue_keeps_the_newest_rows():
    link = Link("ws://127.0.0.1:1/x", "AC0G-B4", "/k", queue_rows=3)
    for t in range(5):
        link.put(row(t))
    assert list(link.q) == [row(2), row(3), row(4)]
    assert link.dropped == 2


def test_relay_messages_are_ignored_not_fatal():
    stop = threading.Event()
    ws = FakeWS(stop=(stop, 1), after_ok=[json.dumps({"bands": ["20m"]}), "not json"])
    link = make([ws], [], stop)
    link.put(row(1))
    link.run(stop)
    assert ws.sent == [row(1)]


# ---- against the prototype relay itself, with real keys ------------------------------

def _relay_module():
    pytest.importorskip("numpy")
    pytest.importorskip("websockets")
    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen not installed")
    sys.path.insert(0, str(HERE.parent / "prototype"))
    try:
        import live_relay
    finally:
        sys.path.pop(0)
    return live_relay


class RelayThread:
    def __init__(self, lr, allowed, port=0):
        self.lr, self.allowed, self.port = lr, allowed, port
        self.ready = threading.Event()
        self.relay = None

    def start(self):
        self.t = threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True)
        self.t.start()
        assert self.ready.wait(5)
        return self

    async def _main(self):
        from websockets.asyncio.server import serve
        self.loop = asyncio.get_running_loop()
        self.done = asyncio.Event()
        self.relay = self.lr.Relay(self.allowed)
        async with serve(self.relay.route, "127.0.0.1", self.port, max_size=16384) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self.ready.set()
            await self.done.wait()

    def stop(self):
        self.loop.call_soon_threadsafe(self.done.set)
        self.t.join(5)


def _keys(tmp_path, station):
    key = tmp_path / "id_ed25519_host"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    from live_publisher import registration
    allowed = tmp_path / "allowed_signers"
    allowed.write_text(registration.signer_line(station, (tmp_path / "id_ed25519_host.pub").read_text()) + "\n")
    return key, allowed


def _wait(pred, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_prototype_relay_accepts_the_link_and_reconnects_after_a_restart(tmp_path):
    lr = _relay_module()
    key, allowed = _keys(tmp_path, "AC0G-B4")
    relay = RelayThread(lr, str(allowed)).start()
    port = relay.port
    stop = threading.Event()
    link = Link("ws://127.0.0.1:%d/live/ingest" % port, "AC0G-B4", str(key), grid="KK00dm22",
                wait=lambda s: stop.wait(0.2))
    t = threading.Thread(target=link.run, args=(stop,), daemon=True)
    t.start()
    try:
        now = time.time()
        link.put(row(now))
        assert _wait(lambda: "AC0G-B4" in relay.relay.stations
                     and relay.relay.stations["AC0G-B4"].streams.get("mag"))
        summary = relay.relay.stations["AC0G-B4"].summary()
        assert summary["feeds"] == ["mag"] and summary["grid"] == "KK00dm"

        relay.stop()                                  # the relay goes away ...
        assert _wait(lambda: not link.linked)
        link.put(row(now + 1))                        # ... a row waits ...
        relay = RelayThread(lr, str(allowed), port=port).start()   # ... and it comes back
        assert _wait(lambda: "AC0G-B4" in relay.relay.stations
                     and relay.relay.stations["AC0G-B4"].streams.get("mag"))
        assert link.connects >= 2
    finally:
        stop.set()
        t.join(5)
        relay.stop()


def test_prototype_relay_refuses_an_unregistered_station(tmp_path):
    lr = _relay_module()
    key, allowed = _keys(tmp_path, "AC0G-B4")
    relay = RelayThread(lr, str(allowed)).start()
    stop = threading.Event()
    link = Link("ws://127.0.0.1:%d/live/ingest" % relay.port, "AC0G-XX", str(key),
                wait=lambda s: stop.wait(0.2))
    t = threading.Thread(target=link.run, args=(stop,), daemon=True)
    t.start()
    try:
        assert _wait(lambda: link.failures >= 1)
        assert "AC0G-XX" not in relay.relay.stations and not link.linked
    finally:
        stop.set()
        t.join(5)
        relay.stop()
