"""The 40 m noise source: its own radiod channel, cut into one-second rows.

One IQ channel through ka9q-python (ManagedStream over ensure_channel; the
library allocates the SSRC and heals the stream through a radiod restart):
7.040 MHz, 12 kS/s, the `iq` preset's filter (-5 kHz to +5 kHz), F32, channel
gain 0 dB fixed, per-channel AGC off.

Each delivery goes to noise_window.Windower.  At each stream start (the first
delivery of an epoch) the source pins one RTP sample to UTC through
hamsci_dsp.timing.acquire_anchor_utc, the helper every sigmond recorder uses:
radiod's GPS_TIME/RTP_TIMESNAP pair plus hf-timestd's authority offset.

Twice a second (poll) it asks radiod for the channel's status: the front
end's A/D overrange counter, RF gain and attenuation, the channel's gain and
AGC state, and the channel's GPS_TIME/RTP_TIMESNAP pair, which it hands to the
ChannelInfo so a later anchor never rests on a stale pair.  Each row carries
the overrange counter's change since the reading the row before used.  A row
that finds no new reading since then, or one older than STATUS_FRESH_S, reads
the count as unknown (-1, flag 64).  The first row whose reading shows a new
RF gain or attenuation carries flag 128.  The reading comes up to about half
a second before the row goes out, so the step itself may lie in that row's
second or in one beside it.

Late windows go out on the stream's own clock: the label of the newest
sample delivered, plus the monotonic time since.  The host clock decides
only whether an anchor looks stale (hamsci-dsp's guard).

The clock terms come from hf-timestd's authority snapshot.  U is claimed only
when the anchor rests on radiod's RTP time and applied the authority's
offset (CLIENT-CONTRACT §18.5: reading a snapshot is not applying it), and
only while a current snapshot exists.  It then reads
U = max(U at the anchor, U now) + |offset now - offset at the anchor|:
the labels keep the anchor's offset, so any move of the authority's offset
since then adds to their uncertainty.  The clock state (flag 32) comes from
the current snapshot.

dBm: no row claims it yet (flag 8).  wspr-recorder's noise calibration is a
per-band constant for its own audio channel, gain and bandwidth, not a dBm
offset for this channel, and radiod's RF_LEVEL_CAL is not measured at any
station this feed will run on.
"""
import logging
import threading
import time

from . import noise_window as W
from .feeds import NOISE40_HZ

log = logging.getLogger("live-noise")

FREQUENCY_HZ = float(NOISE40_HZ)
SAMPLE_RATE = 12000
CHANNEL_GAIN_DB = 0.0
PRESET = "iq"                 # radiod's iq preset: 12 kS/s, -5 kHz .. +5 kHz
LOW_EDGE_HZ, HIGH_EDGE_HZ = -5000.0, 5000.0
ENCODING_F32 = 4              # ka9q.Encoding.F32LE
CLIENT_ID = "live-noise"      # ka9q-python derives this client's multicast group from it
# A dry run takes a group of its own, hence its own channel and SSRC: removing
# its channel at exit must never take the service's.
CLIENT_ID_DRY = "live-noise-dryrun"
SAMPLES_PER_PACKET = 240      # 20 ms at 12 kS/s
STATUS_FRESH_S = 3.0
ANCHOR_STALE_S = 30.0         # an anchor further than this from the host clock waits
AUTHORITY_CACHE_S = 5.0
_RTP_MASK = 0xFFFFFFFF


