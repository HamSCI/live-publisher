"""The relay's side of station identity: allowed_signers lines.

The relay (prototype/live_relay.py) checks each sign-in with

    ssh-keygen -Y verify -f /etc/live-relay/allowed_signers -I <station> -n live-stream

so each station needs one line there, naming it and its public key.  The key is
the one the station already holds for its uploads,
/etc/hs-uploader/keys/id_ed25519_host; sigmond makes it at install
(sigmond.psws.ensure_station_key) and `smd fleet pubkeys` already harvests its
public half, as `<station>.pub`, for the heartbeat drop.

`namespaces="live-stream"` limits each line to this one purpose: the relay
accepts the key for live sign-ins and for nothing else.
"""
import re
from pathlib import Path

from .config import NAME_RE

SIG_NAMESPACE = "live-stream"
PUBKEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp\d+|ssh-rsa) [A-Za-z0-9+/=]+")


def signer_line(station, pubkey):
    """One allowed_signers line: `<station> namespaces="live-stream" <type> <key>`.
    The key's comment (user@host) is dropped."""
    if not NAME_RE.match(station or ""):
        raise ValueError("bad station name %r" % station)
    m = PUBKEY_RE.match((pubkey or "").strip())
    if not m:
        raise ValueError("%s: not an OpenSSH public key" % station)
    return '%s namespaces="%s" %s' % (station, SIG_NAMESPACE, m.group(0))


def allowed_signers(keydir):
    """The whole allowed_signers file from a directory of `<station>.pub` files,
    sorted by station.  Regenerated whole, never appended to: a station whose
    file is gone loses its line."""
    lines = []
    for p in sorted(Path(keydir).glob("*.pub")):
        lines.append(signer_line(p.stem, p.read_text()))
    return "".join(ln + "\n" for ln in lines)
