"""Contract verbs, the operator's switch, the relay's signer lines, and the
service opening and closing its link as feeds go on and off."""
import json
import subprocess
import threading

import pytest

from live_publisher import cli, registration
from live_publisher import config as C
from live_publisher.service import Publisher

PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBk2c3RhdGlvbmtleWZvcnRlc3RzMTIzNDU2Nzg5MA hs-uploader@b4"


@pytest.fixture
def files(tmp_path):
    sp = tmp_path / "site-profile.toml"
    sp.write_text('[station]\ngrid_square = "EM38ww"\nlatitude = 38.9\ndesignator = "AC0G-B4"\n')
    return ["--config", str(tmp_path / "lp.toml"), "--site-profile", str(sp)]


def run(capsys, argv):
    rc = cli.main(argv)
    return rc, capsys.readouterr()


def test_inventory_is_clean_json_on_stdout(capsys, files):
    rc, out = run(capsys, files + ["inventory", "--json"])
    assert rc == 0
    inv = json.loads(out.out)
    assert inv["client"] == "live-publisher" and inv["contract_version"] == "0.8"
    inst = inv["instances"][0]
    assert inst["instance"] == "default" and inst["data_path"]["kind"] == "other"
    assert inst["live"]["station"] == "AC0G-B4" and inst["live"]["grid"] == "EM38ww"
    assert set(inst["live"]["feeds"]) == {"mag", "noise40"}
    assert inst["live"]["feeds"]["noise40"]["enabled"] is False
    assert (inst["ka9q_channels"], inst["frequencies_hz"]) == (0, [])
    assert "38.9" not in out.out


def test_inventory_counts_the_noise_channel_when_noise40_is_on(capsys, files, tmp_path):
    (tmp_path / "lp.toml").write_text("[feeds.noise40]\nenabled = true\n")
    rc, out = run(capsys, files + ["inventory", "--json"])
    inst = json.loads(out.out)["instances"][0]
    assert (inst["ka9q_channels"], inst["frequencies_hz"]) == (1, [7040000])


def test_validate_json_shape(capsys, files):
    rc, out = run(capsys, files + ["validate", "--json"])
    v = json.loads(out.out)
    assert set(v) == {"ok", "issues"} and isinstance(v["ok"], bool)


def test_validate_fails_when_a_feed_is_on_without_the_key(capsys, files, tmp_path):
    (tmp_path / "lp.toml").write_text('[relay]\nkey = "%s"\n[feeds.mag]\nenabled = true\n'
                                      % (tmp_path / "nokey"))
    rc, out = run(capsys, files + ["validate", "--json"])
    v = json.loads(out.out)
    assert rc == 1 and not v["ok"] and "station key" in v["issues"][-1]["message"]


def test_feed_off_then_default(capsys, files, tmp_path):
    rc, out = run(capsys, files + ["feed", "mag", "--off"])
    assert rc == 0 and "mag: off (operator: off)" in out.out
    assert "enabled = false" in (tmp_path / "lp.toml").read_text()
    rc, out = run(capsys, files + ["feed", "mag", "--default"])
    assert "default:" in out.out
    assert "enabled" not in (tmp_path / "lp.toml").read_text().split("[feeds.mag]")[1]


def test_signer_line_drops_the_comment_and_limits_the_namespace():
    line = registration.signer_line("AC0G-B4", PUB)
    assert line == 'AC0G-B4 namespaces="live-stream" ' + " ".join(PUB.split()[:2])
    with pytest.raises(ValueError):
        registration.signer_line("AC0G B4", PUB)
    with pytest.raises(ValueError):
        registration.signer_line("AC0G-B4", "-----BEGIN OPENSSH PRIVATE KEY-----")


def test_allowed_signers_is_built_whole_from_pub_files(tmp_path):
    (tmp_path / "AC0G-S.pub").write_text(PUB)
    (tmp_path / "AC0G-B4.pub").write_text(PUB)
    text = registration.allowed_signers(tmp_path)
    assert [ln.split()[0] for ln in text.splitlines()] == ["AC0G-B4", "AC0G-S"]


