# live-publisher

Sends a sigmond station's live, public data out to a relay that browsers read.
The station opens the link, and nothing on the station listens.  No viewer
reaches radiod or any other part of the station.  It runs as a sigmond client.

- Design: [docs/DESIGN.md](docs/DESIGN.md)
- Policy it follows: sigmond's
  [public data policy](https://github.com/HamSCI/sigmond/blob/main/docs/public-data-policy.md)

## What it sends

One feed so far: `mag`, the magnetometer's reading once a second (x, y, z in nT
and the sensor's temperature).  mag-recorder offers each reading on a local
socket, `/run/live-publisher/feeds.sock`, and live-publisher passes it on.
gmag-webui's public build draws it in a browser.

A second feed, `noise40`, starts off and stays off until the operator turns
it on: one-second RMS and peak noise on its own radiod channel at 7.040 MHz,
for lightning studies.  `live-noise.service` (user `livenoise`) produces it;
`live-publisher noise --dry-run` prints its rows instead of sending them.
Schema and how to read it from the relay: [docs/feeds/noise40.md](docs/feeds/noise40.md).

The station tells the relay three things about itself: its name (the sigmond
designator), its grid square cut to six characters, and which feeds it sends.
Its latitude and longitude never leave it.

## Who turns it on

The magnetometer feed runs by default on a station with a magnetometer
attached (`/dev/ttyMAG0`), and stays off on a station without one.  The
operator turns it off with one command, and that choice holds through every
update and align:

```
smd config live-publisher mag --off        # or, without sigmond:
live-publisher feed mag --off
live-publisher feed mag --default          # back to "on where a magnetometer is attached"
```

The switch lives in `/etc/live-publisher/live-publisher.toml` as
`[feeds.mag] enabled = false`.  Installs copy the example file only when no file
exists, so they never touch it.  The running service reads the file every 30 s:
turning the last feed off closes the link within 30 s, and while no feed runs
the station opens no link at all.  Feeds added later (Doppler strips,
waterfalls) start off.

## Commands

| Command | Does |
|---|---|
| `live-publisher run` | the service; systemd runs it as `live-publisher.service` |
| `live-publisher status` | each feed, on or off and why; the link; rows sent and dropped |
| `live-publisher feed mag --on/--off/--default` | the operator's switch (also `noise40`) |
| `live-publisher noise [--dry-run] [--radiod ADDR]` | the noise40 producer; `--dry-run` prints JSON lines and sends nothing |
| `live-publisher inventory --json`, `validate --json` | what sigmond reads (client contract §3) |
| `live-publisher signer-line` | this station's line for the relay's `allowed_signers` |
| `live-publisher allowed-signers DIR` | the relay's whole `allowed_signers`, from `<station>.pub` files |

## Registering a station with the relay

The relay checks each sign-in against `/etc/live-relay/allowed_signers`, where
one line names a station and its public key.  The key already exists: the
station's upload key, `/etc/hs-uploader/keys/id_ed25519_host`, which sigmond
makes at install.  So registration needs no new key, only one new line at the
relay:

1. On the station: `live-publisher signer-line` prints the line, for example
   `AC0G-B4 namespaces="live-stream" ssh-ed25519 AAAA...`.  The namespace limits
   the line to live sign-ins.
2. For the whole fleet at once: `smd fleet pubkeys` already harvests each
   station's public key as `<station>.pub` for the heartbeat drop.
   `live-publisher allowed-signers <that directory>` turns them into a complete
   `allowed_signers` file.
3. The relay's operator installs that file on the relay host.  The relay reads
   it at each sign-in, so it needs no restart.

Until a station has its line, the relay refuses it, and live-publisher keeps
retrying with waits that grow to a minute.

## Tests

```
uv run pytest -q
```

The noise feed's tests need ka9q-python and hamsci-dsp, which `uv sync` takes
from the sibling checkouts.  They also need `node` and a gmag-webui checkout beside this one (branch
`public-build`) to run that page's own decoder on our rows, and the mag-recorder
checkout to check its frames; each skips when its piece is missing.

## The prototype

[prototype/](prototype/) holds the code that first ran on AC0G-S, with Doppler
strips and band waterfalls, and the relay that runs on wd30.  The relay code
stays there until it moves to the server repository.
