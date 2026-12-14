"""Configuration.  The magnetometer feed is opt-out: on by default where a
magnetometer is attached, off where none is; the operator's own choice, once
written, holds.  Every other feed would start off."""
from pathlib import Path

import pytest

from live_publisher import config as C

MAG = lambda path: True        # noqa: E731 -- a magnetometer is attached
NO_MAG = lambda path: False    # noqa: E731


def write(p: Path, text: str) -> Path:
    p.write_text(text)
    return p


@pytest.fixture
def site(tmp_path):
    return write(tmp_path / "site-profile.toml", """
[station]
callsign = "AC0G"
grid_square = "EM38ww"
designator = "ac0g-b4"
""")


def test_mag_is_on_by_default_where_a_magnetometer_is_attached(tmp_path, site):
    cfg = C.load(tmp_path / "absent.toml", site_profile=site, hardware=MAG)
    assert cfg.enabled_feeds() == ["mag"]
    assert cfg.why["mag"] == "default: magnetometer attached"
    assert cfg.relay_url == C.RELAY_URL
    assert cfg.key == C.STATION_KEY


def test_mag_is_off_by_default_where_none_is_attached(tmp_path, site):
    cfg = C.load(tmp_path / "absent.toml", site_profile=site, hardware=NO_MAG)
    assert cfg.enabled_feeds() == []
    assert cfg.why["mag"] == "default: no magnetometer"


def test_default_looks_for_the_device_mag_recorder_uses(tmp_path, site):
    seen = []
    C.load(tmp_path / "absent.toml", site_profile=site, hardware=lambda p: seen.append(p) or False)
    assert seen == ["/dev/ttyMAG0"]


def test_shipped_example_leaves_the_default_alone(site):
    example = Path(__file__).resolve().parents[1] / "config/live-publisher.toml.example"
    assert C.load(example, site_profile=site, hardware=MAG).enabled_feeds() == ["mag"]
    cfg = C.load(example, site_profile=site, hardware=NO_MAG)
    assert cfg.enabled_feeds() == []
    assert cfg.issues == []


def test_a_feed_without_enabled_takes_the_default(tmp_path, site):
    p = write(tmp_path / "c.toml", "[feeds.mag]\n# enabled not given\n")
    assert C.load(p, site_profile=site, hardware=MAG).enabled_feeds() == ["mag"]
    assert C.load(p, site_profile=site, hardware=NO_MAG).enabled_feeds() == []


def test_operator_opt_out_beats_an_attached_magnetometer(tmp_path, site):
    p = write(tmp_path / "c.toml", "[feeds.mag]\nenabled = false\n")
    cfg = C.load(p, site_profile=site, hardware=MAG)
    assert cfg.enabled_feeds() == []
    assert cfg.why["mag"] == "operator: off"


def test_opt_out_persists_across_a_reinstall(tmp_path, site):
    """install.sh and sigmond's render step copy the example only when the file is
    absent (if_absent), so an update or align never writes over the switch."""
    import subprocess
    p = tmp_path / "live-publisher.toml"
    C.set_feed(p, "mag", False)
    example = Path(__file__).resolve().parents[1] / "config/live-publisher.toml.example"
    install = Path(__file__).resolve().parents[1] / "install.sh"
    # the installer's own copy step, run as an update would run it
    subprocess.run(["bash", str(install), "--render-config-only", str(p)], check=True,
                   capture_output=True)
    assert "enabled = false" in p.read_text()
    assert C.load(p, site_profile=site, hardware=MAG).enabled_feeds() == []
    p.unlink()
    subprocess.run(["bash", str(install), "--render-config-only", str(p)], check=True,
                   capture_output=True)
    assert p.read_text() == example.read_text()


def test_operator_may_force_mag_on(tmp_path, site):
    p = write(tmp_path / "c.toml", "[feeds.mag]\nenabled = true\n")
    assert C.load(p, site_profile=site, hardware=NO_MAG).enabled_feeds() == ["mag"]


def test_enabled_must_be_a_real_boolean(tmp_path, site):
    p = write(tmp_path / "c.toml", '[feeds.mag]\nenabled = "yes"\n')
    cfg = C.load(p, site_profile=site, hardware=MAG)
    assert cfg.enabled_feeds() == []
    assert any("enabled" in i["message"] for i in cfg.issues)


def test_unknown_feed_is_reported_and_never_runs(tmp_path, site):
    p = write(tmp_path / "c.toml", "[feeds.doppler]\nenabled = true\n")
    cfg = C.load(p, site_profile=site, hardware=NO_MAG)
    assert cfg.enabled_feeds() == []
    assert any("doppler" in i["message"] for i in cfg.issues)


