from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from sn_progenitor_monitor import scrape
from sn_progenitor_monitor.scrape import (
    BISHOP_URL,
    BrokenPageError,
    Supernova,
    fetch_sne,
    filter_candidates,
    parse_page,
    parse_rows,
)
from tests.conftest import NOW

# A row as served by the site: explicit "+" on the northern declination, non-numeric offset column.
NORTHERN_ROW = (
    "<tr><td>09:13:38.170</td><td>+76:28:18.10</td><td>09.2272692</td><td>+76.471695</td><td>2026/08/09.803</td>"
    '<td>NGC 2748</td><td align="center">16.9E 13.3S</td><td>II</td><td>16.3</td>'
    '<td><a href="../sn2026/index.html#2026yly" target="_self">2026yly</a></td>'
    "<td>PSN J09133817+7628181, DRSN135</td></tr>"
)


def page(rows: list[str]) -> str:
    return "<html><table>\n" + "\n".join(rows) + "\n</table></html>\n"


@pytest.fixture
def small_page_ok(monkeypatch):
    monkeypatch.setattr(scrape, "MIN_ROWS", 5)


def test_parse_returns_well_formed_rows_only(parsed):
    # 7 rows in the fixture; the one with date 2026/02/30 has an invalid day and is dropped
    assert [sn.name for sn in parsed] == [
        "SN 2026abc",
        "SN 2026xyz",
        "SN 2026ia1",
        "SN 2026old",
        "SN 2026fnt",
        "SN 2026sls",
    ]


def test_parse_fields(parsed):
    sn = parsed[0]
    assert isinstance(sn, Supernova)
    assert sn.name == "SN 2026abc"
    assert sn.type == "II"
    assert sn.date == "2026/09/30.512"
    assert sn.discovered == datetime(2026, 9, 30)
    assert sn.mag == pytest.approx(16.8)
    assert sn.ra == pytest.approx(3.5 * 15.0)  # hours -> degrees
    assert sn.dec == pytest.approx(-12.25)
    assert sn.host == "NGC 1234"
    assert sn.survey_id == "ZTF26abcd"


def test_parse_handles_td_attributes_and_anchor_attributes(parsed):
    sn = parsed[1]
    assert sn.name == "SN 2026xyz"
    assert sn.ra == pytest.approx(12.123 * 15.0)
    assert sn.dec == pytest.approx(45.5)


def test_parse_empty_html():
    assert parse_rows("<html></html>") == []


def test_filter_keeps_exactly_the_two_valid_core_collapse(candidates):
    assert {sn.name for sn in candidates} == {"SN 2026abc", "SN 2026xyz"}


def test_filter_sorted_brightest_first(candidates):
    assert [sn.name for sn in candidates] == ["SN 2026abc", "SN 2026xyz"]
    assert candidates[0].mag < candidates[1].mag


@pytest.mark.parametrize(
    "name,reason",
    [("SN 2026ia1", "Type Ia"), ("SN 2026old", "outside lookback"), ("SN 2026fnt", "fainter than MAG_MAX")],
)
def test_filter_excludes(candidates, name, reason):
    assert name not in {sn.name for sn in candidates}, reason


def test_filter_window_is_relative_to_now(parsed):
    # Move "now" back to May 2026: the old SN is now inside the window, the September ones are in the future.
    kept = filter_candidates(parsed, now=datetime(2026, 5, 10))
    assert {sn.name for sn in kept} == {"SN 2026old", "SN 2026abc", "SN 2026xyz"}
    kept = filter_candidates(parsed, now=NOW, lookback_days=30)
    assert {sn.name for sn in kept} == {"SN 2026abc"}


def test_filter_mag_cut_override(parsed):
    kept = filter_candidates(parsed, now=NOW, mag_max=20.0)
    assert "SN 2026fnt" in {sn.name for sn in kept}


def test_supernova_roundtrip(parsed):
    sn = parsed[0]
    d = sn.to_dict()
    assert d["discovered"] == "2026-09-30T00:00:00"
    assert Supernova.from_dict(d) == sn


def test_northern_row_is_read_and_kept():
    (sn,) = filter_candidates(parse_rows(NORTHERN_ROW), now=NOW)
    assert (sn.name, sn.type, sn.host, sn.mag) == ("2026yly", "II", "NGC 2748", 16.3)
    assert sn.ra == pytest.approx(138.40904, abs=1e-5)
    assert sn.dec == pytest.approx(76.471695)
    assert sn.date == "2026/08/09.803"
    assert sn.discovered == datetime(2026, 8, 9)
    assert sn.survey_id == "PSN J09133817+7628181, DRSN135"


@pytest.mark.parametrize(
    "typ,expected",
    [(t, True) for t in ("II", "IIn", "IIP", "IIb", "II-pec", "Ib", "Ibn", "Ib/c", "Ic", "Ic-BL", "Icn")]
    + [(t, False) for t in ("Ia", "Ia-91bg", "I", "SLSN-I", "SLSN-II", "unk", "LBV", "")],
)
def test_core_collapse_types(typ, expected):
    (sn,) = parse_rows(NORTHERN_ROW.replace("<td>II</td>", f"<td>{typ}</td>"))
    assert sn.is_core_collapse is expected


def test_parse_page_accepts_a_good_page(small_page_ok):
    assert len(parse_page(page([NORTHERN_ROW] * 20))) == 20


@pytest.mark.parametrize(
    "html,message",
    [
        ("<html>Service unavailable</html>", "only 0 rows"),
        (page([NORTHERN_ROW] * 4), "only 4 rows"),
        (page([NORTHERN_ROW] * 20)[:-20], "cut off"),
        (page([NORTHERN_ROW] * 18 + [NORTHERN_ROW.replace("16.3", "?")] * 2), "read only 18 of 20"),
    ],
)
def test_parse_page_rejects_a_broken_page(small_page_ok, html, message):
    with pytest.raises(BrokenPageError, match=message):
        parse_page(html)


def _response(text):
    resp = MagicMock()
    resp.text = text
    return resp


def test_fetch_sne_uses_https_and_the_backfill_window(small_page_ok):
    older = NORTHERN_ROW.replace("2026/08/09.803", "2025/12/01.0").replace("2026yly", "2025old")
    too_old = NORTHERN_ROW.replace("2026/08/09.803", "2025/09/01.0")
    resp = _response(page([NORTHERN_ROW] * 5 + [older, too_old]))
    with patch.object(scrape.requests, "get", return_value=resp) as get:
        sne = fetch_sne(now=NOW)
    get.assert_called_once_with(BISHOP_URL, timeout=scrape.HTTP_TIMEOUT)
    assert BISHOP_URL.startswith("https://")
    resp.raise_for_status.assert_called_once()
    assert [sn.name for sn in sne] == ["2026yly"] * 5 + ["2025old"]


def test_fetch_sne_retries(small_page_ok):
    replies = [ConnectionError("no network"), _response("<html></html>"), _response(page([NORTHERN_ROW] * 5))]
    with patch.object(scrape.requests, "get", side_effect=replies) as get:
        assert len(fetch_sne(now=NOW)) == 5
    assert get.call_count == 3


def test_fetch_sne_gives_up_on_a_page_that_stays_broken():
    with patch.object(scrape.requests, "get", return_value=_response("<html></html>")) as get:
        with pytest.raises(BrokenPageError):
            fetch_sne(now=NOW)
    assert get.call_count == len(scrape.RETRY_WAITS) + 1
