# The noise40 feed: one-second 40 m noise

Draft, 2026-12-14.  This page describes what a station sends on the `noise40`
feed and how to read it from the relay.  It covers a test build; the fields
below may still change before the feed runs in service.

## What the station measures

The station's receiver, an SDR running ka9q-radio's `radiod`, opens one
channel for this feed alone and keeps it to itself:

| Property | Value |
|---|---|
| Centre frequency | 7.0400 MHz |
| Output | complex baseband (I and Q), 32-bit float |
| Sample rate | 12,000 complex samples a second |
| Passband | -5 kHz to +5 kHz around the centre, so 7.035 to 7.045 MHz (radiod's own `iq` filter) |
| Channel gain | 0 dB, fixed |
| Automatic gain control | off for this channel |

The receiver's front end sets an RF gain and an attenuator for all channels at
once.  Each row reports both as they stood when the row went out, so you can
tell whether they moved.

The station cuts the channel's samples into windows of one second.  Window `t`
holds every sample whose time falls in the second that begins at `t` (UTC, in
seconds since 1970) and ends before `t + 1`.  Windows never overlap and leave no
gap between them.  A full window holds 12,000 samples.

For each window the station computes, over every sample that arrived and
before any normalisation:

- RMS = sqrt(mean(|x|²)), where |x|² = I² + Q²;
- peak = max(|x|).

## One row

Each window becomes one row of eleven 32-bit floats, in this order:

| # | Field | Unit and reference |
|---|---|---|
| 0 | `rms_dbfs` | dB relative to full scale: 20·log10(RMS).  Full scale means \|x\| = 1.0 at the channel output. |
| 1 | `peak_dbfs` | dB relative to full scale: 20·log10(peak). |
| 2 | `samples_expected` | samples a full window holds: 12000. |
| 3 | `samples_received` | samples that arrived and carried finite values. |
| 4 | `adc_overloads` | samples at which the receiver's A/D converter reached full scale since the row before; -1 when unknown. |
| 5 | `rf_gain_db` | dB, the front end's RF gain. |
| 6 | `rf_atten_db` | dB, the front end's attenuator. |
| 7 | `channel_gain_db` | dB, this channel's gain (fixed at 0). |
| 8 | `dbm_offset_db` | dB to add to a dBFS value for dBm at the antenna.  Always 0 in this build, with flag 8. |
| 9 | `time_uncertainty_us` | µs, the expanded uncertainty U of the window's start time at coverage factor k = 2; 0 with flag 4 when the station claims none. |
| 10 | `flags` | a bit field, below. |

The row's time `t` names the window's start.

Several points deserve a careful reading:

- The channel delivers floats, so nothing clips at 0 dBFS.  A strong signal can
  read above 0 dBFS.  The A/D converter ahead of the channel does clip; field 4
  counts that.
- `adc_overloads` counts full-scale samples at the A/D converter, which sees the
  whole HF spectrum, not just this 10 kHz.  A strong signal on another band can
  raise it.  The station reads the counter about once a second, so an overload
  may land in the row next to the second in which it happened.
- The RMS divides by `samples_received`, not by 12000.  A window with missing
  samples still gives an unbiased RMS of the samples it holds, and flag 1 says
  that samples went missing.
- dBm: no row claims a calibrated level yet.  The station's existing noise
  calibration belongs to a different channel, with its own bandwidth and gain,
  and does not carry over.  Until someone measures this channel against a known
  source, treat dBFS as a relative level, comparable within one station while
  fields 5, 6 and 7 hold still.

## Flags

| Bit | Value | Meaning |
|---|---|---|
| 0 | 1 | Samples dropped: fewer than 12000 arrived. |
| 1 | 2 | A/D overload: field 4 holds more than 0. |
| 2 | 4 | No clock uncertainty claimed: field 9 holds 0 and means nothing. |
| 3 | 8 | No dBm calibration: field 8 holds 0 and means nothing. |
| 4 | 16 | Window invalid: no usable samples, a restart of the stream inside or just before the window, or samples that were not finite numbers. |
| 5 | 32 | The station's clock coasts: it has lost its time source and runs on in holdover or free-run, so its error grows with time. |
| 6 | 64 | Receiver state unconfirmed: the station had no new status from the receiver for this row (field 4 then reads -1), the receiver left a gain unreported (that field reads 0), or the station found automatic gain control switched on. |

Every window produces a row, even one with no samples at all.  When a window's
last sample has not arrived three seconds after the window ends, the station
sends the row anyway with flag 1 (and flag 16 if nothing arrived).  So a stalled
stream shows up as a run of flagged rows, never as a silent gap.  When a stalled
stream recovers, rows may arrive in a burst.  Within one station, `t` only ever
increases.

With no samples, or only zeros, the RMS and peak fields read -200 dBFS, a
stand-in for "no power", and flag 16 marks the row invalid.

## Timing

The receiver counts its samples on its own sample clock.  At the start of each
stream the station pins one sample to UTC, using the receiver's own time stamp
and the correction from the station's timing service.  Every later sample takes
its time from that one by counting: sample n lies n / 12000 s later.  A restart
of the stream (the receiver restarting, a long network outage) pins a new
sample.  The window open at the restart goes out at once with flag 16, and so
does the window the new stream starts in part-way through.

`time_uncertainty_us` gives U, an expanded uncertainty at coverage factor
k = 2, in the sense of the GUM (the ISO Guide to the Expression of Uncertainty
in Measurement).  Read it as: the true UTC of the window's start lies within
±U of `t`, with about 95 % confidence.  The station's timing service computes
U from the source the clock follows (GNSS, a broadcast time signal, NTP), so it
can range from a fraction of a microsecond to tens of milliseconds.  The station
claims U only when its timing service's correction went into the time stamps,
and only while that service still reports; otherwise flag 4 says it claims
nothing.  The time stamps keep the correction they started with until the next
stream start, so if the service's correction has moved since, the station adds
the size of that move to U.

One gap we know of: U describes the clock, not the delay through the receiver's
filters.  Nobody has yet measured how long a lightning impulse at the antenna
takes to reach this channel's output.  Until someone does, expect a fixed
offset of unknown size, perhaps a few milliseconds, between `t` and the true
arrival time, the same for every row.

## Reading the feed from the relay

Stations send their rows to a relay, which keeps the last ten minutes of each
stream in memory and passes rows on to anyone connected.  It keeps no archive.

1. Open a websocket to the relay's viewer address, naming the station:

   `wss://<relay>/live/?station=<STATION>`

2. The relay first sends one text message, a JSON object:

   ```json
   {"type": "hello", "stations": {"<STATION>": {"live": true, "last": 1797000000.0,
     "grid": "<GRID>", "feeds": ["mag", "noise40"], "streams": ["mag", "noise40"]}}}
   ```

   `live` says whether the station sent anything in the last two minutes; `feeds`
   lists what it offers now.

3. Then come binary messages, one row each: first the station's last ten
   minutes, oldest first, then each new row as it arrives.  The relay sends
   every stream of the station, so keep the rows whose stream name reads
   `noise40` and skip the rest.

4. To watch a different station on the same connection, send the text
   message `{"station": "<OTHER>"}`.  The relay answers with a fresh hello and
   that station's ten minutes.

The relay drops a viewer that falls more than about 2000 rows behind.

### Frame layout

Each binary message holds one row, little-endian:

| Offset | Size | Type | Field |
|---|---|---|---|
| 0 | 2 | bytes | magic, `LS` |
| 2 | 1 | uint8 | version, 1 |
| 3 | 1 | uint8 | kind; 2 for a series row such as `noise40` |
| 4 | 8 | float64 | `t`, UTC seconds of the window's start |
| 12 | 8 | float64 | unused for a series (0) |
| 20 | 4 | float32 | unused for a series (1) |
| 24 | 4 | float32 | unused for a series (0) |
| 28 | 4 | float32 | unused for a series (1) |
| 32 | 1 | uint8 | `nlen`, length of the stream name |
| 33 | 2 | uint16 | `nbytes`, length of the values in bytes (44 for noise40) |
| 35 | nlen | ASCII | stream name, `noise40` |
| 35 + nlen | nbytes | float32 × nbytes/4 | the values, in the order of the table above |

In Python:

```python
import asyncio, json, struct
import websockets   # pip install websockets

FIELDS = ("rms_dbfs", "peak_dbfs", "samples_expected", "samples_received",
          "adc_overloads", "rf_gain_db", "rf_atten_db", "channel_gain_db",
          "dbm_offset_db", "time_uncertainty_us", "flags")
HEAD = struct.Struct("<2sBBddfffBH")          # 35 bytes

def decode(buf):
    magic, ver, kind, t, _f0, _df, _db0, _step, nlen, nbytes = HEAD.unpack_from(buf)
    if magic != b"LS" or ver != 1 or kind != 2:
        return None
    name = buf[HEAD.size:HEAD.size + nlen].decode("ascii")
    values = struct.unpack_from("<%df" % (nbytes // 4), buf, HEAD.size + nlen)
    return name, t, dict(zip(FIELDS, values))

async def main(url):
    async with websockets.connect(url, max_size=2**16) as ws:
        async for msg in ws:
            if isinstance(msg, str):
                print("hello:", json.loads(msg))
                continue
            row = decode(msg)
            if row and row[0] == "noise40":
                _name, t, v = row
                print(t, v["rms_dbfs"], v["peak_dbfs"], int(v["flags"]))

asyncio.run(main("wss://<relay>/live/?station=<STATION>"))
```
