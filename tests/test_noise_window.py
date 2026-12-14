"""The 40 m noise feed's window maths (live_publisher.noise_window): pure, no I/O."""
import math

import pytest

np = pytest.importorskip("numpy")

from live_publisher import frames
from live_publisher import noise_window as W

FS = 12000


def tone(n, amp=0.5, real=False, f=1000.0, start=0):
    i = np.arange(start, start + n)
    if real:
        return (amp * np.cos(2 * np.pi * f * i / FS)).astype(np.complex64)
    return (amp * np.exp(2j * np.pi * f * i / FS)).astype(np.complex64)


def feed(w, x, pos=0, block=240, gaps=()):
    out = []
    for s in range(0, len(x), block):
        out += w.push(pos + s, x[s:s + block], [g for g in gaps if s <= g[0] - pos < s + block])
    return out


# ── decibels ──

def test_db_of_a_known_power():
    assert W.power_db(0.25) == pytest.approx(-6.0206, abs=1e-4)
    assert W.power_db(1.0) == 0.0


def test_db_of_zero_is_the_floor_never_minus_infinity():
    assert W.power_db(0.0) == W.DB_FLOOR
    assert W.power_db(1e-40) == W.DB_FLOOR
    assert math.isfinite(W.DB_FLOOR)


# ── windows on the UTC second ──

def test_complex_tone_of_known_amplitude():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    wins = feed(w, tone(FS))
    assert [x.k for x in wins] == [1000]
    t, v = W.row(wins[0], overloads=0, fe=W.FrontEnd(0.0, 0.0, 0.0, False),
                 dbm_offset=None, u_us=1.0, coasting=False)
    assert t == 1000.0
    assert v[0] == pytest.approx(-6.0206, abs=1e-3)       # rms: |x| = 0.5
    assert v[1] == pytest.approx(-6.0206, abs=1e-3)       # peak
    assert v[2:4] == [FS, FS]


