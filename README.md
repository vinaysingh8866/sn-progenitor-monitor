# sn-progenitor-monitor

A scheduled watcher that reports when a nearby core-collapse supernova appears in a galaxy that HST or JWST had already imaged.

Pre-explosion imaging is how supernova progenitor stars are identified, and the window to claim one is short. The monitor downloads the Rochester "Latest Supernovae" location table, keeps the core-collapse events of the last year brighter than a magnitude cut, asks NED for the host distance, and asks CADC (or MAST if CADC does not answer) whether HST or JWST imaged that position before the discovery date. Hits are appended to a log, written to a plaintext report, and (on macOS) raised as a desktop notification.

## Install

```bash
pip install .
```

The only dependency is `requests`.

The `sn-monitor` command is installed with the package. `python monitor.py` and `python -m sn_progenitor_monitor` are equivalent.

## Usage

```bash
sn-monitor                         # one pass: fetch, check archives, update state, notify
sn-monitor run --dry-run           # look everything up but write no state, hits or report
sn-monitor run --json              # print the new hits of this pass as JSON
sn-monitor run --no-notify         # skip the desktop notification
sn-monitor report                  # print the report from the last run
sn-monitor --data-dir /path run    # use another data directory (overrides $SN_MONITOR_DIR)
```

`run` is the default subcommand, so `sn-monitor --dry-run` works too. `--once` is accepted for explicitness in cron wrappers; a pass always runs once and exits.

The data directory is `$SN_MONITOR_DIR`, default `~/.sn-progenitor-monitor`. Only one run at a time uses it; a second one exits at once with status 0. Progress and errors go to stderr. The exit status is 1 when the run failed.

## How a run works

- Supernovae discovered in the last 90 days are checked against the archives on every run. Those between 90 and 365 days old are checked once.
- A supernova within 35 Mpc is a hit if any HST or JWST image lies within the search radius. If NED has no distance for the host, it is a hit only if an image footprint contains the supernova position.
- Each image is marked `ON SN` (`on_target` in the JSON) if its footprint contains the position, otherwise `nearby`. Exposures shorter than 30 s, detection images and skycell mosaics are ignored, and only the deepest image per date, instrument, filter and coverage is kept.
- The list download is retried for about 12 minutes. A page that is cut off, has too few rows or has too many unreadable rows is an error.
- A failed NED or image lookup is listed in the report as failed and repeated on the next run. It is never stored as "no distance" or "no images". Lookups not started within 40 minutes also wait for the next run.

## Scheduled runs (macOS launchd)

```bash
./install.sh      # installs the package into $PYTHON, writes and loads a LaunchAgent, runs once
./uninstall.sh    # unloads and removes the agent; data is left in place
```

`install.sh` installs the package with `$PYTHON` (default: `python3` on the PATH), copies the `monitor.py` shim to the data directory, writes a LaunchAgent from `launchagent.plist.template`, loads it, and starts a first run. The agent runs at 03:10, 09:10, 15:10 and 21:10 local time. macOS blocks launchd jobs from reading `~/Desktop` and `~/Documents`, which is why nothing is run from the repository checkout. Logs go to `$SN_MONITOR_DIR/cron.log`, which is rotated to `cron.log.old` at 5 MB.

Linux: run `sn-monitor` from cron. Notifications use `osascript` and are skipped when it is unavailable.

Notifications are sent for new hits, at most once a day when there is nothing new, when the list page is broken, when a run fails and none has finished for 36 hours, and when lookups have been failing for 36 hours. The monitor cannot notify if it is not started at all; `sn-monitor report` shows the time of the last run.

## Tunables

| Name | Module | Default | Meaning |
|---|---|---|---|
| `LOOKBACK_DAYS` | `scrape.py` | 90 | Age in days up to which a supernova is checked on every run |
| `BACKFILL_DAYS` | `scrape.py` | 365 | Age in days up to which a supernova is checked once |
| `MAG_MAX` | `scrape.py` | 18.0 | Discovery magnitude cut, a proxy for distance |
| `CC_RE` | `scrape.py` | II\*, Ib\*, Ic\* | Classifications treated as core-collapse |
| `DIST_MAX_MPC` | `monitor.py` | 35 | Only flag hosts within this distance |
| `MAX_RUN_MINUTES` | `monitor.py` | 40 | Time after which no new lookups are started |
| `WORKERS` | `monitor.py` | 4 | Parallel lookups |
| `STALE_HOURS` | `monitor.py` | 36 | Time without a good run before a warning is sent |
| `SEARCH_RADIUS_ARCMIN` | `archives.py` | 1.5 | Cone radius around the supernova |

## Output

| File | Content |
|---|---|
| `state.json` | Supernovae already seen, with cached distance and the imaging dates already alerted on |
| `hits.jsonl` | Append-only record of every hit with the matching HST/JWST observation IDs |
| `latest_report.txt` | Human-readable summary of the last run (`sn-monitor report`) |
| `HITS/HIT_<name>_<date>.txt` | One plaintext alert per hit |

A supernova is alerted on again only if images from a new date appear. Older state files, which hold image counts instead of dates, still load: distances are kept, unresolved ones are looked up again, and the alerted dates are taken from `hits.jsonl`.

## Layout

```
sn_progenitor_monitor/
  scrape.py     list download, page checks, table parsing and candidate filter
  archives.py   NED host distance, CADC/MAST pre-explosion coverage
  retry.py      retry helper
  monitor.py    one monitoring pass: state, hits log, report, notification
  cli.py        argparse entry point (sn-monitor)
monitor.py      shim so `python monitor.py` keeps working
tests/          pytest suite; network calls are mocked, fixtures/snlocations_sample.html is a sample table
```

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```

## License

MIT. Copyright (c) 2026 Vinay Singh.