def test_signer_lines_verify_with_ssh_keygen(tmp_path):
    """The relay's own check, run on a line this module wrote."""
    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    allowed = tmp_path / "allowed"
    allowed.write_text(registration.signer_line("AC0G-B4", (tmp_path / "k.pub").read_text()) + "\n")
    sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", "live-stream"],
                         input=b"00ff", capture_output=True, check=True).stdout
    (tmp_path / "s.sig").write_bytes(sig)

    def verify(ns, who="AC0G-B4"):
        return subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", who,
                               "-n", ns, "-s", str(tmp_path / "s.sig")], input=b"00ff",
                              capture_output=True).returncode == 0
    assert verify("live-stream")
    assert not verify("live-stream", who="AC0G-S")


class FakeLink:
    made = []

    def __init__(self, url, station, key, grid=""):
        self.args = (url, station, key, grid)
        self.url = url
        self.cv = threading.Condition()
        self.rows = []
        self.q = []
        self.linked = False
        self.connects = self.failures = self.sent = self.dropped = 0
        self.last_error = ""
        FakeLink.made.append(self)

    def put(self, f):
        self.rows.append(f)

    def run(self, stop):
        stop.wait()


def publisher(tmp_path, feeds):
    def load(path, site_profile=None):
        cfg = C.Config(path=path, station="AC0G-B4", grid="EM38ww")
        for n in ("mag",):
            cfg.feeds[n] = n in feeds
            cfg.why[n] = "test"
            cfg.senders[n] = ""
        return cfg
    FakeLink.made = []
    return Publisher(tmp_path / "c.toml", tmp_path / "sp.toml", load=load, make_link=FakeLink,
                     pause_file=tmp_path / "pause", status_file=tmp_path / "status.json")


def test_no_feed_on_means_no_link(tmp_path):
    feeds = set()
    pub = publisher(tmp_path, feeds)
    pub.refresh()
    assert pub.link is None and FakeLink.made == []
    assert json.loads((tmp_path / "status.json").read_text())["link"] is None


def test_link_opens_when_a_feed_comes_on_and_closes_when_it_goes_off(tmp_path):
    feeds = set()
    pub = publisher(tmp_path, feeds)
    pub.refresh()
    feeds.add("mag")
    pub.refresh()
    assert pub.link is not None and pub.link.args[1:] == ("AC0G-B4", C.STATION_KEY, "EM38ww")
    pub.put(b"row")
    assert pub.link.rows == [b"row"]
    feeds.clear()
    pub.refresh()
    assert pub.link is None and pub.on == set()
    pub.put(b"row")                                  # nowhere to go: dropped quietly


def test_pause_file_closes_the_link(tmp_path):
    pub = publisher(tmp_path, {"mag"})
    pub.refresh()
    assert pub.link is not None
    (tmp_path / "pause").touch()
    pub.refresh()
    assert pub.link is None
    assert json.loads((tmp_path / "status.json").read_text())["paused"] is True


def test_deploy_manifest_names_what_exists():
    import tomllib
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    d = tomllib.loads((root / "deploy.toml").read_text())
    assert d["systemd"]["units"] == ["live-publisher.service"]
    assert (root / "systemd/live-publisher.service").exists()
    render = [s for s in d["install"]["steps"] if s["kind"] == "render"]
    assert render and all(s["if_absent"] for s in render)
    assert all((root / s["src"]).exists() for s in render)
    assert subprocess.run(["bash", "-n", str(root / "install.sh")]).returncode == 0


def test_unit_listens_on_nothing_and_carries_the_budget():
    from pathlib import Path
    unit = (Path(__file__).resolve().parents[1] / "systemd/live-publisher.service").read_text()
    for need in ("CPUQuota=25%", "MemoryMax=128M", "OOMScoreAdjust=500", "User=hsupload",
                 "RuntimeDirectory=live-publisher", "ExecReload="):
        assert need in unit, need
    assert "ListenStream" not in unit and "ListenDatagram" not in unit


def test_the_feed_folder_changes_group_after_the_start():
    """systemd hands RuntimeDirectory back to Group= just before ExecStart, so a
    chgrp in ExecStartPre does not last and no sender outside `sigmond` gets in."""
    from pathlib import Path
    unit = (Path(__file__).resolve().parents[1] / "systemd/live-publisher.service").read_text()
    assert "\nExecStartPost=+/bin/chgrp livefeed /run/live-publisher\n" in unit
    assert "\nExecStartPre=" not in unit