def test_real_cosine_rms_is_amplitude_over_root_two():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, tone(FS, amp=1.0, real=True))
    _t, v = W.row(win, 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert v[0] == pytest.approx(-3.0103, abs=1e-3)
    assert v[1] == pytest.approx(0.0, abs=1e-3)


def test_a_sample_on_the_second_opens_that_second():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    wins = feed(w, tone(2 * FS))
    assert [(x.k, x.received) for x in wins] == [(1000, FS), (1001, FS)]


def test_an_anchor_mid_second_gives_a_short_first_window_then_full_ones():
    w = W.Windower(FS)
    w.anchor(0, 1000.25)                    # first sample at .25: 9000 left in 1000
    wins = feed(w, tone(9000 + FS + 100))
    assert [(x.k, x.received) for x in wins] == [(1000, 9000), (1001, FS)]
    _t, v = W.row(wins[0], 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert int(v[10]) & W.F_DROPPED


def test_boundaries_hold_with_a_fractional_anchor_far_from_epoch():
    # A real anchor: 1.8e9 s, a fraction that is not a whole sample.
    w = W.Windower(FS)
    a = 1797000000.123456789
    w.anchor(5, a)
    wins = feed(w, tone(5 * FS), pos=5, block=997)
    assert [x.k for x in wins] == [1797000000 + i for i in range(5)]
    assert all(x.received == FS for x in wins[1:])
    # Window k starts at the first sample whose label is >= k.
    for x in wins[1:]:
        first = w.first_pos(x.k)
        assert a + (first - 5) / FS >= x.k > a + (first - 6) / FS


def test_window_waits_for_its_last_sample():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    assert feed(w, tone(FS - 1)) == []
    assert [x.k for x in w.push(FS - 1, tone(1, start=FS - 1))] == [1000]


# ── dropped samples ──

def test_a_missing_block_is_counted_and_does_not_bias_the_rms():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    x = tone(FS)
    x[4800:5040] = 0                        # the stream's zero fill
    (win,) = feed(w, x, gaps=[(4800, 240)])
    assert win.received == FS - 240
    _t, v = W.row(win, 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert v[3] == FS - 240
    assert v[0] == pytest.approx(-6.0206, abs=1e-3)
    assert int(v[10]) & W.F_DROPPED


def test_a_gap_across_a_second_splits_between_the_windows():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    x = tone(2 * FS)
    x[FS - 100:FS + 140] = 0
    wins = w.push(0, x, [(FS - 100, 240)])
    assert [(k.k, k.received) for k in wins] == [(1000, FS - 100), (1001, FS - 140)]


def test_late_window_is_sent_with_flags_not_skipped():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    feed(w, tone(6000))                     # half of 1000, then silence
    assert w.expire(now_utc=1003.5, grace=3.0) == []
    late = w.expire(now_utc=1005.5, grace=3.0)
    assert [(x.k, x.received, x.late) for x in late] == [(1000, 6000, True), (1001, 0, True)]
    _t, v = W.row(late[1], 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert int(v[10]) & W.F_DROPPED and int(v[10]) & W.F_INVALID
    assert v[0] == W.DB_FLOOR and v[1] == W.DB_FLOOR
    # Samples for a window already sent are dropped and counted, never sent twice.
    assert w.push(6000, tone(FS), []) == []
    assert w.discarded == 6000 + 6000


def test_expire_does_nothing_before_the_first_anchor():
    w = W.Windower(FS)
    assert w.expire(now_utc=5000.0) == []


def test_a_restart_closes_the_open_window_flagged_even_if_it_lands_in_it():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    feed(w, tone(3000))
    closed = w.anchor(0, 1000.5)            # new epoch, positions from 0 again
    assert [(x.k, x.received, x.restart) for x in closed] == [(1000, 3000, True)]
    wins = feed(w, tone(6000 + FS))
    assert [(x.k, x.received, x.restart) for x in wins] == [(1001, FS, False)]
    assert w.discarded == 6000


def test_a_restart_that_steps_back_never_overfills_a_window():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    feed(w, tone(6000))
    closed = w.anchor(0, 1000.25)           # 0.25 s earlier than where the stream stood
    wins = closed + feed(w, tone(9000 + FS))
    assert all(x.received <= x.expected for x in wins)
    assert [(x.k, x.restart) for x in wins] == [(1000, True), (1001, False)]


def test_a_restart_that_jumps_ahead_closes_the_open_window_and_fills_between():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    feed(w, tone(3000))
    out = w.anchor(0, 1003.5)
    assert [(x.k, x.received, x.restart) for x in out] == [
        (1000, 3000, True), (1001, 0, True), (1002, 0, True)]
    # 1003 lost its first half to the restart: flagged too.
    assert [(x.k, x.received, x.restart) for x in feed(w, tone(FS // 2))] == [(1003, 6000, True)]


def test_a_restart_that_steps_back_drops_samples_of_windows_already_sent():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    feed(w, tone(FS))                       # 1000 sent
    w.anchor(0, 1000.5)
    wins = feed(w, tone(6000 + FS))
    assert [(x.k, x.restart) for x in wins] == [(1001, False)]
    assert w.discarded == 6000


# ── invalid data ──

def test_nan_samples_are_flagged_and_left_out():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    x = tone(FS)
    x[10] = np.nan
    x[20] = np.inf
    (win,) = feed(w, x)
    assert win.nonfinite == 2 and win.received == FS - 2
    _t, v = W.row(win, 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert int(v[10]) & W.F_INVALID
    assert v[0] == pytest.approx(-6.0206, abs=1e-3) and v[1] == pytest.approx(-6.0206, abs=1e-3)
    frames.encode_series("noise40", 1000.0, v)     # every value finite


def test_an_all_zero_window_is_invalid_at_the_floor():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, np.zeros(FS, np.complex64))
    _t, v = W.row(win, 0, W.FrontEnd(0, 0, 0, False), None, 1.0, False)
    assert v[0] == W.DB_FLOOR and int(v[10]) & W.F_INVALID
    assert not int(v[10]) & W.F_DROPPED


# ── overloads, front end, clock, calibration ──

@pytest.mark.parametrize("last,cur,want", [
    (100, 107, 7), (100, 100, 0),
    (100, 3, 3),            # radiod restarted: the counter began again
    (None, 5, None),        # no baseline: unknown, not zero
    (5, None, None),
])
def test_overload_delta(last, cur, want):
    assert W.overload_delta(last, cur) == want


def test_overload_flag_and_unknown_front_end():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, tone(FS))
    _t, v = W.row(win, 4, W.FrontEnd(10.0, 6.0, 0.0, False), None, 1.0, False)
    assert v[4] == 4 and int(v[10]) & W.F_OVERLOAD
    assert v[5:8] == [10.0, 6.0, 0.0]
    _t, v = W.row(win, None, None, None, 1.0, False)
    assert v[4] == -1 and v[5:8] == [0.0, 0.0, 0.0]
    assert int(v[10]) & W.F_NO_STATUS and not int(v[10]) & W.F_OVERLOAD


def test_a_gain_radiod_did_not_report_is_flagged_not_read_as_zero():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, tone(FS))
    _t, v = W.row(win, 0, W.FrontEnd(None, 6.0, 0.0, False), None, 1.0, False)
    assert v[5] == 0.0 and int(v[10]) & W.F_NO_STATUS


def test_agc_found_on_is_flagged():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, tone(FS))
    _t, v = W.row(win, 0, W.FrontEnd(0, 0, 0, True), None, 1.0, False)
    assert int(v[10]) & W.F_NO_STATUS


def test_clock_and_calibration_flags():
    w = W.Windower(FS)
    w.anchor(0, 1000.0)
    (win,) = feed(w, tone(FS))
    fe = W.FrontEnd(0, 0, 0, False)
    _t, v = W.row(win, 0, fe, None, None, False)
    assert v[8] == 0.0 and v[9] == 0.0
    assert int(v[10]) == W.F_NO_CLOCK_U | W.F_NO_DBM
    _t, v = W.row(win, 0, fe, -12.5, 0.75, True)
    assert v[8] == -12.5 and v[9] == pytest.approx(0.75)
    assert int(v[10]) == W.F_COASTING


@pytest.mark.parametrize("standard,want", [
    (None, (None, False)),
    ({"time_uncertainty_ns": 1500, "clock_state": "locked"}, (1.5, False)),
    ({"time_uncertainty_ns": 2_000_000, "clock_state": "holdover"}, (2000.0, True)),
    ({"time_uncertainty_ns": None, "clock_state": "free-run"}, (None, True)),
    ({"time_uncertainty_ns": float("nan"), "clock_state": "locked"}, (None, False)),
])
def test_clock_terms(standard, want):
    assert W.clock_terms(standard) == want


def test_row_layout_fits_one_series_frame():
    assert len(W.FIELDS) == 11 <= frames.MAX_VALUES
    assert W.FIELDS[0] == "rms_dbfs" and W.FIELDS[-1] == "flags"
