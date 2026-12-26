"""Archive lookups: NED host distance and pre-explosion HST/JWST images from CADC, with MAST as fallback."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime, timedelta

import requests

from .retry import with_retries

NED_URL = "https://ned.ipac.caltech.edu/srs/ObjectLookup"
CADC_URL = "https://ws.cadc-ccda.hia-iha.nrc-cnrc.gc.ca/argus/sync"
MAST_URL = "https://mast.stsci.edu/api/v0/invoke"

MJD_EPOCH = datetime(1858, 11, 17)
H0 = 70.0  # km/s/Mpc
C_KMS = 3e5
Z_MAX = 0.5

# ------------------------------ tunables ------------------------------
SEARCH_RADIUS_ARCMIN = 1.5  # cone radius around the SN position
MIN_EXPTIME_S = 30.0  # shorter images are treated as acquisition frames
NED_RETRY_WAITS = (3,)  # seconds between attempts
CADC_RETRY_WAITS = (5,)


class LookupFailed(RuntimeError):
    """The service did not answer, so nothing is known about the object."""


def mjd(dt: datetime) -> float:
    return (dt - MJD_EPOCH).total_seconds() / 86400.0


def mjd_to_date(value: float) -> str:
    return (MJD_EPOCH + timedelta(days=float(value))).strftime("%Y-%m-%d")


def host_distance_mpc(host: str) -> float | None:
    """Hubble-flow distance from the NED redshift of ``host``.

    None means NED answered and has no usable redshift. Raises ``LookupFailed`` when NED did
    not answer, so that callers do not cache the result.
    """
    if not host or host.lower() in ("none", "anonymous"):
        return None

    def ask() -> dict:
        r = requests.post(NED_URL, data={"json": json.dumps({"name": {"v": host}})}, timeout=30)
        r.raise_for_status()
        return r.json()

    try:
        reply = with_retries(ask, "NED", NED_RETRY_WAITS)
        code = reply["ResultCode"]
        if code in (0, 1, 2):  # not an object name NED knows
            return None
        if code != 3:  # 3 = known object
            raise ValueError(f"result code {code}")
        value = ((reply.get("Preferred") or {}).get("Redshift") or {}).get("Value")
        z = None if value is None else float(value)
    except Exception as e:
        raise LookupFailed(f"NED: {type(e).__name__}: {e}") from e
    if z is None or not math.isfinite(z) or z > Z_MAX:
        return None
    return max(z, 0.0) * C_KMS / H0  # blueshifted hosts are Local Group galaxies


def covers(s_region: str, ra: float, dec: float) -> bool | None:
    """True if the position is inside the image footprint; None if the footprint is unreadable."""

    def offset(a: float, d: float) -> tuple[float, float]:
        return ((a - ra + 180) % 360 - 180) * math.cos(math.radians(dec)), d - dec

    try:
        found = False
        for shape, body in re.findall(r"(POLYGON|CIRCLE)\s+((?:ICRS\s+|J2000\s+)?[-+.\dE\s]+)", s_region.upper()):
            body = body.replace("ICRS", "").replace("J2000", "")
            v = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:E[-+]?\d+)?", body)]
            found = True
            if shape == "CIRCLE":
                if math.hypot(*offset(v[0], v[1])) <= v[2]:
                    return True
                continue
            pts = [offset(a, d) for a, d in zip(v[::2], v[1::2], strict=True)]
            inside = False
            for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True):
                if (y1 > 0) != (y2 > 0) and x1 - y1 * (x2 - x1) / (y2 - y1) > 0:
                    inside = not inside
            if inside:
                return True
        return False if found else None
    except Exception:
        return None


def _images_cadc(ra: float, dec: float, sn_mjd: float, radius_arcmin: float) -> list[dict]:
    query = f"""SELECT o.observationID AS obs_id, o.collection AS coll, o.instrument_name AS inst,
        p.energy_bandpassName AS filt, p.time_bounds_lower AS t0, p.time_exposure AS ex, p.position_bounds AS reg
        FROM caom2.Observation AS o JOIN caom2.Plane AS p ON o.obsID=p.obsID
        WHERE o.collection IN ('HST','JWST') AND o.intent='science' AND p.dataProductType='image'
        AND p.time_bounds_lower < {sn_mjd}
        AND INTERSECTS(CIRCLE('ICRS',{ra},{dec},{radius_arcmin / 60}),p.position_bounds)=1"""
    params = {"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "csv", "MAXREC": 20000, "QUERY": query}
    r = requests.get(CADC_URL, params=params, timeout=60)
    r.raise_for_status()
    if not r.text.startswith("obs_id,"):
        raise RuntimeError(f"CADC: {r.text[:120]}")
    return [
        {**row, "t0": float(row["t0"]), "ex": float(row["ex"] or 0)}
        for row in csv.DictReader(io.StringIO(r.text))
        if row["t0"]
    ]


def _images_mast(ra: float, dec: float, sn_mjd: float, radius_arcmin: float) -> list[dict]:
    request = {
        "service": "Mast.Caom.Filtered.Position",
        "format": "json",
        "pagesize": 20000,
        "page": 1,
        "params": {
            "columns": "obs_id,obs_collection,instrument_name,filters,t_min,t_exptime,s_region",
            "filters": [
                {"paramName": "obs_collection", "values": ["HST", "JWST"]},
                {"paramName": "dataproduct_type", "values": ["image"]},
            ],
            "position": f"{ra}, {dec}, {radius_arcmin / 60}",
        },
    }
    r = requests.post(MAST_URL, data={"request": json.dumps(request)}, timeout=60)
    r.raise_for_status()
    reply = r.json()
    if reply.get("status") != "COMPLETE":
        raise RuntimeError(f"MAST: {reply.get('status')} {reply.get('msg')}")
    return [
        {
            "obs_id": x["obs_id"],
            "coll": x["obs_collection"],
            "inst": x["instrument_name"],
            "filt": x["filters"],
            "t0": x["t_min"],
            "ex": x["t_exptime"] or 0.0,
            "reg": x["s_region"] or "",
        }
        for x in reply["data"]
        if x["t_min"] and x["t_min"] < sn_mjd
    ]


def query_pre_explosion(ra: float, dec: float, sn_mjd: float, radius_arcmin: float = SEARCH_RADIUS_ARCMIN) -> dict:
    """HST/JWST images near (ra, dec) that started before ``sn_mjd``.

    Returns ``{"jwst": [...], "hst": [...]}``. When neither archive answered, both lists are empty and
    an ``"error"`` key is set: that means "unknown", not "no images". ``on_target`` in each record
    says whether the footprint contains the position (None if the footprint is unreadable).
    """
    args = (ra, dec, sn_mjd, radius_arcmin)
    try:
        rows = with_retries(lambda: _images_cadc(*args), "CADC", CADC_RETRY_WAITS)
    except Exception as e1:
        try:
            rows = _images_mast(*args)
        except Exception as e2:
            return {"error": f"CADC {type(e1).__name__}, MAST {type(e2).__name__}", "jwst": [], "hst": []}

    out: dict = {"jwst": [], "hst": []}
    done = set()
    for o in sorted(rows, key=lambda o: -o["ex"]):
        rec = {
            "obs_id": str(o["obs_id"]),
            "instrument": str(o["inst"]),
            "filter": str(o["filt"] or "?"),
            "t_min_mjd": o["t0"],
            "t_exptime": o["ex"],
            "obs_date": mjd_to_date(o["t0"]),
            "on_target": covers(o["reg"], ra, dec),
        }
        # Acquisition frames and detection images are dropped, and so are skycell mosaics: their
        # footprint is the whole cell, not the exposed sky.
        if o["ex"] < MIN_EXPTIME_S or rec["filter"] == "detection" or "skycell" in rec["obs_id"]:
            continue
        # Keep only the deepest image per date, instrument, filter and coverage.
        key = (o["coll"], rec["obs_date"], rec["instrument"], rec["filter"], rec["on_target"])
        if key in done:
            continue
        done.add(key)
        out[o["coll"].lower()].append(rec)
    return out
