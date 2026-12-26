"""Orchestration: fetch candidates, resolve distances and archive coverage, keep state, report, notify.

Layout of the data directory (``$SN_MONITOR_DIR``, default ``~/.sn-progenitor-monitor``):
  state.json          seen SNe with cached distance and the imaging dates already alerted on
  hits.jsonl          append-only hit log
  last_run.log        last-run summary (same text as the report)
  latest_report.txt   human-readable report of the last run
  HITS/HIT_*.txt      one plaintext alert per hit
  .lock               held while a run is in progress
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .archives import LookupFailed, host_distance_mpc, mjd, query_pre_explosion
from .scrape import BACKFILL_DAYS, LOOKBACK_DAYS, MAG_MAX, BrokenPageError, Supernova, fetch_sne

try:
    import fcntl
except ImportError:  # not available on Windows; runs are then not locked
    fcntl = None

DEFAULT_DATA_DIR = "~/.sn-progenitor-monitor"
ENV_VAR = "SN_MONITOR_DIR"

# ------------------------------ tunables ------------------------------
DIST_MAX_MPC = 35.0  # only flag if host within this distance
MAX_RUN_MINUTES = 40  # lookups not started by then wait for the next run
WORKERS = 4  # parallel lookups
STALE_HOURS = 36  # warn when runs or lookups have been failing for this long


class AlreadyRunning(RuntimeError):
    """Another run holds the lock on the data directory."""


def resolve_data_dir(override: str | os.PathLike | None = None) -> Path:
    """``override`` > ``$SN_MONITOR_DIR`` > default. The directory is not created here."""
    raw = override or os.environ.get(ENV_VAR) or DEFAULT_DATA_DIR
    return Path(raw).expanduser()


@dataclass(frozen=True)
class DataDir:
    root: Path

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def hits(self) -> Path:
        return self.root / "hits.jsonl"

    @property
    def last_run(self) -> Path:
        return self.root / "last_run.log"

    @property
    def report(self) -> Path:
        return self.root / "latest_report.txt"

    @property
    def hit_files(self) -> Path:
        return self.root / "HITS"

    @property
    def lock(self) -> Path:
        return self.root / ".lock"

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)


def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            pass
    return {"seen": {}}


def save_state(path: Path, state: dict) -> None:
    """Write to a temporary file and rename it, so an interrupted run cannot truncate the state."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, path)


def import_alerted_dates(data: DataDir, seen: dict) -> None:
    """Older state files hold alert counts only; take the imaging dates from the hits log."""
    old = {name for name, prev in seen.items() if "alerted_n_jwst" in prev and "alerted_dates" not in prev}
    if not old or not data.hits.exists():
        return
    dates: dict[str, set] = {}
    for line in data.hits.read_text().splitlines():
        try:
            rec = json.loads(line)
            name, cov = rec["sn"]["name"], rec["coverage"]
            dates.setdefault(name, set()).update(o["obs_date"] for o in cov["jwst"] + cov["hst"])
        except (ValueError, KeyError, TypeError):
            continue
    for name in old & dates.keys():
        seen[name]["alerted_dates"] = sorted(dates[name])


@contextmanager
def run_lock(data: DataDir) -> Iterator[None]:
    """Hold the data directory's lock. Raises ``AlreadyRunning`` if another run has it."""
    data.ensure()
    with data.lock.open("w") as f:
        if fcntl is not None:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise AlreadyRunning(f"another run is using {data.root}") from e
        yield


@dataclass
class Hit:
    sn: Supernova
    dist_mpc: float | None
    coverage: dict
    block: str = ""

    def to_record(self, logged_at: datetime) -> dict:
        return {
            "logged_at": logged_at.isoformat(),
            "sn": self.sn.to_dict(),
            "dist_mpc": self.dist_mpc,
            "coverage": self.coverage,
        }


@dataclass
class RunResult:
    started: datetime
    candidates: list[Supernova]
    new_hits: list[Hit] = field(default_factory=list)
    nearby_no_cov: list[Supernova] = field(default_factory=list)
    far_skipped: list[Supernova] = field(default_factory=list)
    unknown_dist: list[Supernova] = field(default_factory=list)
    failed: list[tuple[Supernova, str]] = field(default_factory=list)  # (SN, "NED" or "images")
    report: str = ""

    def hits_json(self) -> list[dict]:
        return [h.to_record(self.started) for h in self.new_hits]