class NoiseSource:
    def __init__(self, status_address, emit, *, frequency_hz=FREQUENCY_HZ,
                 sample_rate=SAMPLE_RATE, gain_db=CHANNEL_GAIN_DB, grace=3.0,
                 control=None, poll_control=None, stream_factory=None,
                 authority_reader=None, rtp_to_utc=None, now=time.time,
                 mono=time.monotonic, client_id=CLIENT_ID):
        self.status_address = status_address
        self.emit = emit
        self.frequency_hz = float(frequency_hz)
        self.fs = int(sample_rate)
        self.gain_db = float(gain_db)
        self.grace = grace
        self.now = now
        self.mono = mono
        self.client_id = client_id
        self._control = control
        self._poll_control = poll_control
        self._stream_factory = stream_factory
        self.reader = authority_reader
        self._rtp_to_utc = rtp_to_utc
        self.windower = W.Windower(self.fs)
        self.stream = None
        self.channel = None
        self.lock = threading.Lock()
        self.anchor = None            # hamsci_dsp AnchorUTC of the current epoch
        self._epoch = None
        self._need_anchor = True
        self._status = None           # (mono time, FrontEnd, ad_over, reading number)
        self._readings = 0
        self._ad_base = None          # ad_over at the row before
        self._ad_seen = None          # reading number the row before used
        self._gain = None             # (RF gain, attenuation) last known
        self._stream_clock = None     # (label of the newest sample's end, mono time then)
        self._auth = (None, None)     # (time read, snapshot)
        self.rows = self.errors = self.anchors = 0

    # ── lifecycle ──

    def start(self):
        if self._control is None:
            from ka9q import RadiodControl
            self._control = RadiodControl(self.status_address, client_id=self.client_id)
        if self._poll_control is None:
            from ka9q import RadiodControl
            self._poll_control = RadiodControl(self.status_address, client_id=self.client_id)
        if self._stream_factory is None:
            from ka9q import ManagedStream
            self._stream_factory = ManagedStream
        if self._rtp_to_utc is None:
            from ka9q import rtp_to_utc
            self._rtp_to_utc = rtp_to_utc
        if self.reader is None:
            from hamsci_dsp.timing import AuthorityReader
            self.reader = AuthorityReader()
        self.stream = self._stream_factory(
            control=self._control, frequency_hz=self.frequency_hz, preset=PRESET,
            sample_rate=self.fs, agc_enable=0, gain=self.gain_db, encoding=ENCODING_F32,
            on_samples=self.on_samples, samples_per_packet=SAMPLES_PER_PACKET)
        self.channel = self.stream.start()
        log.info("noise channel up: %.4f MHz, %d S/s, ssrc %s", self.frequency_hz / 1e6,
                 self.fs, getattr(self.channel, "ssrc", "?"))
        return self.channel

    def close(self):
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception as e:      # noqa: BLE001 -- best effort on the way out
                log.warning("stream stop: %s", e)
        ch = getattr(self.stream, "channel", None) or self.channel
        if ch is not None and self._control is not None:
            try:
                self._control.remove_channel(ch.ssrc)
            except Exception as e:      # noqa: BLE001
                log.warning("remove channel: %s", e)

    def run(self, stop, tick_s=0.5):
        self.start()
        try:
            while not stop.is_set():
                self.tick()
                stop.wait(tick_s)
        finally:
            self.close()

    # ── once a second ──

    def poll(self):
        """Read the channel's radiod status; keep the reading or drop it."""
        ch = getattr(self.stream, "channel", None) or self.channel
        if ch is None:
            return
        try:
            st = self._poll_control.poll_status(ch.ssrc, timeout=1.0)
            fe = st.frontend
            front = W.FrontEnd(fe.rf_gain, fe.rf_atten, st.gain, bool(st.agc_enable))
            ad_over = fe.ad_over
        except Exception as e:          # noqa: BLE001 -- a missed poll costs flag 64
            log.debug("status poll: %s", e)
            return
        g, r = getattr(st, "gps_time", None), getattr(st, "rtp_timesnap", None)
        if g is not None and r is not None and hasattr(ch, "update_anchor"):
            ch.update_anchor(g, r)
        with self.lock:
            self._readings += 1
            self._status = (self.mono(), front, ad_over, self._readings)

    def tick(self):
        self.poll()
        with self.lock:
            if self._stream_clock is None:
                return
            label, at = self._stream_clock
            self._send(self.windower.expire(label + (self.mono() - at), self.grace))

    # ── the stream's callback (its thread) ──

    def on_samples(self, samples, quality):
        try:
            with self.lock:
                if quality.epoch_start or quality.epoch != self._epoch:
                    self._epoch = quality.epoch
                    self._need_anchor = True
                if self._need_anchor and not self._pin(quality, len(samples)):
                    return
                gaps = [(g.position_samples, g.duration_samples)
                        for g in quality.batch_gaps if g.duration_samples > 0]
                pos = quality.batch_start_sample
                self._send(self.windower.push(pos, samples, gaps))
                self._stream_clock = (self.windower.label(pos + len(samples)), self.mono())
        except Exception as e:          # noqa: BLE001 -- never kill the stream thread
            self.errors += 1
            log.warning("noise window: %s", e, exc_info=self.errors < 5)

    def _pin(self, q, n):
        from hamsci_dsp.timing import acquire_anchor_utc
        rtp = getattr(q, "delivered_rtp_start", None)
        if rtp is None:
            rtp = (q.first_rtp_timestamp + q.batch_start_sample) & _RTP_MASK
        ch = getattr(self.stream, "channel", None) or self.channel
        a = acquire_anchor_utc(rtp, ch, self._rtp_to_utc, authority_reader=self.reader,
                               sample_rate=self.fs, now_fn=self.now, samples_behind=n,
                               max_stale_seconds=ANCHOR_STALE_S)
        if a is None:
            return False
        self.anchor = a
        self.anchors += 1
        self._need_anchor = False
        log.info("anchor %d: sample %d = %.6f UTC (%s)", self.anchors, q.batch_start_sample,
                 a.utc, a.source)
        self._send(self.windower.anchor(q.batch_start_sample, a.utc))
        self._stream_clock = (a.utc, self.mono())
        st = self._fresh_status()
        self._ad_base, self._ad_seen = (st[2], None) if st else (None, None)
        return True

    # ── rows ──

    def _fresh_status(self):
        st = self._status
        if st is None or self.mono() - st[0] > STATUS_FRESH_S:
            return None
        return st

    def _snapshot(self):
        t, snap = self._auth
        now = self.mono()
        if t is None or now - t > AUTHORITY_CACHE_S:
            try:
                snap = self.reader.read() if self.reader is not None else None
            except Exception:           # noqa: BLE001
                snap = None
            self._auth = (now, snap)
        return snap

    def _clock(self):
        """(U in µs or None, coasting) for rows labelled by the current anchor."""
        now = self._snapshot()
        u_now, coasting = W.clock_terms(_standard_of(now))
        a = self.anchor
        if (a is None or not a.rtp_referenced or a.offset_ns is None or a.snapshot is None
                or now is None or not now.offset_usable):
            return None, coasting
        u_then, _ = W.clock_terms(_standard_of(a.snapshot))
        if u_then is None or u_now is None:
            return None, coasting
        moved_us = abs(int(now.rtp_to_utc_offset_ns) - int(a.offset_ns)) / 1000.0
        return max(u_then, u_now) + moved_us, coasting

    def _send(self, wins):
        if not wins:
            return
        u_us, coasting = self._clock()
        for w in wins:
            st = self._fresh_status()
            if st is None or st[3] == self._ad_seen:
                # no reading, a stale one, or the one the row before used
                fe = st[1] if st is not None else None
                overloads = None
                if st is None:
                    self._ad_base = None
            else:
                fe = st[1]
                overloads = W.overload_delta(self._ad_base, st[2])
                self._ad_base, self._ad_seen = st[2], st[3]
            gain = W.gain_known(fe)
            changed = None not in (gain, self._gain) and gain != self._gain
            if gain is not None:
                self._gain = gain
            t, values = W.row(w, overloads, fe, None, u_us, coasting, changed)
            self.rows += 1
            try:
                self.emit(t, values)
            except Exception as e:      # noqa: BLE001
                self.errors += 1
                log.warning("emit: %s", e)


def _standard_of(snap):
    """The standard timing fields of a snapshot: its own, or derived by
    hamsci-dsp's standard_timing for a producer older than them."""
    if snap is None:
        return None
    if snap.standard:
        return snap.standard
    from hamsci_dsp.timing import standard_timing
    return standard_timing(t_level=snap.t_level_active, a_level=snap.a_level,
                           a_level_provenance=None, sigma_ns=snap.sigma_ns)
