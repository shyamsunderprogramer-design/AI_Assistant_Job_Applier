"""Which scheduled window a cloud run belongs to, and whether that window was read already (Nov 2026).

The discovery runs every 3 hours, started from the cloud: 0:00, 3:00, 6:00, ... 21:00 America/Chicago (your choice
of 30 Nov 2026; before it 8:00 and 13:00, and until then 1:00 and 11:00; daylight saving followed by the time zone,
never by a fixed UTC offset), each window's results published within 2 hours. Two
starters may ask for the same window: the outside scheduler at the minute (cron-job.org, calling
workflow_dispatch with trigger=scheduler), and GitHub's own schedule as a fallback, which started 3-12 hours
late on every one of 68 measured days. The first of them to run reads the window; any later one for the same
window stops before reading anything. A run started with the button (trigger=manual) always runs.

The job-search sites (Adzuna, the job feeds, Workable's feed: devops/discovery_feeds.py) have daily limits of
their own, so they are still read twice a day, in the 9:00 and 12:00 windows only (`feeds=true`). Each window reads
its share of each site's boards (devops/discovery_plan.py daily targets). A development run reads the sites too.

A run started by hand is a development run (named "[development run]"): it always runs and is never counted.
A window counts as read when an earlier scheduled run created inside it got as far as its partitions (a `scrape ...` job
that was not skipped). The workflow's concurrency group runs one at a time, so by the time a later run asks,
the earlier one has finished or never started.

    python -m devops.discovery_slot --event schedule --trigger "" --run-id 123 --repo owner/name
prints `go=true|false`, `feeds=true|false`, `slot=...` and `why=...` lines for $GITHUB_OUTPUT. Standard library and the gh CLI only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Chicago")
STARTS = tuple((hour, 0) for hour in range(0, 24, 3))   # every 3 hours from midnight, local (since 30 Nov 2026)
FEED_STARTS = ((9, 0), (12, 0))     # the windows that also read the job-search sites (their daily limits: twice a day,
#                                     the 3-hour windows nearest the 8:00 and 13:00 ones that read them before)
EARLY = timedelta(minutes=10)       # a start a few minutes early still belongs to the window it is for
NEAR = timedelta(hours=1)           # a late start this close to the next window leaves the reading to that one
#                                     (2 hours while the windows were 5 and 19 hours apart: now each window may
#                                     start its read in its first 2 hours, as its results are due by then)
WORKFLOW = "daily-scrape.yml"
# A run started by hand (trigger=manual) is named with this (the workflow's run-name): a development or maintenance
# run. It always runs, and it never counts as a scheduled window's read -- so it never makes a scheduled run of the
# same window stand down (Development Mode, 26 Nov 2026).
DEV_MARK = "[development run]"


def slot_start(now: datetime) -> datetime:
    """The start (UTC) of the window `now` belongs to: the latest local start at or before now + EARLY."""
    local = (now + EARLY).astimezone(TZ)
    best = None
    for days in (0, 1):
        day = (local - timedelta(days=days)).date()
        for hour, minute in STARTS:
            start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
            if start <= local and (best is None or start > best):
                best = start
    assert best is not None                 # yesterday always holds every start
    return best.astimezone(timezone.utc)


def next_start(start: datetime) -> datetime:
    """The start (UTC) of the window after the one starting at `start`."""
    local = start.astimezone(TZ)
    for days in (0, 1):
        day = (local + timedelta(days=days)).date()
        for hour, minute in STARTS:
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
            if candidate > local:
                return candidate.astimezone(timezone.utc)
    raise AssertionError("no next window")          # tomorrow always holds every start


def label(start: datetime) -> str:
    local = start.astimezone(TZ)
    return f"{local:%Y-%m-%d %H:%M} {local.tzname()}"


def reads_feeds(start: datetime) -> bool:
    """Whether the window starting at `start` also reads the job-search sites."""
    local = start.astimezone(TZ)
    return (local.hour, local.minute) in FEED_STARTS


def decide(event: str, trigger: str, now: datetime, others: list[dict]) -> dict:
    """Whether this run reads, and whether it reads the job-search sites too. `others`: the workflow's other runs,
    each {created: datetime, scraped: bool}."""
    d = _decide(event, trigger, now, others)
    d["feeds"] = d["go"] and (d["slot"] == "" or reads_feeds(slot_start(now)))
    return d


def _decide(event: str, trigger: str, now: datetime, others: list[dict]) -> dict:
    if event == "workflow_dispatch" and (trigger or "manual") != "scheduler":
        return {"go": True, "slot": "", "why": "started by hand: it always runs"}
    start = slot_start(now)
    if next_start(start) - now < NEAR:
        # GitHub's fallback hours late (or its other daylight-saving line, an hour early): reading now would hold
        # up the next window's own run past its deadline, and that run reads everything anyway.
        return {"go": False, "slot": label(start),
                "why": f"the next window starts within {int(NEAR.total_seconds() // 3600)} hours: it reads instead"}
    for run in others:
        if run["created"] >= start - EARLY and run["scraped"]:
            return {"go": False, "slot": label(start),
                    "why": f"the {label(start)} window was read already (run {run.get('id', '?')})"}
    return {"go": True, "slot": label(start), "why": f"the first run of the {label(start)} window"}


def _gh(path: str) -> dict:
    done = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(f"gh api {path.split('?')[0]}: {done.stderr.strip()[:200]}")
    return json.loads(done.stdout)


def others_in(repo: str, since: datetime, run_id: str) -> list[dict]:
    """The workflow's other runs created since `since`, and whether each reached its partitions."""
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = _gh(f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?created=%3E%3D{stamp}&per_page=50")
    found = []
    for r in runs.get("workflow_runs") or []:
        if str(r["id"]) == str(run_id) or r.get("conclusion") == "cancelled":
            continue
        if DEV_MARK in str(r.get("display_title") or ""):
            continue                                    # a development run never reads a window for the schedule
        jobs = _gh(f"repos/{repo}/actions/runs/{r['id']}/jobs?per_page=100").get("jobs") or []
        scraped = any(j["name"].startswith("scrape ") and j.get("conclusion") not in ("skipped", "cancelled")
                      for j in jobs)
        found.append({"id": r["id"], "scraped": scraped,
                      "created": datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))})
    return found


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--event", required=True)
    ap.add_argument("--trigger", default="")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--repo", required=True)
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    others = []
    if not (args.event == "workflow_dispatch" and (args.trigger or "manual") != "scheduler"):
        others = others_in(args.repo, slot_start(now) - EARLY, args.run_id)
    d = decide(args.event, args.trigger, now, others)
    print(f"go={'true' if d['go'] else 'false'}")
    print(f"feeds={'true' if d['feeds'] else 'false'}")
    print(f"slot={d['slot']}")
    print(f"why={d['why']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