def desktop_notify(title: str, message: str, sound: bool = False) -> bool:
    """macOS notification banner via osascript. Returns False when skipped or failed."""
    if shutil.which("osascript") is None:
        return False
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    sound_clause = ' sound name "Glass"' if sound else ""
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"{sound_clause}'],
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def render_hit_block(sn: Supernova, dist_mpc: float | None, cov: dict) -> str:
    d_str = f"{dist_mpc:.1f} Mpc" if dist_mpc is not None else "unknown"
    lines = [
        f"  {sn.name:<11s} {sn.type:<5s} mag={sn.mag:.1f} date={sn.date:<14s} host={sn.host}  D={d_str}",
        f"    RA={sn.ra:.4f}  Dec={sn.dec:.4f}",
    ]
    images = cov.get("jwst", []) + cov.get("hst", [])
    n_on = sum(1 for o in images if o.get("on_target"))
    lines.append(f"    Images whose footprint contains the SN position: {n_on} of {len(images)}")
    for label, key in (("JWST", "jwst"), ("HST", "hst")):
        if cov.get(key):
            lines.append(f"    {label} pre-explosion ({len(cov[key])}):")
            for o in sorted(cov[key], key=lambda o: not o.get("on_target"))[:8]:
                lines.append(
                    f"      {o['obs_date']}  {o['instrument']}  {o['filter']}  "
                    f"exp={o['t_exptime']:.0f}s  {'ON SN' if o.get('on_target') else 'nearby'}  obs_id={o['obs_id']}"
                )
    return "\n".join(lines)


def write_hit_file(data: DataDir, hit: Hit, now: datetime) -> Path:
    """Drop a plaintext alert file in ``HITS/``.

    macOS TCC blocks launchd-spawned processes from writing to ~/Desktop, so files go in
    the data directory instead; the notification banner is the actual alert.
    """
    data.hit_files.mkdir(parents=True, exist_ok=True)
    sn = hit.sn
    path = data.hit_files / f"HIT_{sn.name}_{now.strftime('%Y%m%d')}.txt"
    body = [
        "JWST/HST PRE-EXPLOSION PROGENITOR HIT",
        "=" * 50,
        "",
        f"SN:           {sn.name}",
        f"Type:         {sn.type}",
        f"Discovered:   {sn.date}",
        f"Magnitude:    {sn.mag}",
        f"Host:         {sn.host}",
        f"Distance:     {hit.dist_mpc:.1f} Mpc" if hit.dist_mpc is not None else "Distance:     unknown",
        f"Position:     RA={sn.ra:.5f}  Dec={sn.dec:.5f}",
        "",
        "Pre-explosion archive coverage:",
        hit.block,
        "",
        f"Logged: {now.isoformat()}Z",
        "Full record: $SN_MONITOR_DIR/hits.jsonl",
    ]
    path.write_text("\n".join(body))
    return path


def build_report(result: RunResult, seen: dict) -> str:
    r = result
    lines = [
        f"SN Progenitor Monitor — run {r.started.isoformat()}Z",
        f"  Lookback: {LOOKBACK_DAYS} d (one-time check back to {BACKFILL_DAYS} d)   "
        f"Mag<{MAG_MAX}   D<{DIST_MAX_MPC} Mpc",
        f"  Candidates fetched: {len(r.candidates)}",
        f"  With coverage hits: {len(r.new_hits)} (NEW), "
        f"nearby-no-coverage: {len(r.nearby_no_cov)}, "
        f"far-skipped: {len(r.far_skipped)}, unknown-dist: {len(r.unknown_dist)}, "
        f"lookups failed: {len(r.failed)}",
    ]
    if r.new_hits:
        lines += ["", "=" * 72, "NEW HITS — pre-explosion HST/JWST imaging exists", "=" * 72]
        for hit in r.new_hits:
            lines += ["", hit.block]
    else:
        lines += ["", "No new hits this run."]
        if r.nearby_no_cov:
            lines += ["", "Nearby SNe under monitoring (no archive coverage yet):"]
            for sn in r.nearby_no_cov[:10]:
                d = seen.get(sn.name, {}).get("dist_mpc")
                d_str = f"{d:.1f} Mpc" if d is not None else "unknown"
                lines.append(
                    f"  {sn.name:<11s} {sn.type:<5s} mag={sn.mag:.1f} date={sn.date:<14s} host={sn.host}  D={d_str}"
                )
    if r.failed:
        names = ", ".join(f"{sn.name} ({what})" for sn, what in r.failed)
        lines += ["", f"Lookups that failed (retried next run): {names}"]
    return "\n".join(lines)