def test_install_gives_livenoise_its_own_group_even_when_the_user_exists():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
    made = text.index('useradd --system --user-group')
    after = text.index('groupadd --system "$NOISE_USER"')
    closed = text.index("\n    fi\n", made)
    assert closed < after, "must also run for a user that already exists"
    assert 'usermod -g "$NOISE_USER" "$NOISE_USER"' in text


# ── live-publisher noise ──

class FakeNoise:
    """Stands in for noise_source.NoiseSource: two rows, then stops."""
    made = []

    def __init__(self, status_address, emit, **kw):
        self.status_address, self.emit, self.kw = status_address, emit, kw
        self.rows = 2
        self.errors = self.anchors = 0
        self.windower = type("Wd", (), {"discarded": 0})()
        FakeNoise.made.append(self)

    def run(self, stop, tick_s=0.5):
        self.emit(1797000000.0, [-80.5, -70.25, 12000.0, 12000.0, 0.0, 10.0, 0.0, 0.0,
                                 0.0, 1.5, 8.0])
        self.emit(1797000001.0, [-80.0, -70.0, 12000.0, 11760.0, 3.0, 10.0, 0.0, 0.0,
                                 0.0, 0.0, 15.0])


@pytest.fixture
def fake_noise(monkeypatch):
    pytest.importorskip("numpy")
    from live_publisher import feeds, noise_source
    FakeNoise.made.clear()
    monkeypatch.setattr(noise_source, "NoiseSource", FakeNoise)

    def no_socket(*a, **k):
        raise AssertionError("--dry-run touched the feed socket")
    monkeypatch.setattr(feeds, "FeedSender", no_socket)
    return FakeNoise


def test_noise_dry_run_prints_one_json_line_a_window(capsys, files, fake_noise):
    rc, out = run(capsys, files + ["noise", "--dry-run", "--radiod", "sigma-status.local"])
    assert rc == 0
    lines = [json.loads(x) for x in out.out.splitlines()]
    assert len(lines) == 2
    a, b = lines
    assert a["t"] == 1797000000.0 and a["utc"] == "2026-12-11T14:40:00Z"
    assert a["rms_dbfs"] == -80.5 and a["samples_received"] == 12000
    assert b["flags"] == 15 and b["flag_names"] == ["dropped", "overload", "no_clock_u",
                                                     "no_dbm"]
    assert fake_noise.made[0].status_address == "sigma-status.local"
    # its own client id, so its channel (and the one it removes at exit) is never the service's
    assert fake_noise.made[0].kw["client_id"] == "live-noise-dryrun"


def test_noise_reads_radiod_from_the_config(capsys, files, tmp_path, fake_noise):
    (tmp_path / "lp.toml").write_text('[feeds.noise40]\nradiod = "b4-status.local"\n')
    rc, _out = run(capsys, files + ["noise", "--dry-run"])
    assert rc == 0 and fake_noise.made[0].status_address == "b4-status.local"


def test_noise_without_a_radiod_address_says_so(capsys, files, fake_noise):
    rc, out = run(capsys, files + ["noise", "--dry-run"])
    assert rc == 2 and "radiod" in out.err and not fake_noise.made


def test_live_noise_unit_runs_the_producer_as_its_own_user_within_a_budget():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    unit = (root / "systemd" / "live-noise.service").read_text()
    lines = dict(ln.split("=", 1) for ln in unit.splitlines() if "=" in ln and not ln.startswith("#"))
    assert lines["User"] == "livenoise" and "livefeed" in lines["SupplementaryGroups"]
    assert lines["ExecStart"].endswith("live-publisher noise")
    assert lines["CPUQuota"] == "10%" and lines["MemoryMax"] == "128M"
    install = (root / "install.sh").read_text()
    assert "livenoise" in install and "live-noise.service" in install
    assert "enable live-noise" not in install and "--extra noise" in install
    # the noise extra comes from sibling checkouts: a station without them still installs
    assert '[[ -d "$REPO_ROOT/../ka9q-python" && -d "$REPO_ROOT/../hamsci-dsp" ]]' in install


def test_noise_without_its_libraries_says_what_it_lacks(capsys, files, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "ka9q", None)
    rc, out = run(capsys, files + ["noise", "--dry-run", "--radiod", "x-status.local"])
    assert rc == 2 and "noise extra" in out.err
