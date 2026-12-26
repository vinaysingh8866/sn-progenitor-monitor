from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from sn_progenitor_monitor import archives
from sn_progenitor_monitor.archives import (
    LookupFailed,
    covers,
    host_distance_mpc,
    mjd,
    mjd_to_date,
    query_pre_explosion,
)

RA, DEC, SN_MJD = 138.40904, 76.471695, 61261.0
ON = f"POLYGON ICRS {RA - 0.1} {DEC - 0.01} {RA + 0.1} {DEC - 0.01} {RA + 0.1} {DEC + 0.01} {RA - 0.1} {DEC + 0.01}"
OFF = f"POLYGON ICRS {RA + 0.1} {DEC} {RA + 0.2} {DEC} {RA + 0.2} {DEC + 0.01} {RA + 0.1} {DEC + 0.01}"


@pytest.fixture
def web(monkeypatch):
    """Replace requests.get (CADC) and requests.post (NED, MAST) with mocks."""
    mocks = MagicMock()
    monkeypatch.setattr(archives.requests, "get", mocks.get)
    monkeypatch.setattr(archives.requests, "post", mocks.post)
    return mocks


def test_mjd_roundtrip():
    assert mjd(datetime(1858, 11, 17)) == 0.0
    assert mjd(datetime(2000, 1, 1)) == pytest.approx(51544.0)
    assert mjd_to_date(51544.0) == "2000-01-01"


# ------------------------------ NED ------------------------------
def _ned(code, z=None):
    return {"ResultCode": code, "Preferred": {"Redshift": {"Value": z}}}


@pytest.mark.parametrize("z,expected", [(0.005, 0.005 * 3e5 / 70.0), (-0.001, 0.0), (None, None), (0.9, None)])
def test_host_distance_from_ned_redshift(web, z, expected):
    web.post.return_value.json.return_value = _ned(3, z)
    assert host_distance_mpc("NGC 1234") == (None if expected is None else pytest.approx(expected))
    assert "NGC 1234" in web.post.call_args.kwargs["data"]["json"]


def test_host_distance_name_unknown_to_ned(web):
    web.post.return_value.json.return_value = _ned(1)
    assert host_distance_mpc("no such galaxy") is None


def test_host_distance_skips_empty_host(web):
    assert [host_distance_mpc(h) for h in ("", "none", "Anonymous")] == [None] * 3
    web.post.assert_not_called()


def test_host_distance_raises_when_ned_does_not_answer(web):
    web.post.side_effect = ConnectionError("NED down")
    with pytest.raises(LookupFailed):
        host_distance_mpc("NGC 1234")
    assert web.post.call_count == 2


@pytest.mark.parametrize("reply", [{}, _ned(-1), _ned(3, "not a number")])
def test_host_distance_raises_on_unexpected_reply(web, reply):
    web.post.return_value.json.return_value = reply
    with pytest.raises(LookupFailed):
        host_distance_mpc("NGC 1234")


# ------------------------------ images ------------------------------
def _cadc(*rows):
    head = "obs_id,coll,inst,filt,t0,ex,reg"
    return MagicMock(text="\n".join([head, *(",".join(str(c) for c in row) for row in rows)]) + "\n")


def test_covers():
    assert covers(ON, RA, DEC) is True
    assert covers(OFF, RA, DEC) is False
    assert covers(f"{OFF} {ON}", RA, DEC) is True
    assert covers(f"CIRCLE ICRS {RA} {DEC + 0.01} 0.02", RA, DEC) is True
    assert covers(f"CIRCLE ICRS {RA} {DEC + 0.03} 0.02", RA, DEC) is False
    assert covers("POLYGON 359.9 -0.1 0.1 -0.1 0.1 0.1 359.9 0.1", 0.0, 0.0) is True  # across RA = 0
    assert covers("", RA, DEC) is None
    assert covers(None, RA, DEC) is None


def test_images_from_cadc_are_filtered(web):
    web.get.return_value = _cadc(
        ("jw1", "JWST", "NIRCam", "F200W", 60500.2, 1000, ON),
        ("jw1b", "JWST", "NIRCam", "F200W", 60500.3, 500, ON),  # same date, filter and coverage: shallower
        ("hst1", "HST", "WFC3/UVIS", "F555W", 55000.0, 700, OFF),
        ("acq", "HST", "WFC3/UVIS", "F555W", 55001.0, 5, ON),  # acquisition frame
        ("det", "HST", "ACS/WFC", "detection", 55002.0, 900, ON),
        ("hst_skycell-p1", "HST", "ACS/WFC", "F814W", 55003.0, 900, ON),
        ("nodate", "HST", "ACS/WFC", "F814W", "", 900, ON),
    )
    cov = query_pre_explosion(RA, DEC, SN_MJD)

    query = web.get.call_args.kwargs["params"]["QUERY"]
    assert f"CIRCLE('ICRS',{RA},{DEC},0.025)" in query
    assert f"time_bounds_lower < {SN_MJD}" in query
    web.post.assert_not_called()
    assert "error" not in cov
    assert [(o["obs_id"], o["on_target"]) for o in cov["jwst"]] == [("jw1", True)]
    assert [(o["obs_id"], o["on_target"]) for o in cov["hst"]] == [("hst1", False)]
    assert cov["jwst"][0]["obs_date"] == mjd_to_date(60500.2)
    assert cov["hst"][0]["instrument"] == "WFC3/UVIS"


def test_empty_answer_is_not_an_error(web):
    web.get.return_value = _cadc()
    assert query_pre_explosion(RA, DEC, SN_MJD) == {"jwst": [], "hst": []}


def test_mast_is_used_when_cadc_fails(web):
    def row(obs_id, t_min):
        return {
            "obs_id": obs_id,
            "obs_collection": "HST",
            "instrument_name": "WFC3/UVIS",
            "filters": "F555W",
            "t_min": t_min,
            "t_exptime": 700.0,
            "s_region": ON,
        }

    web.get.return_value = MagicMock(text="<html>maintenance</html>")
    web.post.return_value.json.return_value = {
        "status": "COMPLETE",
        "data": [row("before", 55000.0), row("after", SN_MJD + 1), row("nodate", None)],
    }
    cov = query_pre_explosion(RA, DEC, SN_MJD)
    assert web.get.call_count == 2
    assert [(o["obs_id"], o["on_target"]) for o in cov["hst"]] == [("before", True)]
    assert "error" not in cov


def test_error_when_both_archives_fail(web):
    web.get.side_effect = ConnectionError("CADC down")
    web.post.return_value.json.return_value = {"status": "ERROR", "msg": "busy"}
    cov = query_pre_explosion(RA, DEC, SN_MJD)
    assert cov == {"error": "CADC ConnectionError, MAST RuntimeError", "jwst": [], "hst": []}
