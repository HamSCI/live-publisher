"""The 40 m noise feed's window maths: one-second windows on the UTC second.

Pure: no sockets, no files, no clock.  noise_source.py feeds it samples and
the radiod and timing state it reads; this module cuts the windows and turns
each into one row.

Devin's definitions, on every received sample of the window, before any
normalisation:  RMS = sqrt(mean(|x|^2)),  peak = max(|x|).  Both go out in
dB relative to |x| = 1.0 at the channel output.  radiod has already divided
the front end's RF gain and attenuation out of the samples (scale_AD in its
radio.c), so a reader must not correct for them again, and 0 dB does not mark
the A/D converter's full scale.

How samples meet the clock.  The stream delivers samples numbered by their
position since it began (ka9q-python's batch_start_sample).  One anchor maps
a position to UTC: label(pos) = anchor_utc + (pos - anchor_pos) / fs.  Window
k holds every sample whose label lies in [k, k+1).  With fs a whole number of
samples a second, every window spans exactly fs positions.  A new anchor
comes only at a stream (re)start, and it closes the window then open.

What a row says about missing data, never a silent gap:
- A zero-filled gap (the stream's own fill for lost packets) is left out of
  samples_received.  Its zeros add nothing to the sum of |x|^2 or to the
  peak, so the RMS divides by the samples that did arrive.
- A window whose last sample never comes is sent anyway once its end is
  `grace` seconds past (expire), flagged.  Samples that arrive later for a
  window already sent are dropped and counted (`discarded`).
- Non-finite samples are left out of the statistics and flag the window
  invalid.
"""
import math
from dataclasses import dataclass, field

import numpy as np

FIELDS = (
    "rms_dbfs", "peak_dbfs", "samples_expected", "samples_received", "adc_overloads",
    "rf_gain_db", "rf_atten_db", "channel_gain_db", "dbm_offset_db",
    "time_uncertainty_us", "flags",
)

F_DROPPED = 1        # fewer samples than expected arrived
F_OVERLOAD = 2       # the A/D reached full scale during the window
F_NO_CLOCK_U = 4     # no clock uncertainty claimed for the label
F_NO_DBM = 8         # no dBm calibration: dbm_offset_db is 0 and means nothing
F_INVALID = 16       # no usable samples, a stream restart, or non-finite data
F_COASTING = 32      # the station clock coasts (holdover or free-run)
F_NO_STATUS = 64     # no fresh radiod status, or channel AGC found on:
                     # overload count and gains unconfirmed
F_GAIN_CHANGED = 128 # the front end's gain or attenuation differs from the
                     # last one known: it moved in this second or beside it

FLAG_NAMES = ((F_DROPPED, "dropped"), (F_OVERLOAD, "overload"), (F_NO_CLOCK_U, "no_clock_u"),
              (F_NO_DBM, "no_dbm"), (F_INVALID, "invalid"), (F_COASTING, "coasting"),
              (F_NO_STATUS, "no_status"), (F_GAIN_CHANGED, "gain_changed"))

DB_FLOOR = -200.0    # dBFS given for a power of zero (no -inf on the wire)
_EPS_SAMPLES = 1e-6  # a label within this many samples of a second counts as on it


def power_db(p):
    """10*log10 of a mean power (|x|^2), held at DB_FLOOR for zero or less."""
    if not p > 0.0:
        return DB_FLOOR
    return max(DB_FLOOR, 10.0 * math.log10(p))


def overload_delta(last, current):
    """A/D overranges between two readings of radiod's cumulative counter.

    radiod keeps a uint64 count, so it never wraps in practice; it starts
    again from 0 when radiod restarts, and then `current < last`: the best
    estimate is `current`, the count since the restart.  None (unknown, not
    zero) without both readings."""
    if last is None or current is None:
        return None
    d = int(current) - int(last)
    return int(current) if d < 0 else d


