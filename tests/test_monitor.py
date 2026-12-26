from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from sn_progenitor_monitor import monitor
from sn_progenitor_monitor.archives import LookupFailed
from sn_progenitor_monitor.monitor import (
    DataDir,
    desktop_notify,
    load_state,
    notify_failure,
    resolve_data_dir,
    run,
    save_state,
)
from sn_progenitor_monitor.scrape import BrokenPageError
from tests.conftest import NOW

COV = {
    "jwst": [
        {
            "obs_id": "jw01234",
            "instrument": "NIRCam",
            "filter": "F200W",
            "t_min_mjd": 60500.0,
            "t_exptime": 1200.0,
            "obs_date": "2024-07-14",
            "on_target": True,
        }
    ],
    "hst": [],
}
NO_COV = {"jwst": [], "hst": []}
FAILED = {"error": "CADC Timeout, MAST Timeout", "jwst": [], "hst": []}


def image(obs_id, obs_date, on_target=True):
    return dict(COV["jwst"][0], obs_id=obs_id, obs_date=obs_date, on_target=on_target)


@pytest.fixture
def archives(monkeypatch):
    """Patch the archive lookups; returns a dict the test can tweak and a call log."""
    cfg = {"dist": {"NGC 1234": 20.0, "NGC 4321": 25.0}, "cov": {"SN 2026abc": COV, "SN 2026xyz": NO_COV}}
    calls = {"dist": [], "cov": [], "notify": []}

    def fake_dist(host):
        calls["dist"].append(host)
        dist = cfg["dist"].get(host)
        if isinstance(dist, Exception):
            raise dist
        return dist

    def fake_cov(ra, dec, sn_mjd):
        calls["cov"].append((ra, dec, sn_mjd))
        # look up by position: SN 2026abc is at RA 52.5
        name = "SN 2026abc" if abs(ra - 52.5) < 1e-6 else "SN 2026xyz"
        return cfg["cov"][name]

    monkeypatch.setattr(monitor, "host_distance_mpc", fake_dist)
    monkeypatch.setattr(monitor, "query_pre_explosion", fake_cov)
    monkeypatch.setattr(monitor, "desktop_notify", lambda *a, **k: calls["notify"].append(a) or True)
    return cfg, calls