def notify_result(result: RunResult) -> None:
    r = result
    if r.new_hits:
        n_jw = sum(1 for h in r.new_hits if h.coverage.get("jwst"))
        first = r.new_hits[0].sn
        desktop_notify(
            f"NEW HIT: {first.name} ({first.type}) in {first.host[:30]}",
            f"{len(r.new_hits)} hit(s), {n_jw} with JWST pre-coverage. See HITS/ in the data directory.",
            sound=True,
        )
    elif r.nearby_no_cov:
        names = ", ".join(s.name for s in r.nearby_no_cov[:3])
        more = f" (+{len(r.nearby_no_cov) - 3} more)" if len(r.nearby_no_cov) > 3 else ""
        desktop_notify(
            "SN Monitor — nearby SNe under watch",
            f"{len(r.nearby_no_cov)} nearby SN(e) without coverage: {names}{more}",
        )
    else:
        desktop_notify(
            "SN Monitor — no new candidates",
            f"Checked {len(r.candidates)} SNe; none nearby + within archive coverage.",
        )


def notify_failure(data_dir: Path, error: Exception) -> bool:
    """Notify about a failed run if the list page is broken or no run has finished for ``STALE_HOURS``."""
    last = load_state(DataDir(data_dir).state).get("last_run")
    stale = last is None or datetime.utcnow() - datetime.fromisoformat(last) > timedelta(hours=STALE_HOURS)
    if not stale and not isinstance(error, BrokenPageError):
        return False
    return desktop_notify("SN Monitor is NOT working", f"{type(error).__name__}: {error}"[:180], sound=True)


def resolve_distances(result: RunResult, seen: dict, deadline: float) -> None:
    """Fill ``dist_mpc`` in ``seen``. A failed lookup is not stored, so the next run repeats it."""

    def resolve(sn: Supernova) -> None:
        prev = seen[sn.name]
        prev.pop("dist_resolved", None)  # older versions also set this after a failed lookup
        if prev.get("dist_mpc") is not None or prev.get("no_dist_host") == sn.host:
            return
        try:
            if time.monotonic() >= deadline:
                raise LookupFailed("run time limit reached")
            dist = host_distance_mpc(sn.host)
        except LookupFailed:
            result.failed.append((sn, "NED"))
            return
        prev["dist_mpc"] = dist
        if dist is None:
            prev["no_dist_host"] = sn.host
        else:
            prev.pop("cov_ok", None)  # images were last judged without a distance

    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(resolve, result.candidates))


def run(
    data_dir: Path,
    *,
    dry_run: bool = False,
    notify: bool = True,
    now: datetime | None = None,
    candidates: list[Supernova] | None = None,
) -> RunResult:
    """One monitoring pass. Raises ``AlreadyRunning`` if another pass uses the same directory.

    ``dry_run`` performs the lookups but writes nothing and sends no notification.
    ``candidates`` bypasses the network fetch (used by tests).
    """
    data = DataDir(data_dir)
    if dry_run:
        return _run(data, True, False, now, candidates)
    with run_lock(data):
        return _run(data, False, notify, now, candidates)