@dataclass
class Window:
    k: int                 # UTC second the window starts
    expected: int
    received: int = 0
    sumsq: float = 0.0     # sum of |x|^2 over finite received samples
    peak2: float = 0.0     # max |x|^2
    nonfinite: int = 0
    restart: bool = False  # a stream restart touched this window
    late: bool = False     # sent by expire(), before its last sample came
    _seen: int = field(default=0, repr=False)   # positions covered (filled or not)


@dataclass(frozen=True)
class FrontEnd:
    rf_gain_db: float
    rf_atten_db: float
    channel_gain_db: float
    agc_on: bool


class Windower:
    def __init__(self, fs):
        if int(fs) != fs or fs <= 0:
            raise ValueError("sample rate must be a whole number of samples a second")
        self.fs = int(fs)
        self._ai = None          # anchor: whole UTC second, fraction, position
        self._af = 0.0
        self._apos = 0
        self.next_k = None       # lowest window not yet sent
        self.open = None         # the window being filled
        self.discarded = 0       # samples for windows already sent
        self._restart_pending = False

    # ── the position <-> UTC map ──

    def first_pos(self, k):
        """Position of the first sample whose label is >= k."""
        x = ((k - self._ai) - self._af) * self.fs
        return self._apos + math.ceil(x - _EPS_SAMPLES)

    def label(self, pos):
        """UTC of stream position `pos` under the current anchor."""
        return self._ai + self._af + (pos - self._apos) / self.fs

    def k_of(self, pos):
        k = self._ai + math.floor(self._af + (pos - self._apos) / self.fs)
        while self.first_pos(k) > pos:
            k -= 1
        while self.first_pos(k + 1) <= pos:
            k += 1
        return k

    def anchor(self, pos, utc):
        """Pin stream position `pos` to `utc`.  The first call starts the
        windows; a later one is a stream restart.  Returns the windows the
        restart closes (the open one, and any it skips), all flagged."""
        first = self._ai is None
        self._ai = math.floor(utc)
        self._af = utc - self._ai
        self._apos = int(pos)
        k = self.k_of(pos)
        if first:
            self.next_k = k
            return []
        # The open window lost its tail to the restart: it goes out now,
        # flagged, whatever the new anchor says.  Samples the new anchor puts
        # in a window already sent are dropped (push), so no window ever
        # holds more than it should.  Windows the restart skipped go out
        # empty, and the window the new stream lands in part-way is flagged.
        out = []
        if self.open is not None:
            self.open.restart = True
            out.append(self._close())
        while self.next_k < k:
            out.append(self._empty(self.next_k, restart=True))
        self._restart_pending = k >= self.next_k and self.first_pos(k) < pos
        return out

    # ── samples in, windows out ──

    def push(self, pos, x, gaps=()):
        """Take one delivery: samples `x` (complex) starting at stream
        position `pos`; `gaps` lists (position, length) of zero-filled runs.
        Returns the windows this delivery completes."""
        out = []
        n = len(x)
        if self._ai is None or n == 0:
            return out
        p = np.square(x.real, dtype=np.float64) + np.square(x.imag, dtype=np.float64)
        bad = None
        if not math.isfinite(float(p.sum())):
            bad = ~np.isfinite(p)
            p = np.where(bad, 0.0, p)
        end = pos + n
        s = pos
        while s < end:
            k = self.k_of(s)
            e = min(end, self.first_pos(k + 1))
            if k < self.next_k:
                self.discarded += e - s
                s = e
                continue
            if self.open is not None and self.open.k != k:
                out.append(self._close())
            while self.next_k < k:
                out.append(self._empty(self.next_k, restart=self._take_restart()))
            if self.open is None:
                self.open = Window(k, self.fs, restart=self._take_restart())
            elif self._restart_pending:
                self.open.restart = self._take_restart()
            w = self.open
            seg = p[s - pos:e - pos]
            filled = sum(max(0, min(e, g0 + gl) - max(s, g0)) for g0, gl in gaps)
            nb = int(bad[s - pos:e - pos].sum()) if bad is not None else 0
            w.received += (e - s) - filled - nb
            w.nonfinite += nb
            w.sumsq += float(seg.sum())
            if len(seg):
                w.peak2 = max(w.peak2, float(seg.max()))
            w._seen += e - s
            if e == self.first_pos(k + 1):
                out.append(self._close())
            s = e
        return out

    def expire(self, now_utc, grace=3.0):
        """Send every window whose end lies `grace` s or more before
        `now_utc`, complete or not.  Never before the first anchor."""
        out = []
        if self.next_k is None:
            return out
        while self.next_k + 1 + grace <= now_utc:
            if self.open is not None and self.open.k == self.next_k:
                w = self._close()
            else:
                w = self._empty(self.next_k, restart=False)
            w.late = True
            out.append(w)
        return out

    def _take_restart(self):
        r, self._restart_pending = self._restart_pending, False
        return r

    def _close(self):
        w, self.open = self.open, None
        self.next_k = w.k + 1
        return w

    def _empty(self, k, restart):
        self.next_k = k + 1
        return Window(k, self.fs, restart=restart)