def test_first_run_logs_hit_and_writes_everything(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    res = run(data_dir, now=NOW, candidates=candidates)

    assert [h.sn.name for h in res.new_hits] == ["SN 2026abc"]
    assert [sn.name for sn in res.nearby_no_cov] == ["SN 2026xyz"]
    assert sorted(calls["dist"]) == ["NGC 1234", "NGC 4321"]
    assert (52.5, -12.25) in [c[:2] for c in calls["cov"]]

    d = DataDir(data_dir)
    assert d.state.exists() and d.report.exists() and d.last_run.exists()
    assert (d.hit_files / "HIT_SN 2026abc_20261008.txt").exists()
    assert "NEW HITS" in d.report.read_text()
    assert "jw01234" in d.report.read_text()
    assert len(calls["notify"]) == 1
    assert "NEW HIT" in calls["notify"][0][0]


def test_hits_jsonl_append_format(data_dir, candidates, archives, no_network):
    run(data_dir, now=NOW, candidates=candidates)
    lines = DataDir(data_dir).hits.read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["logged_at"] == NOW.isoformat()
    assert rec["sn"]["name"] == "SN 2026abc"
    assert rec["sn"]["discovered"] == "2026-09-30T00:00:00"
    assert rec["dist_mpc"] == 20.0
    assert rec["coverage"] == COV


def test_state_dedup_prevents_realert(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    run(data_dir, now=NOW, candidates=candidates)
    res2 = run(data_dir, now=NOW, candidates=candidates)

    assert res2.new_hits == []
    assert "No new hits" in res2.report
    assert len(DataDir(data_dir).hits.read_text().splitlines()) == 1
    # distance is cached in state: NED not called again
    assert sorted(calls["dist"]) == ["NGC 1234", "NGC 4321"]
    # coverage is re-checked every run
    assert len(calls["cov"]) == 4
    state = load_state(DataDir(data_dir).state)
    assert state["seen"]["SN 2026abc"]["alerted_dates"] == ["2024-07-14"]
    assert state["last_run"] == NOW.isoformat()


def test_new_imaging_date_triggers_one_fresh_alert(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    run(data_dir, now=NOW, candidates=candidates)
    cfg["cov"]["SN 2026abc"] = {"jwst": COV["jwst"], "hst": [image("hst9", "2020-01-02")]}
    res = run(data_dir, now=NOW, candidates=candidates)
    assert [h.sn.name for h in res.new_hits] == ["SN 2026abc"]
    assert run(data_dir, now=NOW, candidates=candidates).new_hits == []
    assert len(DataDir(data_dir).hits.read_text().splitlines()) == 2


def test_far_hosts_skip_the_archives(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["dist"] = {"NGC 1234": 80.0}  # NGC 4321 unresolvable
    res = run(data_dir, now=NOW, candidates=candidates)
    assert [sn.name for sn in res.far_skipped] == ["SN 2026abc"]
    assert [sn.name for sn in res.unknown_dist] == ["SN 2026xyz"]
    assert len(calls["cov"]) == 1  # only the one with unknown distance
    assert res.new_hits == []


def test_no_repeat_alert_for_more_images_of_the_same_date(data_dir, candidates, archives, no_network):
    cfg, _ = archives
    run(data_dir, now=NOW, candidates=candidates)
    cfg["cov"]["SN 2026abc"] = {"jwst": [*COV["jwst"], image("jw999", "2024-07-14")], "hst": []}
    assert run(data_dir, now=NOW, candidates=candidates).new_hits == []
    # images missing from one answer and back in the next do not alert again either
    cfg["cov"]["SN 2026abc"] = NO_COV
    assert run(data_dir, now=NOW, candidates=candidates).new_hits == []
    cfg["cov"]["SN 2026abc"] = COV
    assert run(data_dir, now=NOW, candidates=candidates).new_hits == []


def test_failed_distance_lookup_is_retried_next_run(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["dist"]["NGC 1234"] = LookupFailed("NED down")
    cfg["cov"]["SN 2026abc"] = {"jwst": [image("jw1", "2024-07-14", on_target=False)], "hst": []}
    old = [replace(candidates[0], discovered=NOW - timedelta(days=200))]

    res = run(data_dir, now=NOW, candidates=old)
    assert [(sn.name, what) for sn, what in res.failed] == [("SN 2026abc", "NED")]
    assert res.new_hits == []  # distance unknown and no image contains the position
    assert "Lookups that failed" in res.report
    assert "dist_mpc" not in load_state(DataDir(data_dir).state)["seen"]["SN 2026abc"]

    cfg["dist"]["NGC 1234"] = 20.0
    res = run(data_dir, now=NOW, candidates=old)
    assert calls["dist"] == ["NGC 1234"] * 2
    assert res.failed == []
    assert [h.dist_mpc for h in res.new_hits] == [20.0]  # judged again now that it is known to be near


def test_distance_answered_as_missing_is_not_asked_again(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["dist"] = {}
    run(data_dir, now=NOW, candidates=candidates[:1])
    run(data_dir, now=NOW, candidates=candidates[:1])
    assert calls["dist"] == ["NGC 1234"]
    run(data_dir, now=NOW, candidates=[replace(candidates[0], host="NGC 1235")])  # host corrected in the list
    assert calls["dist"] == ["NGC 1234", "NGC 1235"]


def test_unknown_distance_alerts_only_when_on_target(data_dir, candidates, archives, no_network):
    cfg, _ = archives
    cfg["dist"] = {}
    res = run(data_dir, now=NOW, candidates=candidates[:1])
    assert [h.dist_mpc for h in res.new_hits] == [None]
    assert "D=unknown" in res.report


def test_failed_image_lookup_is_not_reported_as_no_images(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["cov"]["SN 2026abc"] = FAILED
    res = run(data_dir, now=NOW, candidates=candidates)
    assert [(sn.name, what) for sn, what in res.failed] == [("SN 2026abc", "images")]
    assert "SN 2026abc" not in [sn.name for sn in res.nearby_no_cov]
    state = load_state(DataDir(data_dir).state)
    assert "cov_ok" not in state["seen"]["SN 2026abc"]
    assert "last_complete_run" not in state

    cfg["cov"]["SN 2026abc"] = COV
    assert len(run(data_dir, now=NOW, candidates=candidates).new_hits) == 1
    state = load_state(DataDir(data_dir).state)
    assert state["last_complete_run"] == NOW.isoformat()
    assert "failing_since" not in state


def test_older_supernovae_are_checked_once(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    old = [replace(candidates[0], discovered=NOW - timedelta(days=200))]
    cfg["cov"]["SN 2026abc"] = FAILED
    run(data_dir, now=NOW, candidates=old)
    cfg["cov"]["SN 2026abc"] = NO_COV
    run(data_dir, now=NOW, candidates=old)  # the failed check is repeated
    run(data_dir, now=NOW, candidates=old)  # the successful one is not
    assert len(calls["cov"]) == 2


def test_run_time_limit_leaves_lookups_for_the_next_run(data_dir, candidates, archives, no_network, monkeypatch):
    cfg, calls = archives
    monkeypatch.setattr(monitor, "MAX_RUN_MINUTES", 0)
    res = run(data_dir, now=NOW, candidates=candidates)
    assert calls["dist"] == calls["cov"] == []
    assert sorted(what for _, what in res.failed) == ["NED", "NED", "images", "images"]
    monkeypatch.setattr(monitor, "MAX_RUN_MINUTES", 40)
    assert len(run(data_dir, now=NOW, candidates=candidates).new_hits) == 1


def test_old_state_file_loads_without_realerting(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    d = DataDir(data_dir)
    d.ensure()
    seen = {
        "SN 2026abc": {
            "dist_resolved": True,
            "dist_mpc": 20.0,
            "last_check": "2026-10-07T00:00:00",
            "last_n_jwst": 1,
            "last_n_hst": 0,
            "alerted_n_jwst": 1,
            "alerted_n_hst": 0,
        },
        "SN 2026xyz": {"dist_resolved": True, "dist_mpc": None},  # may have been a failed lookup
    }
    d.state.write_text(json.dumps({"seen": seen, "last_run": "2026-10-07T00:00:00"}))
    old_cov = {"jwst": [{k: v for k, v in COV["jwst"][0].items() if k != "on_target"}], "hst": []}
    d.hits.write_text(json.dumps({"sn": {"name": "SN 2026abc"}, "coverage": old_cov}) + "\nnot json\n")

    res = run(data_dir, now=NOW, candidates=candidates)
    assert res.new_hits == []
    assert calls["dist"] == ["NGC 4321"]
    state = load_state(d.state)["seen"]
    assert state["SN 2026abc"]["alerted_dates"] == ["2024-07-14"]
    assert state["SN 2026xyz"]["dist_mpc"] == 25.0


def test_save_state_keeps_the_old_file_when_interrupted(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    save_state(p, {"seen": {"a": {}}})

    def crash(*a):
        raise OSError("crash")

    monkeypatch.setattr(monitor.os, "replace", crash)
    with pytest.raises(OSError):
        save_state(p, {"seen": {}})
    assert load_state(p) == {"seen": {"a": {}}}


def test_quiet_notification_once_a_day(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["cov"]["SN 2026abc"] = NO_COV
    run(data_dir, now=NOW, candidates=candidates)
    run(data_dir, now=NOW + timedelta(hours=6), candidates=candidates)
    assert len(calls["notify"]) == 1
    run(data_dir, now=NOW + timedelta(days=1), candidates=candidates)
    assert len(calls["notify"]) == 2


def test_notifies_when_lookups_keep_failing(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["cov"]["SN 2026abc"] = FAILED

    def failing_notes():
        return [n for n in calls["notify"] if "lookups are failing" in n[0]]

    run(data_dir, now=NOW, candidates=candidates)
    assert failing_notes() == []
    run(data_dir, now=NOW + timedelta(hours=37), candidates=candidates)
    run(data_dir, now=NOW + timedelta(hours=38), candidates=candidates)
    assert len(failing_notes()) == 1


def test_notify_failure_only_when_broken_or_stale(data_dir, archives):
    _, calls = archives
    d = DataDir(data_dir)
    d.ensure()
    save_state(d.state, {"seen": {}, "last_run": datetime.utcnow().isoformat()})
    assert notify_failure(data_dir, ConnectionError("no network")) is False
    assert notify_failure(data_dir, BrokenPageError("only 3 rows")) is True
    save_state(d.state, {"seen": {}, "last_run": (datetime.utcnow() - timedelta(hours=40)).isoformat()})
    assert notify_failure(data_dir, ConnectionError("no network")) is True
    assert len(calls["notify"]) == 2


def test_dry_run_writes_nothing_and_does_not_notify(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    res = run(data_dir, now=NOW, candidates=candidates, dry_run=True)
    assert [h.sn.name for h in res.new_hits] == ["SN 2026abc"]
    assert not data_dir.exists()
    assert calls["notify"] == []
    # and a following real run still treats it as new
    res2 = run(data_dir, now=NOW, candidates=candidates)
    assert len(res2.new_hits) == 1


def test_notification_skipped_when_osascript_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    assert desktop_notify("t", "m") is False
    assert calls == []


def test_notification_calls_osascript_when_present(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/osascript")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd))
    assert desktop_notify('say "hi"', "msg", sound=True) is True
    assert calls[0][0] == "osascript"
    assert 'display notification "msg" with title "say \\"hi\\"" sound name "Glass"' == calls[0][2]


def test_resolve_data_dir_order(monkeypatch, tmp_path):
    monkeypatch.delenv("SN_MONITOR_DIR", raising=False)
    assert resolve_data_dir() == monitor.Path("~/.sn-progenitor-monitor").expanduser()
    monkeypatch.setenv("SN_MONITOR_DIR", str(tmp_path / "env"))
    assert resolve_data_dir() == tmp_path / "env"
    assert resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"


def test_load_state_tolerates_corrupt_file(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json")
    assert load_state(p) == {"seen": {}}


def test_report_lists_nearby_without_coverage(data_dir, candidates, archives, no_network):
    cfg, calls = archives
    cfg["cov"] = {"SN 2026abc": NO_COV, "SN 2026xyz": NO_COV}
    res = run(data_dir, now=datetime(2026, 10, 8), candidates=candidates)
    assert "Nearby SNe under monitoring" in res.report
    assert "SN 2026abc" in res.report and "D=20.0 Mpc" in res.report
    assert "under watch" in calls["notify"][0][0]