def _run(
    data: DataDir, dry_run: bool, notify: bool, now: datetime | None, candidates: list[Supernova] | None
) -> RunResult:
    now = now or datetime.utcnow()
    state = load_state(data.state)
    seen: dict = state.setdefault("seen", {})
    import_alerted_dates(data, seen)

    def save() -> None:
        if not dry_run:
            save_state(data.state, state)

    sne = candidates if candidates is not None else fetch_sne(now=now)
    result = RunResult(started=now, candidates=sne)
    for sn in sne:
        seen.setdefault(sn.name, {})

    # Distances may use half of the time limit, so a slow NED does not block the image lookups.
    start, limit = time.monotonic(), MAX_RUN_MINUTES * 60
    resolve_distances(result, seen, start + limit / 2)
    save()

    recent = now - timedelta(days=LOOKBACK_DAYS)
    todo = []
    for sn in sne:
        prev = seen[sn.name]
        dist = prev.get("dist_mpc")
        if dist is not None and dist > DIST_MAX_MPC:
            result.far_skipped.append(sn)
            continue
        if dist is None:
            result.unknown_dist.append(sn)
        # Recent SNe are checked on every run, in case new products landed; older ones once.
        if sn.discovered >= recent or not prev.get("cov_ok"):
            todo.append(sn)
    # Recent SNe and known distances first, in case time runs out.
    todo.sort(key=lambda sn: (sn.discovered < recent, seen[sn.name].get("dist_mpc") is None))

    def images(sn: Supernova) -> dict:
        if time.monotonic() >= start + limit:
            return {"error": "run time limit reached", "jwst": [], "hst": []}
        return query_pre_explosion(sn.ra, sn.dec, mjd(sn.discovered))

    pool = ThreadPoolExecutor(WORKERS)
    try:
        for sn, cov in zip(todo, pool.map(images, todo), strict=True):
            if "error" in cov:  # unknown, not "no images"
                result.failed.append((sn, "images"))
                print(f"  {sn.name}: image lookup failed: {cov['error']}", file=sys.stderr)
                continue
            _record_coverage(data, result, sn, cov, seen[sn.name], dry_run)
            save()  # keep progress if the run is interrupted
    finally:
        pool.shutdown(cancel_futures=True)

    result.report = build_report(result, seen)
    if dry_run:
        return result

    state["last_run"] = now.isoformat()
    if result.failed:
        state.setdefault("failing_since", now.isoformat())
    else:
        state["last_complete_run"] = now.isoformat()
        state.pop("failing_since", None)
    save()
    data.report.write_text(result.report)
    data.last_run.write_text(result.report)
    if notify:
        _notify_run(result, state)
        save()
    return result


def _record_coverage(data: DataDir, result: RunResult, sn: Supernova, cov: dict, prev: dict, dry_run: bool) -> None:
    """Store a successful image lookup and log a hit if it has an imaging date not alerted on before."""
    dist = prev.get("dist_mpc")
    images = cov["jwst"] + cov["hst"]
    prev.update(
        cov_ok=True, last_check=result.started.isoformat(), last_n_jwst=len(cov["jwst"]), last_n_hst=len(cov["hst"])
    )
    if not images:
        if dist is not None:
            result.nearby_no_cov.append(sn)
        return
    # Without a distance, only images that contain the SN position count.
    if dist is None and not any(o.get("on_target") for o in images):
        return
    alerted = set(prev.get("alerted_dates", []))
    dates = {o["obs_date"] for o in images}
    if dates <= alerted:
        return
    hit = Hit(sn, dist, cov, render_hit_block(sn, dist, cov))
    result.new_hits.append(hit)
    if dry_run:
        return
    write_hit_file(data, hit, result.started)
    with data.hits.open("a") as f:
        f.write(json.dumps(hit.to_record(result.started)) + "\n")
    prev["alerted_dates"] = sorted(alerted | dates)


def _notify_run(result: RunResult, state: dict) -> None:
    """Hits always notify; the "nothing new" and "lookups failing" notes are sent at most once a day."""
    today = result.started.date().isoformat()
    if result.new_hits:
        notify_result(result)
    elif state.get("last_quiet_note") != today:
        notify_result(result)
        state["last_quiet_note"] = today
    since = state.get("failing_since")
    if (
        since
        and result.started - datetime.fromisoformat(since) > timedelta(hours=STALE_HOURS)
        and state.get("last_failing_note") != today
    ):
        desktop_notify(
            "SN Monitor: lookups are failing",
            f"{len(result.failed)} lookup(s) failed; no complete run since {since[:16]} UTC.",
            sound=True,
        )
        state["last_failing_note"] = today