def clock_terms(standard):
    """(U in µs or None, coasting) from hf-timestd's standard timing fields."""
    if not standard:
        return None, False
    u = standard.get("time_uncertainty_ns")
    try:
        u = float(u) / 1000.0 if u is not None else None
    except (TypeError, ValueError):
        u = None
    if u is not None and not (math.isfinite(u) and u >= 0.0):
        u = None
    return u, standard.get("clock_state") in ("holdover", "free-run")


def gain_known(fe):
    """(RF gain, attenuation) when the front end reported both, else None."""
    if fe is None or None in (fe.rf_gain_db, fe.rf_atten_db):
        return None
    g = (float(fe.rf_gain_db), float(fe.rf_atten_db))
    return g if all(map(math.isfinite, g)) else None


def row(win, overloads, fe, dbm_offset, u_us, coasting, gain_changed=False):
    """One window -> (t, values) in FIELDS order.  Every value is finite.

    overloads  A/D overranges in the window, None when unknown
    fe         FrontEnd from radiod's status, None when none is fresh
    dbm_offset dB to add to dBFS for dBm at the antenna, None when uncalibrated
    u_us       expanded clock uncertainty U (k = 2) of the label, µs, or None
    coasting   the clock runs in holdover or free-run
    gain_changed  the front end's gain or attenuation moved since the last known
    """
    flags = 0
    if win.received + win.nonfinite < win.expected:
        flags |= F_DROPPED
    usable = win.received > 0 and win.sumsq > 0.0
    if not usable or win.nonfinite or win.restart:
        flags |= F_INVALID
    if usable:
        rms = power_db(win.sumsq / win.received)
        peak = power_db(win.peak2)
    else:
        rms = peak = DB_FLOOR
    if (overloads is None or fe is None or fe.agc_on
            or None in (fe.rf_gain_db, fe.rf_atten_db, fe.channel_gain_db)):
        flags |= F_NO_STATUS
    if overloads:
        flags |= F_OVERLOAD
    if dbm_offset is None:
        flags |= F_NO_DBM
    if u_us is None:
        flags |= F_NO_CLOCK_U
    if coasting:
        flags |= F_COASTING
    if gain_changed:
        flags |= F_GAIN_CHANGED
    gains = [0.0, 0.0, 0.0] if fe is None else [
        _finite(fe.rf_gain_db), _finite(fe.rf_atten_db), _finite(fe.channel_gain_db)]
    values = [rms, peak, float(win.expected), float(win.received),
              float(-1 if overloads is None else overloads)] + gains + [
              _finite(dbm_offset), _finite(u_us), float(flags)]
    return float(win.k), values


def _finite(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0