def test_broken_toml_turns_everything_off(tmp_path, site):
    p = write(tmp_path / "c.toml", "[feeds.mag\nenabled = true\n")
    cfg = C.load(p, site_profile=site, hardware=MAG)
    assert cfg.enabled_feeds() == []
    assert any(i["severity"] == "fail" for i in cfg.issues)


def test_station_name_is_the_designator(tmp_path, site):
    cfg = C.load(tmp_path / "absent.toml", site_profile=site)
    assert cfg.station == "AC0G-B4"


def test_station_falls_back_to_heartbeat_then_hostname(tmp_path):
    sp = write(tmp_path / "sp.toml", '[heartbeat]\nstation = "AC0G/S"\n')
    assert C.load(tmp_path / "x.toml", site_profile=sp).station == "AC0G-S"
    none = tmp_path / "none.toml"
    assert C.load(tmp_path / "x.toml", site_profile=none, hostname="sigma.local").station == "SIGMA"


def test_operator_may_name_the_station(tmp_path, site):
    p = write(tmp_path / "c.toml", '[station]\nname = "AC0G-S"\n')
    assert C.load(p, site_profile=site).station == "AC0G-S"


def test_bad_station_name_is_a_failure(tmp_path, site):
    p = write(tmp_path / "c.toml", '[station]\nname = "AC0G S!"\n[feeds.mag]\nenabled = true\n')
    cfg = C.load(p, site_profile=site)
    assert any(i["severity"] == "fail" and "name" in i["message"] for i in cfg.issues)


def test_relay_must_be_wss_except_on_loopback(tmp_path, site):
    for url, ok in (("wss://relay.example.org/live/ingest", True),
                    ("ws://127.0.0.1:8130/live/ingest", True),
                    ("ws://relay.example.org/live/ingest", False),
                    ("http://relay.example.org/", False)):
        p = write(tmp_path / "c.toml", '[relay]\nurl = "%s"\n' % url)
        cfg = C.load(p, site_profile=site)
        assert (not any(i["severity"] == "fail" for i in cfg.issues)) is ok, url


def test_set_feed_creates_and_flips_the_switch(tmp_path, site):
    p = tmp_path / "c.toml"
    C.set_feed(p, "mag", False)
    assert C.load(p, site_profile=site, hardware=MAG).enabled_feeds() == []
    C.set_feed(p, "mag", True)
    assert C.load(p, site_profile=site, hardware=NO_MAG).enabled_feeds() == ["mag"]
    C.set_feed(p, "mag", None)                      # back to the default
    assert C.load(p, site_profile=site, hardware=MAG).enabled_feeds() == ["mag"]
    assert C.load(p, site_profile=site, hardware=NO_MAG).enabled_feeds() == []


def test_set_feed_keeps_the_operators_other_lines(tmp_path, site):
    p = write(tmp_path / "c.toml", '# my notes\n[relay]\nurl = "ws://127.0.0.1:1/x"\n\n'
                                   '[feeds.mag]\nenabled = false  # off for now\n')
    C.set_feed(p, "mag", True)
    text = p.read_text()
    assert "# my notes" in text and 'url = "ws://127.0.0.1:1/x"' in text
    assert C.load(p, site_profile=site, hardware=NO_MAG).enabled_feeds() == ["mag"]


def test_set_feed_refuses_an_unknown_feed(tmp_path):
    with pytest.raises(ValueError):
        C.set_feed(tmp_path / "c.toml", "bands", True)


def test_atomic_write_never_follows_a_planted_tmp_symlink(tmp_path):
    """set_feed runs as root: a symlink planted at '<name>.tmp' must not
    redirect the write (security review, 2026-12-14)."""
    p = tmp_path / "live-publisher.toml"
    victim = tmp_path / "victim"
    victim.write_text("keep me\n")
    (tmp_path / "live-publisher.toml.tmp").symlink_to(victim)
    C.atomic_write(p, "[feeds.mag]\nenabled = false\n")
    assert victim.read_text() == "keep me\n"
    assert p.read_text() == "[feeds.mag]\nenabled = false\n"
    assert not p.is_symlink()


def test_atomic_write_keeps_the_mode_and_leaves_no_temp(tmp_path):
    p = tmp_path / "live-publisher.toml"
    p.write_text("x\n")
    p.chmod(0o640)
    C.atomic_write(p, "y\n")
    assert (p.stat().st_mode & 0o777) == 0o640
    assert [x.name for x in tmp_path.iterdir()] == [p.name]
