"""The 40 m noise source (live_publisher.noise_source) against a fake stream:
no radiod, no network.  The fake hands the source what ka9q-python's
ManagedStream hands it, ka9q-python's own StreamQuality and GapEvent."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("ka9q")
pytest.importorskip("hamsci_dsp")

from ka9q.stream_quality import GapEvent, GapSource, StreamQuality
from hamsci_dsp.timing import AuthoritySnapshot

from live_publisher import noise_source as S
from live_publisher import noise_window as W

FS = 12000
T0 = 1797000000.0          # UTC of RTP 0 in the fake channel


def snapshot(u_ns=1500, state="locked", offset_ns=0, tier="T6"):
    std = None if u_ns is False else {"time_uncertainty_ns": u_ns, "clock_state": state,
                                      "time_coverage_factor": 2}
    return AuthoritySnapshot(
        utc_published=datetime.now(timezone.utc), a_level="A1", t_level_active=tier,
        t_level_available=[tier], t_level_witnesses=[], rtp_to_utc_offset_ns=offset_ns,
        sigma_ns=100, stations_contributing=[], last_transition_utc=None,
        disagreement_flags=[], standard=std)


class Reader:
    def __init__(self, snap):
        self.snap = snap

    def read(self):
        return self.snap


class FakeStream:
    """Stands in for ka9q.ManagedStream: records how it was asked for."""
    made = []

    def __init__(self, **kw):
        self.kw = kw
        self.started = self.stopped = False
        self.channel = SimpleNamespace(ssrc=4242, sample_rate=FS, frequency=kw["frequency_hz"],
                                       gps_time=0, rtp_timesnap=0, pairs=[])
        self.channel.update_anchor = lambda g, r: self.channel.pairs.append((g, r))
        FakeStream.made.append(self)

    def start(self):
        self.started = True
        return self.channel

    def stop(self):
        self.stopped = True


class FakeControl:
    def __init__(self, ad_over=100, rf_gain=10.0, rf_atten=0.0, gain=0.0, agc=False):
        self.st = SimpleNamespace(
            frontend=SimpleNamespace(ad_over=ad_over, rf_gain=rf_gain, rf_atten=rf_atten),
            gain=gain, agc_enable=agc, low_edge=-5000.0, high_edge=5000.0,
            gps_time=None, rtp_timesnap=None)
        self.polls = 0
        self.removed = []
        self.fail = False

    def poll_status(self, ssrc, timeout=2.0):
        self.polls += 1
        if self.fail:
            raise TimeoutError("no status")
        return self.st

    def remove_channel(self, ssrc):
        self.removed.append(ssrc)


def rtp_to_utc(rtp, channel, wallclock_hint_sec=None):
    return T0 + rtp / FS


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make(snap=snapshot(), control=None, now=None, **kw):
    rows = []
    control = control or FakeControl()
    clock = now or Clock(T0 + 1.0)
    kw.setdefault("mono", Clock(0.0))
    kw.setdefault("rtp_to_utc", rtp_to_utc)
    src = S.NoiseSource("radiod-status.local", lambda t, v: rows.append((t, v)),
                        control=control, poll_control=control, stream_factory=FakeStream,
                        authority_reader=Reader(snap), now=clock, **kw)
    src.start()
    return src, rows, control, clock


def tone(n, amp=0.5):
    return (amp * np.exp(2j * np.pi * 1000.0 * np.arange(n) / FS)).astype(np.complex64)


def deliver(src, pos, x, epoch_start=False, epoch=1, gaps=(), rtp=None):
    q = StreamQuality(batch_start_sample=pos, batch_samples_delivered=len(x),
                      batch_gaps=list(gaps), sample_rate=FS, epoch=epoch,
                      epoch_start=epoch_start)
    q.delivered_rtp_start = pos if rtp is None else rtp
    src.on_samples(x, q)


def run_seconds(src, n, start=0, block=2400, **kw):
    x = tone(n * FS)
    for s in range(0, len(x), block):
        src.poll()
        deliver(src, start + s, x[s:s + block], epoch_start=(s == 0 and start == 0), **kw)


# ── the channel ──

def test_asks_for_its_own_iq_channel_with_fixed_gain():
    FakeStream.made.clear()
    src, _rows, _c, _clk = make()
    kw = FakeStream.made[-1].kw
    assert kw["frequency_hz"] == 7_040_000.0 and kw["preset"] == "iq"
    assert kw["sample_rate"] == 12000 and kw["agc_enable"] == 0 and kw["gain"] == 0.0
    assert kw["encoding"] == 4                           # F32
    assert "ssrc" not in kw                              # ka9q-python allocates it
    assert kw["on_samples"] == src.on_samples


def test_close_stops_the_stream_and_removes_the_channel():
    src, _rows, c, _clk = make()
    src.close()
    assert FakeStream.made[-1].stopped and c.removed == [4242]


# ── rows ──

def test_one_row_a_second_on_the_utc_second():
    src, rows, c, clk = make()
    src.poll()                       # status before the first window
    run_seconds(src, 3)
    assert [t for t, _v in rows] == [T0, T0 + 1, T0 + 2]
    _t, v = rows[1]
    assert v[0] == pytest.approx(-6.0206, abs=1e-3)
    assert v[2:4] == [FS, FS]
    assert v[5:8] == [10.0, 0.0, 0.0]
    assert v[9] == pytest.approx(1.5)
    assert int(v[10]) == W.F_NO_DBM                    # calibrated never, in this build


def test_overloads_are_the_counter_delta_between_rows():
    src, rows, c, clk = make()
    src.poll()
    run_seconds(src, 1)
    c.st.frontend.ad_over = 107
    src.poll()
    x = tone(FS)
    for s in range(0, FS, 2400):
        deliver(src, FS + s, x[s:s + 2400])
    assert rows[0][1][4] == 0                 # baseline taken at the anchor
    assert rows[1][1][4] == 7 and int(rows[1][1][10]) & W.F_OVERLOAD


def test_no_status_means_unknown_overloads_and_flag_64():
    c = FakeControl()
    c.fail = True
    src, rows, c, clk = make(control=c)
    src.poll()
    run_seconds(src, 1)
    (_t, v), = rows
    assert v[4] == -1 and int(v[10]) & W.F_NO_STATUS


def test_stale_status_is_not_trusted():
    src, rows, c, clk = make()
    src.poll()
    src.mono.t += 10.0               # the last reading is now 10 s old
    x = tone(FS)
    for s in range(0, FS, 2400):
        deliver(src, s, x[s:s + 2400], epoch_start=(s == 0))
    assert int(rows[0][1][10]) & W.F_NO_STATUS


def test_agc_found_on_is_flagged():
    src, rows, _c, _clk = make(control=FakeControl(agc=True))
    src.poll()
    run_seconds(src, 1)
    assert int(rows[0][1][10]) & W.F_NO_STATUS


def _gain_flags(rows):
    return [bool(int(v[10]) & 128) for _t, v in rows]


def test_a_gain_step_flags_the_first_row_that_reports_it_and_no_other():
    src, rows, c, _clk = make()
    run_seconds(src, 2)
    c.st.frontend.rf_gain = 4.5
    run_seconds(src, 2, start=2 * FS)
    assert [v[5] for _t, v in rows] == [10.0, 10.0, 4.5, 4.5]
    assert _gain_flags(rows) == [False, False, True, False]


def test_an_attenuator_step_is_flagged_too():
    src, rows, c, _clk = make()
    run_seconds(src, 1)
    c.st.frontend.rf_atten = 10.0
    run_seconds(src, 1, start=FS)
    assert _gain_flags(rows) == [False, True]


def test_a_gain_step_during_a_status_outage_is_flagged_when_status_returns():
    src, rows, c, _clk = make()
    run_seconds(src, 1)
    c.fail = True
    src.mono.t += 10.0                       # the last reading goes stale
    run_seconds(src, 1, start=FS)
    c.fail = False
    c.st.frontend.rf_gain = 4.5
    run_seconds(src, 1, start=2 * FS)
    assert int(rows[1][1][10]) & W.F_NO_STATUS
    assert _gain_flags(rows) == [False, False, True]


def test_a_gain_radiod_stops_reporting_is_not_called_a_step():
    src, rows, c, _clk = make()
    run_seconds(src, 1)
    c.st.frontend.rf_gain = None
    run_seconds(src, 1, start=FS)
    c.st.frontend.rf_gain = 10.0
    run_seconds(src, 1, start=2 * FS)
    assert _gain_flags(rows) == [False, False, False]


def test_a_gap_event_counts_as_dropped():
    src, rows, _c, _clk = make()
    src.poll()
    x = tone(FS)
    x[2400:2640] = 0
    gap = GapEvent(source=GapSource.NETWORK_LOSS, position_samples=2400,
                   duration_samples=240, timestamp_utc="")
    for s in range(0, FS, 2400):
        deliver(src, s, x[s:s + 2400], epoch_start=(s == 0),
                gaps=[gap] if s == 2400 else [])
    (_t, v), = rows
    assert v[3] == FS - 240 and int(v[10]) & W.F_DROPPED


# ── timing ──

def test_no_snapshot_claims_no_uncertainty():
    src, rows, _c, _clk = make(snap=None)
    src.poll()
    run_seconds(src, 1)
    (_t, v), = rows
    assert v[9] == 0.0 and int(v[10]) & W.F_NO_CLOCK_U


def test_a_snapshot_that_arrives_after_the_anchor_is_not_claimed():
    reader = Reader(None)
    src, rows, _c, _clk = make(snap=None)
    src.reader = reader
    src.poll()
    run_seconds(src, 1, block=FS // 2)
    reader.snap = snapshot()
    run_seconds(src, 1, start=FS)
    assert all(int(v[10]) & W.F_NO_CLOCK_U for _t, v in rows)


def test_coasting_clock_is_flagged():
    src, rows, _c, _clk = make(snap=snapshot(u_ns=2_000_000, state="holdover", tier="T1"))
    src.poll()
    run_seconds(src, 1)
    (_t, v), = rows
    assert int(v[10]) & W.F_COASTING and v[9] == pytest.approx(2000.0)


def test_older_producer_without_standard_fields_falls_back_to_standard_timing():
    src, rows, _c, _clk = make(snap=snapshot(u_ns=False, tier="T4"))
    src.poll()
    run_seconds(src, 1)
    (_t, v), = rows
    # U = 2 u_c, and T4's floor dwarfs the 100 ns sigma.  hamsci-dsp owns the
    # floor: 1 ms to 0.19, 20 ms from the release that counts radiod's delay.
    from hamsci_dsp.timing import _TIER_FLOOR_NS
    expect_us = 2 * _TIER_FLOOR_NS["T4"] / 1000
    assert expect_us >= 2000
    assert v[9] == pytest.approx(expect_us, rel=1e-3) and not int(v[10]) & W.F_NO_CLOCK_U


def test_the_authority_offset_moves_the_labels():
    src, rows, _c, _clk = make(snap=snapshot(offset_ns=250_000_000))
    src.poll()
    run_seconds(src, 2)
    # first sample labelled T0 + 0.25: a short first window, then T0 + 1 whole
    assert rows[0][0] == T0 and rows[0][1][3] == FS - 3000
    assert rows[1][0] == T0 + 1 and rows[1][1][3] == FS


def test_an_anchor_that_is_not_ready_waits_for_a_later_delivery():
    src, rows, _c, clk = make()
    clk.t = T0 + 3600.0              # the channel's pair is an hour old
    src.poll()
    run_seconds(src, 1)
    assert rows == [] and src.windower.next_k is None


def test_a_host_clock_ahead_of_the_labels_never_empties_the_windows():
    # The host clock runs 3.2 s ahead of the RTP labels; ticks between
    # deliveries must not send windows whose samples are still on the way.
    clk = Clock(T0 + 3.2)
    src, rows, _c, _clk = make(now=clk)
    x = tone(3 * FS)
    for s in range(0, 3 * FS, 1200):
        src.poll()
        deliver(src, s, x[s:s + 1200], epoch_start=(s == 0))
        src.mono.t += 0.1
        clk.t += 0.1
        src.tick()
    assert [(t, v[3]) for t, v in rows] == [(T0, FS), (T0 + 1, FS), (T0 + 2, FS)]
    assert src.windower.discarded == 0


def test_a_wall_clock_anchor_claims_no_uncertainty():
    src, rows, _c, _clk = make(rtp_to_utc=lambda rtp, ch, wallclock_hint_sec=None: None)
    run_seconds(src, 2)
    assert src.anchor.source == "authority_on_wallclock"
    assert rows and all(int(v[10]) & W.F_NO_CLOCK_U for _t, v in rows)


def test_u_comes_from_the_snapshot_that_corrected_the_labels():
    reader = Reader(snapshot(u_ns=2_000_000, tier="T3"))
    src, rows, _c, _clk = make()
    src.reader = reader
    run_seconds(src, 1)
    reader.snap = snapshot(u_ns=1500, tier="T6")       # the station improves later
    src._auth = (None, None)
    run_seconds(src, 1, start=FS)
    assert [v[9] for _t, v in rows] == [pytest.approx(2000.0), pytest.approx(2000.0)]


def test_u_grows_by_the_authority_offset_moved_since_the_anchor():
    reader = Reader(snapshot(u_ns=1500))
    src, rows, _c, _clk = make()
    src.reader = reader
    run_seconds(src, 1)
    reader.snap = snapshot(u_ns=1500, offset_ns=-5000)  # 5 µs since the anchor
    src._auth = (None, None)
    run_seconds(src, 1, start=FS)
    assert rows[0][1][9] == pytest.approx(1.5) and rows[1][1][9] == pytest.approx(6.5)


def test_no_current_authority_stops_the_claim():
    reader = Reader(snapshot())
    src, rows, _c, _clk = make()
    src.reader = reader
    run_seconds(src, 1)
    reader.snap = None
    src._auth = (None, None)
    run_seconds(src, 1, start=FS)
    assert not int(rows[0][1][10]) & W.F_NO_CLOCK_U and int(rows[1][1][10]) & W.F_NO_CLOCK_U


def test_poll_refreshes_the_channels_rtp_time_pair():
    src, _rows, c, _clk = make()
    c.st.gps_time, c.st.rtp_timesnap = 123456789, 4242
    src.poll()
    assert src.stream.channel.pairs == [(123456789, 4242)]


def test_two_rows_on_one_status_reading_leave_the_second_unknown():
    src, rows, c, _clk = make()
    src.poll()
    deliver(src, 0, tone(2 * FS), epoch_start=True)    # one delivery closes two windows
    assert rows[0][1][4] == 0
    assert rows[1][1][4] == -1 and int(rows[1][1][10]) & W.F_NO_STATUS


# ── breaks ──

def test_a_restart_flags_the_window_and_relabels():
    src, rows, _c, clk = make()
    src.poll()
    x = tone(FS)
    deliver(src, 0, x[:6000], epoch_start=True)
    # A new epoch: positions from 0 again, RTP jumped 0.25 s ahead.
    y = tone(2 * FS)
    deliver(src, 0, y[:3000], epoch_start=True, epoch=2, rtp=9000)
    for s in range(3000, 2 * FS, 3000):
        deliver(src, s, y[s:s + 3000], epoch=2, rtp=9000 + s)
    assert [t for t, _v in rows][:2] == [T0, T0 + 1]
    assert int(rows[0][1][10]) & W.F_INVALID
    assert rows[0][1][3] == 6000              # closed at the restart, never refilled


def test_a_stall_sends_late_rows_with_flags():
    src, rows, _c, clk = make()
    src.poll()
    x = tone(FS // 2)
    deliver(src, 0, x, epoch_start=True)
    src.mono.t += 6.0                # six seconds pass with nothing from the stream
    src.tick()
    ts = [t for t, _v in rows]
    assert ts == [T0, T0 + 1, T0 + 2]
    assert all(int(v[10]) & W.F_DROPPED for _t, v in rows)
    assert int(rows[1][1][10]) & W.F_INVALID


def test_a_callback_error_never_reaches_the_stream():
    src, _rows, _c, _clk = make()
    src.emit = lambda t, v: 1 / 0
    src.poll()
    run_seconds(src, 1)          # no exception
    assert src.errors >= 1


# ── the feed: spec, default, and the datagram to the feed socket ──

from live_publisher import config as C
from live_publisher import feeds as F
from live_publisher import frames


def test_noise40_is_a_series_feed_with_the_window_fields_and_its_own_sender():
    spec = F.FEEDS["noise40"]
    assert spec.kind == frames.SERIES and spec.fields == W.FIELDS
    assert spec.default == "off" and spec.sender == "livenoise"


def test_noise40_is_off_until_the_operator_turns_it_on(tmp_path):
    site = tmp_path / "site.toml"
    site.write_text('[station]\ndesignator = "AC0G-S"\ngrid_square = "EM38ww"\n')
    cfg = C.load(tmp_path / "absent.toml", site_profile=site, hardware=lambda p: True)
    assert cfg.feeds["noise40"] is False and cfg.why["noise40"] == "default: off"
    p = tmp_path / "c.toml"
    C.set_feed(p, "noise40", True)
    assert "noise40" in C.load(p, site_profile=site, hardware=lambda p: False).enabled_feeds()


def test_a_row_travels_the_feed_socket(tmp_path):
    path = str(tmp_path / "s.sock")
    got = []
    fs = F.FeedSocket(path, lambda: {"noise40"}, got.append, senders={"noise40": None})
    tx = F.FeedSender("noise40", path)
    w = W.Windower(FS)
    w.anchor(0, T0)
    (win,) = w.push(0, tone(FS))
    tx.offer(*W.row(win, 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False))
    assert fs.recv_one(timeout=1) is True
    d = frames.decode(got[0])
    assert (d["name"], d["t"], len(d["values"])) == ("noise40", T0, 11)
    assert tx.sent == 1 and tx.dropped == 0
    fs.close()


def test_a_sender_with_no_socket_drops_the_row_and_goes_on(tmp_path):
    tx = F.FeedSender("noise40", str(tmp_path / "none.sock"))
    tx.offer(T0, [0.0] * 11)
    assert (tx.sent, tx.dropped) == (0, 1)


# ── the schema doc Devin reads ──

def test_the_schema_doc_decoder_reads_our_frames():
    import re
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs" / "feeds" / "noise40.md").read_text()
    code = re.search(r"```python\n(.*?)```", doc, re.S).group(1)
    code = code.split("async def main")[0].replace("import websockets", "")
    ns = {}
    exec(code, ns)
    assert ns["FIELDS"] == W.FIELDS
    vals = [-80.5, -70.25, 12000, 11760, 3, 10.0, 0.0, 0.0, 0.0, 1.5, 15]
    name, t, d = ns["decode"](frames.encode_series("noise40", T0, vals))
    assert (name, t) == ("noise40", T0) and d["flags"] == 15 and d["rms_dbfs"] == -80.5
    for i, f in enumerate(W.FIELDS):
        assert "| %d | `%s` |" % (i, f) in doc
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", doc)          # no IP addresses
    assert "/run/" not in doc and "/etc/" not in doc and ".local" not in doc
