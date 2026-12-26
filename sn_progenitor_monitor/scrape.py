"""Parse the Rochester "Latest Supernovae" location table and filter candidates."""

from __future__ import annotations

import html as htmllib
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

import requests

from .retry import with_retries

BISHOP_URL = "https://www.rochesterastronomy.org/snimages/snlocations.html"
HTTP_TIMEOUT = 90

# ------------------------------ tunables ------------------------------
LOOKBACK_DAYS = 90  # recent SNe: archive coverage is re-checked on every run
BACKFILL_DAYS = 365  # older SNe up to this age are checked once
MAG_MAX = 18.0  # discovery mag cutoff (proxy for nearness)
CC_RE = re.compile(r"^(II|Ib|Ic)")  # core-collapse types: II*, Ib*, Ic*
MIN_ROWS = 5000  # the list has more than 40,000 rows; far fewer means a broken page
MIN_READABLE = 0.95  # fraction of rows that must parse
RETRY_WAITS = (30, 60, 120, 240, 300)  # seconds between download attempts

# A row of snlocations.html has 11 cells: ra_sexagesimal, dec_sexagesimal, ra_hours, dec_deg,
# discovery_date, host, offset, type, magnitude, name (inside <a>), survey_id
TR_RE = re.compile(r"<tr>(<td.*?)</tr>", re.S | re.I)
TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
TAG_RE = re.compile(r"<[^>]*>")


class BrokenPageError(ValueError):
    """The downloaded list is truncated or its format changed."""


@dataclass(frozen=True)
class Supernova:
    """One supernova row from the location table."""

    name: str
    type: str
    date: str  # discovery date as listed, e.g. "2026/09/30.512"
    discovered: datetime  # parsed discovery date (day precision)
    mag: float
    ra: float  # degrees
    dec: float  # degrees
    host: str
    survey_id: str

    @property
    def is_core_collapse(self) -> bool:
        return CC_RE.match(self.type) is not None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["discovered"] = self.discovered.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> Supernova:
        d = dict(d)
        d["discovered"] = datetime.fromisoformat(d["discovered"])
        return cls(**d)


def parse_rows(html: str) -> list[Supernova]:
    """Parse every readable table row. Rows with a wrong cell count or bad numbers/dates are skipped."""
    out: list[Supernova] = []
    for row in TR_RE.findall(html):
        cells = [htmllib.unescape(TAG_RE.sub("", c)).strip() for c in TD_RE.findall(row)]
        try:
            _ra_s, _dec_s, ra_h, dec_d, date, host, _offset, typ, mag, name, surv = cells
            sn = Supernova(
                name=name,
                type=typ,
                date=date,
                discovered=datetime.strptime(date.split(".")[0], "%Y/%m/%d"),
                mag=float(mag),
                ra=float(ra_h) * 15.0,
                dec=float(dec_d),
                host=host,
                survey_id=surv,
            )
        except ValueError:
            continue
        out.append(sn)
    return out


def parse_page(html: str) -> list[Supernova]:
    """``parse_rows`` for the full list. Raises ``BrokenPageError`` if rows are missing or being lost."""
    n_rows = len(TR_RE.findall(html))
    if n_rows < MIN_ROWS:
        raise BrokenPageError(f"only {n_rows} rows in the supernova list; page is broken or its format changed")
    if "</html>" not in html[-1000:].lower():
        raise BrokenPageError(f"the supernova list is cut off after {n_rows} rows")
    sne = parse_rows(html)
    if len(sne) < MIN_READABLE * n_rows:
        raise BrokenPageError(f"could read only {len(sne)} of {n_rows} rows; the list format changed")
    return sne


def filter_candidates(
    sne: list[Supernova],
    *,
    now: datetime | None = None,
    lookback_days: int = LOOKBACK_DAYS,
    mag_max: float = MAG_MAX,
) -> list[Supernova]:
    """Keep recent core-collapse SNe brighter than ``mag_max``, sorted by magnitude (brightest first)."""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(days=lookback_days)
    kept = [sn for sn in sne if sn.is_core_collapse and sn.discovered >= cutoff and sn.mag <= mag_max]
    kept.sort(key=lambda sn: sn.mag)
    return kept


def fetch_html(url: str = BISHOP_URL, timeout: float = HTTP_TIMEOUT) -> str:
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def fetch_sne(*, now: datetime | None = None) -> list[Supernova]:
    """Download the list and return the candidates of the last ``BACKFILL_DAYS`` days."""
    sne = with_retries(lambda: parse_page(fetch_html()), "supernova list", RETRY_WAITS)
    return filter_candidates(sne, now=now, lookback_days=BACKFILL_DAYS)
